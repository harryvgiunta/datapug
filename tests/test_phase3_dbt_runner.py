"""Phase 3 tests: source freshness, run-operation, reviewed --full-refresh, seed/snapshot, and execution controls."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
from time import time

import pytest
from textual.widgets import Button, Input, Select, Switch

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_run import DbtRuntime, prepare_dbt_run
from datapug_dbt.run_history import RunHistory, RunNode, RunRecord
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtFullRefreshConfirmScreen, DbtRunOperationScreen, DbtRunOptionsForm
from datapug_dbt.tui.model_badges import collect_workspace_badges
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test


def _project_with_profile(tmp_path: Path) -> tuple[Path, DbtTargetSettings]:
    root = project(tmp_path)
    put(root, "dbt_project.yml", "name: sample\nversion: '1.0'\nprofile: sample\nmodel-paths: ['models']\n")
    put(root, "models/orders.sql", "select 1 as id\n")
    put(
        root,
        "models/sources.yml",
        "version: 2\nsources:\n  - name: raw\n    tables:\n      - name: events\n      - name: users\n",
    )
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(exist_ok=True)
    (profiles_dir / "profiles.yml").write_text(
        "sample:\n  target: dev\n  outputs:\n    dev:\n      type: postgres\n"
        "      host: 127.0.0.1\n      port: 5432\n      user: u\n      password: p\n"
        "      dbname: d\n      schema: analytics\n",
        encoding="utf-8",
    )
    return root, DbtTargetSettings(profiles_path=str(profiles_dir))


def test_argument_builder_and_flag_validation_for_phase3_commands(tmp_path):
    root, settings = _project_with_profile(tmp_path)
    from datapug_dbt.dbt_files import DbtFiles
    rev = DbtFiles(root).read("models/orders.sql").revision
    assert rev

    # 1. source freshness
    sf = prepare_dbt_run(str(root), "", "", settings, "source-freshness", select="source:raw", threads=4)
    assert sf.verb == "source-freshness"
    args = sf.args
    assert "source" in args and "freshness" in args
    assert "--select" in args and "source:raw" in args
    assert "--threads" in args and "4" in args
    assert "--output" in args and any(a.endswith("sources.json") for a in args)
    list_args = sf._args(sf.artifact_dir, sf.log_dir, list_nodes=True)
    assert "--resource-type" in list_args and "source" in list_args

    # 2. run-operation with macro name and --args
    op = prepare_dbt_run(
        str(root), "", "", settings, "run-operation",
        macro_name="pkg.cleanup_stage", macro_args="{dry_run: true}", vars_override="{env: dev}",
    )
    assert op.verb == "run-operation"
    op_args = op.args
    assert "run-operation" in op_args and "pkg.cleanup_stage" in op_args
    assert "--args" in op_args and "--vars" in op_args
    copied = op.selection_command()
    assert "--args" not in copied and "--vars" not in copied

    with pytest.raises(DbtError, match="valid dbt macro name"):
        prepare_dbt_run(str(root), "", "", settings, "run-operation", macro_name="--evil")

    # 3. Reviewed --full-refresh + execution controls on build / run / seed / snapshot
    build = prepare_dbt_run(
        str(root), "", "", settings, "build",
        select="orders",
        full_refresh=True,
        threads=8,
        fail_fast=True,
        store_failures=True,
        indirect_selection="cautious",
    )
    b_args = build.args
    assert "--full-refresh" in b_args
    assert "--threads" in b_args and "8" in b_args
    assert "--fail-fast" in b_args
    assert "--store-failures" in b_args
    assert "--indirect-selection" in b_args and "cautious" in b_args

    # Standalone seed and snapshot without selector
    seed = prepare_dbt_run(str(root), "", "", settings, "seed", full_refresh=True, threads=2, fail_fast=True)
    assert seed.verb == "seed" and "--full-refresh" in seed.args and "--fail-fast" in seed.args
    assert "--resource-type" in seed._args(seed.artifact_dir, seed.log_dir, list_nodes=True)

    snap = prepare_dbt_run(str(root), "", "", settings, "snapshot", threads=2, fail_fast=True)
    assert snap.verb == "snapshot" and "--fail-fast" in snap.args

    # Invalid flag combinations rejected
    with pytest.raises(DbtError, match="--full-refresh"):
        prepare_dbt_run(str(root), "", "", settings, "snapshot", full_refresh=True)
    with pytest.raises(DbtError, match="--store-failures"):
        prepare_dbt_run(str(root), "", "", settings, "seed", store_failures=True)
    with pytest.raises(DbtError, match="--indirect-selection"):
        prepare_dbt_run(str(root), "", "", settings, "seed", indirect_selection="empty")
    with pytest.raises(DbtError, match="--threads"):
        prepare_dbt_run(str(root), "", "", settings, "seed", threads=99)

    # Env sanitization strips ambient flag overrides
    env = build._env()
    for blocked in ("DBT_FULL_REFRESH", "DBT_FAIL_FAST", "DBT_STORE_FAILURES", "DBT_THREADS"):
        assert blocked not in env


def test_source_freshness_execution_parsing_and_run_history_persistence(tmp_path):
    root, settings = _project_with_profile(tmp_path)
    fake_dbt = tmp_path / "fake_dbt_sf.py"
    inv = "12345678-1234-1234-1234-123456789abc"
    fake_dbt.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "target_dir = Path(args[args.index('--target-path') + 1])\n"
        "target_dir.mkdir(parents=True, exist_ok=True)\n"
        f"inv = {inv!r}\n"
        "print(json.dumps({'info': {'code': 'A001', 'name': 'MainReportVersion', 'invocation_id': inv}}), flush=True)\n"
        "if args[args.index('--no-send-anonymous-usage-stats') + 2:][:2] == ['source', 'freshness']:\n"
        "    out_file = Path(args[args.index('--output') + 1])\n"
        "    out_file.write_text(json.dumps({\n"
        "        'metadata': {'dbt_schema_version': 'https://schemas.getdbt.com/dbt/sources/v3.json', 'invocation_id': inv},\n"
        "        'results': [\n"
        "            {'unique_id': 'source.sample.raw.events', 'status': 'warn', 'execution_time': 0.25},\n"
        "            {'unique_id': 'source.sample.raw.users', 'status': 'pass', 'execution_time': 0.12},\n"
        "        ],\n"
        "    }), encoding='utf-8')\n"
        "    (target_dir / 'manifest.json').write_text(json.dumps({\n"
        "        'metadata': {'dbt_schema_version': 'https://schemas.getdbt.com/dbt/manifest/v12.json', 'invocation_id': inv},\n"
        "        'sources': {\n"
        "            'source.sample.raw.events': {'name': 'events', 'source_name': 'raw', 'original_file_path': 'models/sources.yml'},\n"
        "            'source.sample.raw.users': {'name': 'users', 'source_name': 'raw', 'original_file_path': 'models/sources.yml'},\n"
        "        },\n"
        "    }), encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "if 'run-operation' in args:\n"
        "    sys.exit(0)\n",
        encoding="utf-8",
    )

    sf = prepare_dbt_run(str(root), "", "", settings, "source-freshness")
    sf = replace(sf, runtime=DbtRuntime("fake", (sys.executable, str(fake_dbt))))
    result = asyncio.run(sf.execute())
    assert result.exit_code == 0
    assert len(result.nodes) == 2
    by_id = {n.unique_id: n for n in result.nodes}
    assert by_id["source.sample.raw.events"].status == "warn"
    assert by_id["source.sample.raw.events"].reason == "Freshness warning threshold exceeded."
    assert by_id["source.sample.raw.events"].path == "models/sources.yml"
    assert by_id["source.sample.raw.users"].status == "pass"

    # RunHistory accepts and round-trips Source freshness record cleanly.
    history = RunHistory(tmp_path / "data")
    rec = RunRecord(
        id="sf_run_1",
        workspace="ws",
        project=str(root),
        label="Source freshness",
        target="sample / dev",
        started=time() - 2,
        status="success",
        finished=time(),
        exit_code=0,
        messages=[result.message],
        nodes={
            n.unique_id: RunNode(n.unique_id, n.status, n.reason, n.path, n.row, n.source_revision,
                                 execution_time=n.execution_time)
            for n in result.nodes
        },
    )
    history.save(rec)
    loaded = history.load("ws", str(root))
    assert len(loaded) == 1 and loaded[0].label == "Source freshness"
    assert loaded[0].nodes["source.sample.raw.events"].status == "warn"

    # run-operation executes and verifies invocation cleanly.
    op = prepare_dbt_run(str(root), "", "", settings, "run-operation", macro_name="cleanup_stage", macro_args="{x: 1}")
    op = replace(op, runtime=DbtRuntime("fake", (sys.executable, str(fake_dbt))))
    op_res = asyncio.run(op.execute())
    assert op_res.exit_code == 0 and "run-operation completed" in op_res.message


@async_test
async def test_tui_source_freshness_badges_and_full_refresh_and_run_operation_modals(tmp_path):
    root, settings = _project_with_profile(tmp_path)
    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(root), "models/orders.sql")
        await app.workers.wait_for_complete()

        # Inject a completed source freshness record and confirm ModelBadges surfaces [STALE] on sources.yml & source node!
        now = time()
        sf_rec = RunRecord(
            id="sf_ui_1",
            workspace=app._workspace_key,
            project=str(root),
            label="Source freshness",
            target="sample / dev",
            started=now - 1,
            status="success",
            finished=now,
            exit_code=0,
            nodes={
                "source.sample.raw.events": RunNode(
                    "source.sample.raw.events", "warn", "Freshness warning threshold exceeded.", "models/sources.yml",
                ),
            },
        )
        app.runs._records.insert(0, sf_rec)
        badges = collect_workspace_badges(app)
        file_badge = badges.for_file("models/sources.yml")
        assert file_badge.freshness_status == "warn"
        assert "[STALE]" in file_badge.plain_tokens()

        # Reviewed --full-refresh opens confirmation modal first.
        app.action_dbt_full_refresh("build")
        await pilot.pause()
        assert isinstance(app.screen, DbtFullRefreshConfirmScreen)
        await pilot.press("escape")
        await pilot.pause()

        # run-operation opens DbtRunOperationScreen modal.
        app.action_dbt_run_operation()
        await pilot.pause()
        assert isinstance(app.screen, DbtRunOperationScreen)
        await pilot.press("escape")
        await pilot.pause()

        # Custom selection form exposes seed, snapshot, source-freshness, and execution controls.
        app.action_dbt_selection()
        await pilot.pause()
        form = app.query_one(DbtRunOptionsForm)
        assert form.query_one("#dbt-run-options-full-refresh", Switch) is not None
        assert form.query_one("#dbt-run-options-fail-fast", Switch) is not None
        assert form.query_one("#dbt-run-options-store-failures", Switch) is not None
        assert form.query_one("#dbt-run-options-threads", Input) is not None
        assert form.query_one("#dbt-run-options-indirect", Select) is not None
        cmd_select = form.query_one("#dbt-run-options-command", Select)
        cmd_select.value = "source-freshness"
        await pilot.pause()
        assert "source freshness" in str(form.query_one("#dbt-run-options-plan").content)
