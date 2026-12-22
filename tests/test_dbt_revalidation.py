"""Tests for historical dbt run inspection, local log viewing, and explicit revalidation."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest
from textual.widgets import Button, Static, TextArea

from datapug_dbt import dbt_run as dbt
from datapug_dbt.dbt_investigation import Sample
from datapug_dbt.dbt_profiles import route_fingerprint
from datapug_dbt.dbt_revalidation import inspect_historical_run, read_local_dbt_log
from datapug_dbt.run_history import RunHistory, RunNode, RunRecord
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_investigation import CapturedEvidence, InvestigationScreen, RunRevalidateScreen
from datapug.tui.session import Session
from datapug_dbt.tui.workspace_runs import _Held
from tests.test_dbt_investigation import TEST_ID, open_report, report
from tests.test_native_tui import async_test


def test_run_history_persists_invocation_and_relative_dirs_safely(tmp_path):
    store = RunHistory(tmp_path)
    inv = "12345678-1234-1234-1234-123456789abc"
    rec = RunRecord(
        "r1",
        "ws-1",
        "C:/proj",
        "Build",
        "demo / dev",
        10.0,
        status="failed",
        finished=12.0,
        exit_code=1,
        invocation_id=inv,
        artifact_dir="target/dev/.datapug-vars",
        log_dir="logs",
    )
    store.save(rec)
    loaded, = RunHistory(tmp_path).load("ws-1", "C:/proj")
    assert loaded.invocation_id == inv
    assert loaded.artifact_dir == "target/dev/.datapug-vars"
    assert loaded.log_dir == "logs"

    # Unsafe paths / non-UUIDs are stripped on encode and rejected if tampered on disk.
    bad = replace(rec, id="r2", invocation_id="not-a-uuid", artifact_dir="../escape", log_dir="C:/abs/logs")
    store.save(bad)
    loaded2 = [r for r in RunHistory(tmp_path).load("ws-1", "C:/proj") if r.id == "r2"][0]
    assert loaded2.invocation_id == "" and loaded2.artifact_dir == "" and loaded2.log_dir == ""

    journal_path = tmp_path / "dbt-runs.json"
    doc = json.loads(journal_path.read_text(encoding="utf-8"))
    doc["runs"][0]["artifact_dir"] = "../tampered"
    journal_path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError):
        RunHistory(tmp_path).load("ws-1", "C:/proj")


def test_inspect_historical_run_reports_drift_reads_log_and_revalidates_matching_artifacts(tmp_path):
    run, result, _, settings = report(tmp_path, stored=False)
    log_path = run.log_dir / "dbt.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\x1b[31mERROR\x1b[0m failed relationship test\n", encoding="utf-8")

    # Build a RunRecord matching what WorkspaceRuns persists.
    assert run.target is not None and result.invocation_route is not None
    digest = route_fingerprint(run.target, result.invocation_route)
    record = RunRecord(
        "hist1",
        "ws",
        str(run.root),
        "Build",
        "demo / dev",
        100.0,
        status="failed",
        finished=105.0,
        exit_code=1,
        nodes={
            n.unique_id: RunNode(
                n.unique_id, n.status, n.reason, n.path, n.row, n.source_revision
            )
            for n in result.nodes
        },
        file=run.model_path,
        invocation_id=result.invocation_id,
        artifact_dir=run.artifact_dir.relative_to(run.root).as_posix(),
        log_dir=run.log_dir.relative_to(run.root).as_posix(),
        route_digest=digest,
    )

    capture = CapturedEvidence(TEST_ID, '', Sample(('id',), ((1,),)), (0, 0), None)
    model, test = result.nodes
    held = _Held(record, capture, model.unique_id, model.path, test.path, test.source_revision)
    reviewed = replace(run, selected_ids=(model.unique_id, TEST_ID), model_inputs=((model.path, run.source_revision),))
    passed = replace(test, status='pass', evidence=None)
    fresh = replace(result, exit_code=0, nodes=(model, passed), invocation_id='bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
                    artifact_revision=(test.evidence.stamps[0], test.evidence.stamps[1], ()))
    assert held.passed(reviewed, fresh)
    assert not held.passed(replace(reviewed, verb='compile'), fresh)
    assert not held.passed(reviewed, replace(fresh, invocation_id=record.invocation_id))
    assert not held.passed(reviewed, replace(fresh, nodes=(model,)))
    assert not held.passed(reviewed, replace(fresh, nodes=(model, replace(passed, status='skipped'))))
    assert not held.passed(reviewed, replace(fresh, nodes=(replace(model, source_revision='a' * 64), passed)))
    assert not held.passed(reviewed, replace(fresh, invocation_route=replace(result.invocation_route, schema='other')))

    insp = inspect_historical_run(record, target_settings=settings)
    assert insp.log_file == log_path
    assert "ERROR failed relationship test" in read_local_dbt_log(log_path)
    assert "\x1b[" not in read_local_dbt_log(log_path)
    assert insp.revalidated_run is not None
    assert TEST_ID in insp.revalidated_evidence
    assert all(state == "unchanged" for _, state in insp.file_changes)
    # Highlighting an unavailable specific test must NEVER silently substitute another test.
    assert insp.preferred_node_id(TEST_ID) == TEST_ID
    assert insp.preferred_node_id("test.demo.unavailable_other_test") == ""
    assert insp.preferred_node_id("model.demo.orders") == TEST_ID

    # Legacy records without invocation_id or route_digest stay inspectable (drift/log) but cannot revalidate DB reads.
    legacy_no_inv = replace(record, invocation_id="")
    insp_no_inv = inspect_historical_run(legacy_no_inv, target_settings=settings)
    assert insp_no_inv.revalidated_run is None and not insp_no_inv.revalidated_evidence
    assert "no saved invocation id" in insp_no_inv.artifact_status.lower()
    assert insp_no_inv.log_file == log_path

    legacy_no_digest = replace(record, route_digest="")
    insp_no_digest = inspect_historical_run(legacy_no_digest, target_settings=settings)
    assert insp_no_digest.revalidated_run is None and not insp_no_digest.revalidated_evidence
    assert "destination fingerprint" in insp_no_digest.artifact_status.lower()

    # Modifying the test file on disk is flagged and blocks stale revalidation.
    (run.root / "models/schema.yml").write_text("# changed later\n", encoding="utf-8")
    insp_dirty = inspect_historical_run(record, target_settings=settings)
    assert ("models/schema.yml", "modified since run") in insp_dirty.file_changes
    assert TEST_ID not in insp_dirty.revalidated_evidence

    # Overwriting artifacts with a newer invocation blocks revalidation cleanly.
    manifest_file = run.artifact_dir / "manifest.json"
    mdata = json.loads(manifest_file.read_text(encoding="utf-8"))
    mdata["metadata"]["invocation_id"] = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    manifest_file.write_text(json.dumps(mdata), encoding="utf-8")
    insp_stale = inspect_historical_run(record, target_settings=settings)
    assert insp_stale.revalidated_run is None
    assert "different invocations" in insp_stale.artifact_status or "newer invocation" in insp_stale.artifact_status


@async_test
async def test_tui_restored_run_stays_non_executing_until_explicit_revalidation_and_views_log(tmp_path):
    run, result, _, _ = report(tmp_path, stored=False)
    log_path = run.log_dir / "dbt.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("12:00:01 Finished running 1 data test with 1 error\n", encoding="utf-8")

    app = DataPugApp(Session(data_dir=tmp_path / "state"))
    async with app.run_test(size=(140, 50)) as pilot:
        await open_report(pilot, app, run, result)
        await pilot.press("escape")
        run_id = app.runs.records[0].id

    # Restart into a fresh session: restored run is display-only until user explicitly revalidates.
    restored = DataPugApp(Session(data_dir=tmp_path / "state"))
    async with restored.run_test(size=(140, 50)) as pilot:
        restored.show_runs()
        await restored.workers.wait_for_complete()
        await pilot.pause()
        record, = restored.runs.records
        assert record.id == run_id and record.invocation_id == result.invocation_id
        assert not restored.runs.can_repeat(run_id)
        assert not restored.runs.can_investigate(run_id, TEST_ID)
        assert restored.runs_panel.select_run_node(run_id, TEST_ID)
        assert 'revalidate' in restored.runs_panel.investigation_unavailable()
        assert not restored.runs_panel.investigate_selected()
        assert not restored.session.history and restored.screen is restored.screen_stack[0]

        # Open explicit Context / Log… revalidation modal.
        assert await pilot.click("#runs-revalidate")
        await pilot.pause()
        assert isinstance(restored.screen, RunRevalidateScreen)
        assert "unchanged" in str(restored.screen.query_one("#reval-files", Static).content)

        # View local dbt.log directly in modal.
        assert await pilot.click("#reval-log")
        await pilot.pause()
        log_view = restored.screen.query_one("#reval-log-text", TextArea)
        assert log_view.display and "Finished running 1 data test" in log_view.text

        # Explicitly open InvestigationScreen (still zero automatic DB reads).
        assert await pilot.click("#reval-investigate")
        await pilot.pause()
        assert isinstance(restored.screen, InvestigationScreen)
        assert restored.screen.sample is None
        assert not restored.screen.query_one('#invest-cancel').display and not restored.session.history
        await pilot.press("escape")
        await pilot.press("escape")
        assert not restored.runs.can_investigate(run_id, TEST_ID) and not restored.runs.can_repeat(run_id)


def test_revalidation_refuses_destination_drift_under_same_profile_and_target_name(tmp_path):
    """If the same profile/target now points to a different host or schema, destination continuity fails."""
    import yaml

    run, result, _, settings = report(tmp_path, stored=False)
    assert run.target is not None and result.invocation_route is not None
    digest = route_fingerprint(run.target, result.invocation_route)
    record = RunRecord(
        "hist-drift",
        "ws",
        str(run.root),
        "Build",
        "demo / dev",
        100.0,
        status="failed",
        finished=105.0,
        exit_code=1,
        nodes={
            n.unique_id: RunNode(n.unique_id, n.status, n.reason, n.path, n.row, n.source_revision)
            for n in result.nodes
        },
        file=run.model_path,
        invocation_id=result.invocation_id,
        artifact_dir=run.artifact_dir.relative_to(run.root).as_posix(),
        log_dir=run.log_dir.relative_to(run.root).as_posix(),
        route_digest=digest,
    )

    # Confirm route_digest persists cleanly with zero host/user/db leakage, and rejects tampering.
    store = RunHistory(tmp_path / "journal")
    store.save(record)
    raw = (tmp_path / "journal" / "dbt-runs.json").read_text(encoding="utf-8")
    assert digest in raw
    assert "localhost" not in raw and "warehouse" not in raw and "analyst" not in raw

    # Same profile ("demo") and target ("dev"), but host now points to staging.internal!
    profiles_path = run.root / "profiles.yml"
    prof = yaml.safe_load(profiles_path.read_text(encoding="utf-8"))
    prof["demo"]["outputs"]["dev"]["host"] = "staging.internal"
    profiles_path.write_text(yaml.safe_dump(prof), encoding="utf-8")

    insp = inspect_historical_run(record, target_settings=settings)
    assert insp.revalidated_run is None
    assert not insp.revalidated_evidence
    assert "destination changed" in insp.route_status.lower()
    assert "destination continuity" in insp.artifact_status.lower()


def test_run_history_loads_legacy_journal_without_route_digest_and_rejects_tampered_digest(tmp_path):
    store = RunHistory(tmp_path)
    rec = RunRecord(
        "r1",
        "ws",
        "C:/proj",
        "Build",
        "demo / dev",
        10.0,
        status="failed",
        finished=12.0,
        exit_code=1,
        route_digest="a" * 64,
    )
    store.save(rec)
    path = tmp_path / "dbt-runs.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["runs"][0]["route_digest"]
    original = json.dumps(doc).encode("utf-8")
    path.write_bytes(original)
    loaded, = RunHistory(tmp_path).load("ws", "C:/proj")
    assert loaded.route_digest == ""
    assert path.read_bytes() == original  # No rewrite on load!

    doc["runs"][0]["route_digest"] = "not-a-sha256"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError):
        RunHistory(tmp_path).load("ws", "C:/proj")

