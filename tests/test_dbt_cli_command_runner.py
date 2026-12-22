"""Unit and TUI integration tests for the always-exposed Command button and dbt CLI IntelliSense."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest
from textual.widgets import Button, Input, OptionList, Static

from datapug.command_runner import CommandRunnerError, CommandSpec, apply_dbt_runtime_to_spec, resolve_dbt_command_context
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_cli_completion import (
    DbtCliContext,
    apply_cli_completion,
    collect_dbt_cli_context,
    complete_cli,
    describe_command_preview,
    parse_dbt_cli_command,
)
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_run import DbtRuntime
from datapug.tui.app import DataPugApp
from datapug.tui.command_runner import CommandRunnerScreen
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test


def _rich_dbt_project(tmp_path: Path) -> tuple[Path, DbtTargetSettings]:
    root = project(tmp_path)
    put(
        root,
        "dbt_project.yml",
        "name: analytics\n"
        "version: '1.0'\n"
        "profile: analytics\n"
        "model-paths: ['models']\n"
        "seed-paths: ['seeds']\n"
        "snapshot-paths: ['snapshots']\n"
        "test-paths: ['tests']\n"
        "macro-paths: ['macros']\n"
        "vars:\n"
        "  lookback_days: 7\n"
        "  tenant_env: stage\n"
        "models:\n"
        "  analytics:\n"
        "    marts:\n"
        "      +tags: ['core', 'daily']\n",
    )
    put(
        root,
        "models/staging/stg_survey_invites.sql",
        "{{ config(materialized='view', tags=['staging_tag']) }}\nselect 1 as invite_id\n",
    )
    put(
        root,
        "models/marts/growth/survey_invite.sql",
        "{{ config(materialized='incremental', tags=['growth', 'hourly']) }}\n"
        "select invite_id from {{ ref('stg_survey_invites') }}\n",
    )
    put(
        root,
        "models/marts/growth/survey_invite_agg.sql",
        "select count(*) as total from {{ ref('survey_invite') }}\n",
    )
    put(
        root,
        "models/sources.yml",
        "version: 2\n"
        "sources:\n"
        "  - name: raw\n"
        "    tables:\n"
        "      - name: events\n"
        "      - name: invites\n",
    )
    put(
        root,
        "models/marts/growth/schema.yml",
        "version: 2\n"
        "models:\n"
        "  - name: survey_invite\n"
        "    config:\n"
        "      tags: ['schema_yaml_tag']\n"
        "exposures:\n"
        "  - name: executive_dashboard\n"
        "    type: dashboard\n"
        "    tags: ['exec_tag']\n"
        "    owner:\n"
        "      name: Analytics\n"
        "    depends_on:\n"
        "      - ref('survey_invite')\n",
    )
    put(root, "seeds/country_codes.csv", "code,name\nUS,United States\n")
    put(
        root,
        "snapshots/snap_invites.sql",
        "{% snapshot snap_invites %}\nselect 1 as id\n{% endsnapshot %}\n",
    )
    put(root, "tests/assert_invite_positive.sql", "select * from {{ ref('survey_invite') }} where invite_id <= 0\n")
    put(root, "macros/cleanup_stage.sql", "{% macro cleanup_stage(dry_run=true) %}select 1{% endmacro %}\n")
    put(
        root,
        "selectors.yml",
        "selectors:\n"
        "  - name: nightly_growth\n"
        "    definition:\n"
        "      method: tag\n"
        "      value: growth\n"
        "  - name: core_models\n"
        "    definition:\n"
        "      method: tag\n"
        "      value: core\n",
    )
    # State artifact directories with manifest.json
    put(root, "target/manifest.json", "{}")
    put(root, "target/prod_state/manifest.json", "{}")

    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(exist_ok=True)
    (profiles_dir / "profiles.yml").write_text(
        "analytics:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      type: postgres\n"
        "      host: 127.0.0.1\n"
        "      port: 5432\n"
        "      user: dev_user\n"
        "      password: super_secret_dev_password\n"
        "      dbname: app_dev\n"
        "      schema: dbt_dev\n"
        "    stage:\n"
        "      type: postgres\n"
        "      host: 127.0.0.1\n"
        "      port: 5432\n"
        "      user: stage_user\n"
        "      password: super_secret_stage_password\n"
        "      dbname: app_stage\n"
        "      schema: dbt_stage\n"
        "    prod:\n"
        "      type: postgres\n"
        "      host: 127.0.0.1\n"
        "      port: 5432\n"
        "      user: prod_user\n"
        "      password: super_secret_prod_password\n"
        "      dbname: app_prod\n"
        "      schema: public\n"
        "other_profile:\n"
        "  target: local\n"
        "  outputs:\n"
        "    local:\n"
        "      type: postgres\n"
        "      host: 127.0.0.1\n"
        "      port: 5432\n"
        "      user: u\n"
        "      password: p\n"
        "      dbname: d\n"
        "      schema: s\n",
        encoding="utf-8",
    )
    return root, DbtTargetSettings(profiles_path=str(profiles_dir))


# ---------------------------------------------------------------------------
# Unit tests: workspace context discovery & dbt CLI IntelliSense
# ---------------------------------------------------------------------------

def test_collect_dbt_cli_context_extracts_workspace_metadata_without_secrets(tmp_path):
    root, settings = _rich_dbt_project(tmp_path)
    prod_target = settings.profile(root, {"profile": "analytics"}).select("prod")

    ctx = collect_dbt_cli_context(
        root,
        target_settings=settings,
        protected_outputs={prod_target.protection_key: True},
        runtime_label="uv run dbt",
    )
    assert ctx.project_name == "analytics"
    assert ctx.active_target == "dev"
    assert ctx.default_target == "dev"

    by_target = {t.name: t for t in ctx.targets}
    assert set(by_target) == {"dev", "stage", "prod"}
    assert by_target["dev"].is_active and by_target["dev"].is_default
    assert by_target["prod"].is_protected and "PROTECTED" in by_target["prod"].detail
    assert not by_target["stage"].is_protected
    assert set(ctx.profiles) == {"analytics", "other_profile"}

    # Passwords must never leak into any context field or detail.
    joined = repr(ctx) + " ".join(t.detail for t in ctx.targets)
    assert "super_secret_" not in joined

    model_names = {m.name for m in ctx.models}
    assert {"stg_survey_invites", "survey_invite", "survey_invite_agg"} <= model_names
    assert any(s.name == "country_codes" for s in ctx.seeds)
    assert any(s.name == "snap_invites" for s in ctx.snapshots)
    assert any(e.name == "executive_dashboard" for e in ctx.exposures)
    assert ("raw", "events", "models/sources.yml") in ctx.sources
    assert "raw" in ctx.source_groups
    assert set(ctx.selectors) == {"nightly_growth", "core_models"}
    assert any(name == "cleanup_stage" for name, _ in ctx.macros)
    assert any(name == "lookback_days" for name, _ in ctx.variables)
    assert {"core", "daily", "staging_tag", "growth", "hourly", "schema_yaml_tag", "exec_tag"} <= set(ctx.tags)
    assert "models/marts/growth" in ctx.paths
    assert "models/marts/growth/survey_invite.sql" in ctx.paths
    assert "target" in ctx.state_dirs and "target/prod_state" in ctx.state_dirs


def test_complete_cli_flags_targets_graph_operators_methods_and_midline_edits(tmp_path):
    root, settings = _rich_dbt_project(tmp_path)
    prod_target = settings.profile(root, {"profile": "analytics"}).select("prod")
    ctx = collect_dbt_cli_context(
        root,
        target_settings=settings,
        protected_outputs={prod_target.protection_key: True},
    )

    # 1. Start of line completes dbt commands and `uv run dbt`.
    r0 = complete_cli("dbt", 3, ctx)
    assert any(item.insert == "dbt run" for item in r0.items)
    r_uv = complete_cli("uv run ", 7, ctx)
    assert r_uv.items[0].insert == "dbt"

    # 2. Subcommand-aware flags (`--store-failures` on build/test, NOT on run; `--full-refresh` on run, NOT on test).
    r_run_flags = complete_cli("dbt run --", 10, ctx)
    run_flag_names = {item.insert for item in r_run_flags.items}
    assert {"--select", "--target", "--exclude", "--full-refresh", "--fail-fast", "--threads"} <= run_flag_names
    assert "--store-failures" not in run_flag_names
    assert "--args" not in run_flag_names

    r_build_flags = complete_cli("dbt build --", 12, ctx)
    assert "--store-failures" in {item.insert for item in r_build_flags.items}
    assert "--indirect-selection" in {item.insert for item in r_build_flags.items}

    r_short = complete_cli("dbt run -t", 10, ctx)
    assert r_short.items[0].insert == "--target"
    assert r_short.items[0].retrigger is True

    # 3. `--target` and `-t` and `--target=` complete profiles.yml targets with details.
    for cmd in ("dbt run --target ", "dbt run -t ", "uv run dbt run --target "):
        rt = complete_cli(cmd, len(cmd), ctx)
        labels = [item.insert for item in rt.items]
        assert labels[:3] == ["dev", "stage", "prod"]
        assert "PROTECTED" in rt.items[2].detail

    rt_eq = complete_cli("dbt run --target=st", 19, ctx)
    assert rt_eq.items[0].insert == "stage"
    applied, cursor = apply_cli_completion("dbt run --target=st", rt_eq.items[0])
    assert applied == "dbt run --target=stage " and cursor == len(applied)

    # 4. `--select` preserves leading `+`, `2+`, `@`, comma intersections, and does NOT append trailing space!
    cmd = "dbt run --target stage --select +surv"
    rs = complete_cli(cmd, len(cmd), ctx)
    assert rs.items[0].insert == "survey_invite"
    assert rs.items[0].append_space is False
    new_cmd, new_cur = apply_cli_completion(cmd, rs.items[0])
    assert new_cmd == "dbt run --target stage --select +survey_invite"
    assert new_cur == len(new_cmd)

    # Once trailing `+` is typed (`+survey_invite+`), completions close cleanly so Enter runs immediately.
    done_cmd = new_cmd + "+"
    assert complete_cli(done_cmd, len(done_cmd), ctx).items == ()

    # Editing before trailing `+` preserves the trailing `+`!
    mid_plus = "dbt run --select +surv+"
    r_mid_plus = complete_cli(mid_plus, len("dbt run --select +surv"), ctx)
    assert r_mid_plus.items[0].insert == "survey_invite"
    fixed_plus, _ = apply_cli_completion(mid_plus, r_mid_plus.items[0])
    assert fixed_plus == "dbt run --select +survey_invite+"

    # Comma intersection preserves earlier atom (`tag:daily,+surv`).
    inter = "dbt run --select tag:daily,+surv"
    r_inter = complete_cli(inter, len(inter), ctx)
    assert r_inter.items[0].insert == "survey_invite"
    applied_inter, _ = apply_cli_completion(inter, r_inter.items[0])
    assert applied_inter == "dbt run --select tag:daily,+survey_invite"

    # 5. Method-qualified selectors complete tags, paths, sources, exposures, packages, state, materializations.
    assert "growth" in {i.insert for i in complete_cli("dbt run -s tag:gr", 17, ctx).items}
    assert "models/marts/growth" in {i.insert for i in complete_cli("dbt run -s path:models/mar", 26, ctx).items}
    assert "raw.invites" in {i.insert for i in complete_cli("dbt run -s source:raw.in", 24, ctx).items}
    assert "executive_dashboard" in {i.insert for i in complete_cli("dbt build -s exposure:ex", 24, ctx).items}
    assert "analytics" in {i.insert for i in complete_cli("dbt run -s package:an", 21, ctx).items}
    assert "modified+" in {i.insert for i in complete_cli("dbt build -s state:mod", 22, ctx).items}
    assert "incremental" in {i.insert for i in complete_cli("dbt run -s config.materialized:inc", 34, ctx).items}

    # 6. `--selector`, `--indirect-selection`, `--state`, `--profile`, `--vars`, `run-operation` macros.
    assert "nightly_growth" in {i.insert for i in complete_cli("dbt build --selector ni", 23, ctx).items}
    assert [i.insert for i in complete_cli("dbt test --indirect-selection ", 30, ctx).items] == [
        "eager", "cautious", "buildable", "empty",
    ]
    assert "target/prod_state" in {i.insert for i in complete_cli("dbt build --state ", 18, ctx).items}
    assert "other_profile" in {i.insert for i in complete_cli("dbt run --profile ", 18, ctx).items}
    r_vars = complete_cli("dbt run --vars look", 19, ctx)
    assert r_vars.items[0].insert == "'{lookback_days: }'"
    v_text, v_cur = apply_cli_completion("dbt run --vars look", r_vars.items[0])
    assert v_text == "dbt run --vars '{lookback_days: }'"
    assert v_text[v_cur:] == "}'"  # cursor lands inside the value slot!
    assert "cleanup_stage" in {i.insert for i in complete_cli("dbt run-operation clean", 23, ctx).items}

    # 7. Mid-line replacement avoids duplicate spaces (`--target de|v --select ...` -> `--target stage --select ...`).
    mid = "dbt run --target dev --select +survey_invite+"
    r_mid = complete_cli(mid, len("dbt run --target "), ctx)
    stage_item = next(i for i in r_mid.items if i.insert == "stage")
    replaced, _ = apply_cli_completion(mid, stage_item)
    assert replaced == "dbt run --target stage --select +survey_invite+"

    # 8. After a complete `--select` token + space, offer follow-up flags AND union resources; omit used `--target`.
    after_sel = "dbt run --target stage --select +survey_invite+ "
    r_after = complete_cli(after_sel, len(after_sel), ctx)
    after_inserts = [i.insert for i in r_after.items]
    assert "--full-refresh" in after_inserts and "--exclude" in after_inserts
    assert "--target" not in after_inserts  # non-repeatable flag already specified

    # 9. Disabled dbt workspace (`ctx=None`) NEVER returns dbt completions.
    assert complete_cli("dbt run --target ", 17, None).items == ()


def test_parse_dbt_cli_command_and_preview_and_uv_dbt_target_guard(tmp_path):
    root, settings = _rich_dbt_project(tmp_path)
    prod_target = settings.profile(root, {"profile": "analytics"}).select("prod")
    ctx = collect_dbt_cli_context(
        root,
        target_settings=settings,
        protected_outputs={prod_target.protection_key: True},
    )

    p1 = parse_dbt_cli_command(("dbt", "run", "--target", "stage", "--select", "+survey_invite+"))
    assert p1.is_dbt and p1.structured and p1.dbt_command == "run"
    assert not p1.use_uv_runtime
    assert p1.target_override == "stage" and p1.select == ("+survey_invite+",)

    p2 = parse_dbt_cli_command(("uv", "run", "dbt", "build", "-t", "stage", "-s", "+survey_invite+", "+survey_invite_agg",
                                "--exclude", "tag:slow", "--full-refresh", "--fail-fast", "--store-failures",
                                "--indirect-selection", "cautious", "--threads", "4"))
    assert p2.is_dbt and p2.structured and p2.use_uv_runtime and p2.dbt_command == "build"
    assert p2.select == ("+survey_invite+", "+survey_invite_agg")
    assert p2.exclude == ("tag:slow",)
    assert p2.full_refresh and p2.fail_fast and p2.store_failures
    assert p2.indirect_selection == "cautious" and p2.threads == 4

    # Bare shorthand `run -t stage -s +survey_invite+` normalizes to `dbt ...` and structures cleanly.
    p3 = parse_dbt_cli_command(("run", "-t", "stage", "-s", "+survey_invite+"))
    assert p3.is_dbt and p3.structured and p3.normalized_argv[0] == "dbt"

    # POSIX `test -f foo.txt` is NOT hijacked as dbt test.
    p_posix = parse_dbt_cli_command(("test", "-f", "foo.txt"))
    assert not p_posix.is_dbt

    # Validation errors surface cleanly.
    assert parse_dbt_cli_command(("dbt", "run", "--selector", "nightly", "--select", "a")).error
    assert parse_dbt_cli_command(("dbt", "snapshot", "--full-refresh")).error
    assert parse_dbt_cli_command(("dbt", "run", "--threads", "99")).error
    assert parse_dbt_cli_command(("dbt", "test", "--indirect-selection", "bogus")).error

    # Extra flags fall back cleanly (`structured=False`, no error).
    p_extra = parse_dbt_cli_command(("dbt", "run", "--target", "stage", "--select", "survey_invite", "--empty"))
    assert p_extra.is_dbt and not p_extra.structured and not p_extra.error

    # Live preview checks protected target, unknown target, full-refresh warning, and `uv run --target` typo tip.
    prev_ok = describe_command_preview("dbt run --target stage --select +survey_invite+", ctx)
    assert prev_ok.tone == "ok" and "target: stage" in prev_ok.text and "+survey_invite+" in prev_ok.text

    prev_prot = describe_command_preview("dbt run --target prod --select survey_invite", ctx)
    assert prev_prot.tone == "error" and "PROTECTED" in prev_prot.text

    prev_unk = describe_command_preview("dbt run --target stag --select survey_invite", ctx)
    assert prev_unk.tone == "warn" and "Unknown target 'stag'" in prev_unk.text

    prev_tip = describe_command_preview("uv run --target stage --select +survey_invite+", ctx)
    assert prev_tip.tone == "warn" and "uv run dbt run" in prev_tip.text

    # Fallback `uv run dbt ...` in command_runner enforces protected target guard too.
    cmd_ctx = resolve_dbt_command_context(root, target_settings=settings)
    blocked = CommandSpec(argv=("uv", "run", "dbt", "run", "--target", "prod", "--empty"), cwd=root)

    def guard(target):
        if target is not None and target.protection_key == prod_target.protection_key:
            raise DbtError("PROTECTED: prod blocked")

    with pytest.raises(CommandRunnerError, match="PROTECTED: prod blocked"):
        apply_dbt_runtime_to_spec(blocked, cmd_ctx, guard=guard)


# ---------------------------------------------------------------------------
# TUI integration tests: always-exposed Command button, IntelliSense, and Runs
# ---------------------------------------------------------------------------

@async_test
async def test_tui_command_button_always_exposed_and_executes_dbt_with_intellisense(tmp_path):
    root, settings = _rich_dbt_project(tmp_path)
    inv = "12345678-1234-1234-1234-123456789abc"
    recorded_args_file = tmp_path / "captured_args.json"
    fake_dbt = tmp_path / "fake_dbt_cli.py"
    fake_dbt.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        f"Path({str(recorded_args_file)!r}).write_text(json.dumps(args), encoding='utf-8')\n"
        "target_dir = Path(args[args.index('--target-path') + 1])\n"
        "profiles_dir = args[args.index('--profiles-dir') + 1]\n"
        "target_name = args[args.index('--target') + 1]\n"
        "profile_name = args[args.index('--profile') + 1]\n"
        "target_dir.mkdir(parents=True, exist_ok=True)\n"
        f"inv = {inv!r}\n"
        "print(json.dumps({'info': {'code': 'A001', 'name': 'MainReportVersion', 'invocation_id': inv}}), flush=True)\n"
        "(target_dir / 'manifest.json').write_text(json.dumps({\n"
        "    'metadata': {'dbt_schema_version': 'https://schemas.getdbt.com/dbt/manifest/v12.json',\n"
        "                 'invocation_id': inv, 'project_name': 'analytics', 'adapter_type': 'postgres'},\n"
        "    'nodes': {\n"
        "        'model.analytics.survey_invite': {\n"
        "            'unique_id': 'model.analytics.survey_invite', 'name': 'survey_invite',\n"
        "            'resource_type': 'model', 'package_name': 'analytics',\n"
        "            'original_file_path': 'models/marts/growth/survey_invite.sql',\n"
        "        },\n"
        "    },\n"
        "}), encoding='utf-8')\n"
        "(target_dir / 'run_results.json').write_text(json.dumps({\n"
        "    'metadata': {'dbt_schema_version': 'https://schemas.getdbt.com/dbt/run-results/v6.json', 'invocation_id': inv},\n"
        "    'args': {'profile': profile_name, 'target': target_name, 'profiles_dir': profiles_dir, 'which': 'run'},\n"
        "    'results': [{\n"
        "        'unique_id': 'model.analytics.survey_invite', 'status': 'success',\n"
        "        'execution_time': 0.15, 'adapter_response': {'rows_affected': 42},\n"
        "    }],\n"
        "}), encoding='utf-8')\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )

    session = Session(data_dir=tmp_path / "ws", dbt_root=root)
    prod_target = settings.profile(root, {"profile": "analytics"}).select("prod")
    session.save_workspace(
        protected_dbt_outputs={prod_target.protection_key: True},
    )
    app = DataPugApp(session)

    # Patch find_dbt_runtime inside datapug.dbt_run to invoke our fake dbt script cleanly.
    import datapug_dbt.dbt_run as dbt_run_mod
    orig_find = dbt_run_mod.find_dbt_runtime
    dbt_run_mod.find_dbt_runtime = lambda *a, **kw: DbtRuntime("fake dbt", (sys.executable, str(fake_dbt)))
    try:
        async with app.run_test(size=(130, 40)) as pilot:
            await app.workers.wait_for_complete()
            app.set_dbt_project_dir(str(root), target_settings=settings)
            await app.workers.wait_for_complete()
            await pilot.pause()

            # 1. Command button is ALWAYS exposed across desktop, compact, narrow, and tiny viewports,
            # even with Explorer closed and zero dbt models open!
            cmd_btn = app.query_one("#header-command", Button)
            assert cmd_btn.display and cmd_btn.is_on_screen
            assert "Alt+X" in str(cmd_btn.tooltip)

            for size in ((80, 24), (60, 28), (44, 15), (130, 40)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                assert cmd_btn.display and cmd_btn.is_on_screen

            # Close Explorer completely — still one click away with NO model opened!
            assert await pilot.click("#explorer-close")
            await pilot.pause()
            assert not app.query_one("#explorer-slot").display
            assert cmd_btn.display and cmd_btn.is_on_screen

            # 2. Click `#header-command` -> opens CommandRunnerScreen focused on `#cmd-input`.
            assert await pilot.click("#header-command")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, CommandRunnerScreen)
            inp = app.screen.query_one("#cmd-input", Input)
            assert app.screen.focused is inp

            # 3. Protected target check right inside the modal blocks execution cleanly.
            inp.value = "dbt run --target prod --select survey_invite"
            await pilot.pause()
            assert "PROTECTED" in str(app.screen.query_one("#cmd-preview", Static).content)
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, CommandRunnerScreen)  # stayed open with clear message
            assert "PROTECTED" in str(app.screen.query_one("#dbt-message", Static).content)
            assert not recorded_args_file.exists()

            # 4. Now drive the exact workflow via keyboard + IntelliSense:
            #    type `dbt run --target ` -> arrow to `stage` -> Tab -> `--sel` -> Tab -> `+surv` -> Tab -> `+` -> Enter!
            inp.value = ""
            await pilot.pause()
            for ch in "dbt run --target ":
                await pilot.press(ch)
            await pilot.pause()
            comp = app.screen.query_one("#cmd-completions", OptionList)
            assert comp.display
            # dev is 0, stage is 1
            await pilot.press("down", "tab")
            await pilot.pause()
            assert inp.value == "dbt run --target stage "

            for ch in "--sel":
                await pilot.press(ch)
            await pilot.pause()
            await pilot.press("tab")
            await pilot.pause()
            assert inp.value == "dbt run --target stage --select "
            assert comp.display  # auto-retriggered with models/methods!

            for ch in "+surv":
                await pilot.press(ch)
            await pilot.pause()
            assert comp.display
            await pilot.press("tab")
            await pilot.pause()
            assert inp.value == "dbt run --target stage --select +survey_invite"

            await pilot.press("+")
            await pilot.pause()
            assert inp.value == "dbt run --target stage --select +survey_invite+"
            assert not comp.display  # quiet so single Enter runs immediately!

            # 5. Press Enter ONCE -> runs immediately as a structured dbt run in Runs!
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not isinstance(app.screen, CommandRunnerScreen)
            assert recorded_args_file.exists()
            executed = json.loads(recorded_args_file.read_text(encoding="utf-8"))
            assert "run" in executed
            assert "--target" in executed and executed[executed.index("--target") + 1] == "stage"
            assert "--select" in executed and executed[executed.index("--select") + 1] == "+survey_invite+"

            # Structured node result appeared in Runs history and workspace default target remained `dev`!
            assert app.runs.records
            latest = app.runs.records[0]
            assert latest.status == "success"
            assert "model.analytics.survey_invite" in latest.nodes
            assert latest.nodes["model.analytics.survey_invite"].rows_affected == 42
            assert app._destination_target is not None and app._destination_target.name == "dev"

            # 6. Press Alt+X -> Up arrow recalls the last command from workspace history!
            await pilot.press("alt+x")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, CommandRunnerScreen)
            await pilot.press("up")
            await pilot.pause()
            assert app.screen.query_one("#cmd-input", Input).value == "dbt run --target stage --select +survey_invite+"

            # 7. Down + Enter explicitly navigated completion accepts instead of submitting;
            #    Ctrl+Space on empty input opens dbt command suggestions; clicking completion inserts & keeps focus.
            inp2 = app.screen.query_one("#cmd-input", Input)
            inp2.value = ""
            await pilot.pause()
            await pilot.press("ctrl+space")
            await pilot.pause()
            comp2 = app.screen.query_one("#cmd-completions", OptionList)
            assert comp2.display
            await pilot.press("down", "enter")
            await pilot.pause()
            assert isinstance(app.screen, CommandRunnerScreen)
            assert inp2.value.startswith("dbt ")
            assert app.screen.focused is inp2

            # Click a flag completion directly with the mouse.
            inp2.value = "dbt run --target "
            inp2.cursor_position = len(inp2.value)
            await pilot.pause()
            assert comp2.display
            await pilot.click(offset=(comp2.content_region.x + 2, comp2.content_region.y + 1))
            await pilot.pause()
            assert inp2.value == "dbt run --target stage "
            assert app.screen.focused is inp2

            # Commands carrying --vars are executed cleanly without saving --vars values into history or run label.
            inp2.value = "dbt run --target stage --select survey_invite --vars '{lookback_days: 7}'"
            inp2.cursor_position = len(inp2.value)
            await pilot.pause()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not isinstance(app.screen, CommandRunnerScreen)
            assert "lookback_days" not in app.runs.records[0].label
            assert all("lookback_days" not in cmd for cmd in app._command_history.get(app._workspace_key, []))
    finally:
        dbt_run_mod.find_dbt_runtime = orig_find


@async_test
async def test_tui_command_button_respects_disabled_dbt_workspace(tmp_path, parquet_source):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    assert not session.dbt_enabled
    app = DataPugApp(session)
    async with app.run_test(size=(120, 36)) as pilot:
        cmd_btn = app.query_one("#header-command", Button)
        assert cmd_btn.display and cmd_btn.is_on_screen
        assert await pilot.click(cmd_btn)
        await pilot.pause()
        assert isinstance(app.screen, CommandRunnerScreen)
        assert app.screen._dbt_ctx is None
        inp = app.screen.query_one("#cmd-input", Input)
        for ch in "dbt run --t":
            await pilot.press(ch)
        await pilot.pause()
        # Disabled dbt workspace must never offer dbt CLI completions.
        assert not app.screen.query_one("#cmd-completions", OptionList).display
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, CommandRunnerScreen)
