"""Real Textual multi-file review with a native D1 contract harness and scripted AI."""
from __future__ import annotations

import asyncio
import json

import pytest
from textual.widgets import Button, OptionList, TextArea
from textual.worker import WorkerCancelled

from datapug.ai import client
from datapug.sql import relation_name
from datapug.ai.dbt_workflow_run import WorkflowValidation
from datapug.tui import dbt_workflow as workflow_ui
from datapug.tui.app import DataPugApp
from datapug.tui.pending_edits import NewFileReview
from datapug.tui.session import Session
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_ai_create import offline_manifest
from tests.test_dbt_ai_yaml import calls, provider, send
from tests.test_dbt_exchange import project, put
from tests.test_inline_apply import apply_area, open_review_path
from tests.toolbar_support import choose_action


_STAGING = "models/staging/stg_records.sql"
_MART = "models/marts/dim_records.sql"
_SOURCES = "models/staging/sources.yml"
_PROPERTIES = "models/schema.yml"
_ORIGINAL = "-- retain authored source convention\nselect id\nfrom {{ source('landing', 'records') }}\n"
_UPDATED = _ORIGINAL.replace("select id\n", "select id, label\n")
_MART_SQL = "select id, label from {{ ref('stg_records') }}\nwhere id > 1\n"
_SOURCE_TEXT = ("version: 2\nsources:\n  - name: landing\n    schema: main\n"
                "    meta: {owner: analytics} # keep metadata\n    tables:\n      - name: records\n"
                "        description: Raw records\n        columns:\n          - name: id\n            description: Stable key\n")
_PROPERTY_TEXT = ("version: 2\nmodels:\n  - name: stg_records\n    description: Keep staging description\n"
                  "    columns:\n      - name: id\n        description: Keep key description\n        tests: [not_null]\n")


def setup_project(tmp_path):
    home = project(tmp_path, extra={"profile": "demo", "config-version": 2})
    put(home, "profiles.yml", "demo:\n  target: dev\n  outputs:\n    dev:\n      type: postgres\n"
        "      dbname: isolated_workflow\n      schema: analytics\n")
    put(home, _STAGING, _ORIGINAL)
    put(home, _SOURCES, _SOURCE_TEXT)
    put(home, _PROPERTIES, _PROPERTY_TEXT)
    return home


def plan_payload():
    def model(path, name, action, layer, dependency):
        return {"kind": "model", "path": path, "name": name, "action": action,
                "layer": layer, "grain": "one row per id", "keys": ["id"], "materialization": "view",
                "depends_on": [dependency], "columns": ["id", "label"], "schema_path": _PROPERTIES,
                "warnings": []}
    return {"files": [
        {"kind": "source", "path": _SOURCES, "action": "modify"},
        model(_STAGING, "stg_records", "modify", "staging", "source:landing.records"),
        model(_MART, "dim_records", "create", "mart", "stg_records"),
        {"kind": "properties", "path": _PROPERTIES, "action": "modify"},
    ], "sources": [{"path": _SOURCES, "schema": "main", "table": "records", "catalog": relation_name("records")}]}


def stage_payload():
    columns = [{"name": "id", "tests": ["not_null", "unique"]}, {"name": "label"}]
    return [
        {"kind": "source", "schema": "main", "table": "records", "columns": [{"name": "id"}, {"name": "label"}]},
        {"kind": "model", "path": _STAGING, "edits": [{"old_text": "select id\n", "new_text": "select id, label\n"}]},
        {"kind": "model", "path": _MART, "sql": _MART_SQL},
        {"kind": "properties", "model": "stg_records", "columns": columns},
        {"kind": "properties", "model": "dim_records", "columns": columns},
    ]


def workflow_provider(monkeypatch, *, repair=False):
    steps = [
        (("discover_dbt_project", {}),),
        (("read_dbt_project", {"path": "dbt_project.yml"}), ("read_dbt_project", {"path": _STAGING}),
         ("read_dbt_project", {"path": _SOURCES}), ("read_dbt_project", {"path": _PROPERTIES}),
         ("refresh_dbt_schema", {})),
        (("inspect_dbt_model", {"name": "stg_records"}),),
        (("plan_dbt_workflow", {"plan": plan_payload()}),),
        (("stage_dbt_workflow", {"edits": stage_payload()}),),
    ]
    requests = []
    old_filter = "where id > 1"

    def respond(messages, tools):
        nonlocal old_filter
        for message in messages:
            if message["role"] == "tool":
                assert "error" not in json.loads(message["content"]), message["content"]
        requests.append(messages[-1]["role"])
        if steps:
            assert "discover_dbt_project" in tools
            return calls(*steps.pop(0))
        if repair and messages[-1]["role"] == "user" and "scoped dbt verification failed" in messages[-1]["content"]:
            new_filter = "where id >= 1" if old_filter == "where id > 1" else "where id > 1"
            operations = [{"kind": "model", "path": _MART,
                           "edits": [{"old_text": old_filter, "new_text": new_filter}]},
                          {"kind": "properties", "model": "dim_records", "columns": [
                              {"name": "id", "tests": ["not_null", "unique"]}, {"name": "label"}]}]
            old_filter = new_filter
            return calls(("stage_dbt_workflow", {"edits": operations}))
        return stream_response(completed("The planned files are staged for review."))

    provider(monkeypatch, respond)
    return requests


def make_app(tmp_path, source, *, automatic=False):
    session = Session({source.id: source}, data_dir=tmp_path / "state")
    session.update_settings(ai=client.AIConfig("http://localhost:9999/v1", "test"), remember_ai_key=False,
                            ai_auto_accept=automatic, ai_allow_schema_refreshes=True)
    return DataPugApp(session)


async def attach_project(app, pilot, home):
    assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
    await app.workers.wait_for_complete()
    app.open_dbt_file(str(home), _STAGING)
    await pilot.pause()


async def wait_for_workflow(chat):
    async with asyncio.timeout(15):
        while chat.worker is not None:
            worker = chat.worker
            await worker.wait()
            assert chat.worker is not worker, "A finished workflow worker was not released"


def test_workflow_hunk_file_bundle_review_and_execution_gate(tmp_path, monkeypatch, d1_source, d1_harness):
    home = setup_project(tmp_path)
    monkeypatch.setenv("DBT_PROFILES_DIR", str(home))
    workflow_provider(monkeypatch)
    async def forbidden(*args, **kwargs):
        pytest.fail("Save-only Apply must not execute dbt")
    monkeypatch.setattr(workflow_ui, "validate_workflow", forbidden)

    async def scenario():
        app = make_app(tmp_path, d1_source)
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            before_requests = len(d1_harness.requests)
            await send(app, pilot, "Propagate label into staging and a new dim_records mart with tests")
            chat = app.ai_panel.chat
            assert chat is not None
            assert chat.proposal is not None, chat.status_text + "\n" + chat.diagnostics.text
            assert len(d1_harness.requests) > before_requests  # Real adapter metadata refresh, not invented catalog entries.
            assert {option.id for option in app.query_one("#ai-review-files", OptionList).options} == {
                _STAGING, _MART, _SOURCES, _PROPERTIES}
            assert "dbt workflow plan" in chat.transcript and "modify" in chat.transcript and "create" in chat.transcript
            assert (home / _STAGING).read_text() == _ORIGINAL and not (home / _MART).exists()
            assert (home / _SOURCES).read_text() == _SOURCE_TEXT
            await apply_area(pilot, app.editor, 1)
            assert (home / _STAGING).read_text() == _UPDATED
            assert chat.question is None and chat.dbt_workflow_run is None
            assert (home / _PROPERTIES).read_text() == _PROPERTY_TEXT
            await open_review_path(app, pilot, _MART)
            assert isinstance(app.screen, NewFileReview)
            assert await pilot.click(app.screen.query_one("#apply-file", Button))
            await pilot.pause()
            assert (home / _MART).read_text() == _MART_SQL and chat.question is None
            assert await pilot.click(f"#conversation-{chat.id} .conversation-select")
            await pilot.pause()
            (home / "profiles.yml").unlink()  # Saving does not require a runnable dbt target.
            assert await pilot.click("#ai-apply")
            await pilot.pause()
            assert chat.worker is None and chat.question is None
            assert not app.query_one("#ai-question").is_on_screen
            assert "Keep key description" in (home / _PROPERTIES).read_text()
            assert "owner: analytics" in (home / _SOURCES).read_text()
            assert chat.status == "idle" and chat.proposal is None, chat.status_text
            assert "Files saved" in chat.status_text and "published" in chat.transcript
            assert not app.session.history and not (home / "target").exists()
    asyncio.run(scenario())
    manifest = offline_manifest(tmp_path, home)
    assert manifest["nodes"]["model.demo.dim_records"]["depends_on"]["nodes"] == ["model.demo.stg_records"]
    tests = [node for node in manifest["nodes"].values() if node["resource_type"] == "test"]
    assert {node["test_metadata"]["name"] for node in tests} == {"not_null", "unique"}
    assert {dependency for node in tests for dependency in node["depends_on"]["nodes"]} == {
        "model.demo.stg_records", "model.demo.dim_records"}


@pytest.mark.parametrize("failures,automatic", [(1, False), (1, True), (4, True)],
                         ids=["manual-repair-review", "repairs-and-passes", "bounded-three-repairs"])
def test_authorized_workflow_repairs_are_reviewed_and_bounded(tmp_path, monkeypatch, d1_source, failures, automatic):
    home = setup_project(tmp_path)
    workflow_provider(monkeypatch, repair=True)
    validations = []

    async def validate(session, source_id, root, model_paths, **options):
        assert options["current"]() and options["brownfield"] and options["hooks"] == ("compile",)
        assert tuple(model_paths) == (_STAGING, _MART)
        validations.append((home / _MART).read_text())
        options["progress"]("Running dbt compile with downstream dependents")
        passed = len(validations) > failures
        return WorkflowValidation(success=passed,
                                  statuses={"parse": "passed", "compile": "passed" if passed else "failed",
                                            "build": "not run", "run": "not run", "test": "not run"},
                                  feedback="dim_records: scoped compile failed; inspect the planned filter.", retryable=not passed)
    monkeypatch.setattr(workflow_ui, "validate_workflow", validate)

    async def scenario():
        app = make_app(tmp_path, d1_source, automatic=automatic)
        app.session.update_settings(ai_post_hooks=("compile",))
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await choose_action(app, pilot, "open-ai")
            app.query_one("#ai-input", TextArea).load_text("Update the records layer and create dim_records with tests")
            app.ai_panel.action_send()
            chat = app.ai_panel.chat
            assert chat is not None
            if not automatic:
                await app.workers.wait_for_complete()
                assert chat.proposal is not None and not (home / _MART).exists(), chat.status_text
                await pilot.pause()
                await apply_area(pilot, app.editor, 1)
                assert not validations and (home / _STAGING).read_text() == _UPDATED
                assert await pilot.click("#ai-apply")
            await wait_for_workflow(chat)
            await pilot.pause()
            if not automatic:
                assert len(validations) == 1 and chat.proposal is not None, chat.status_text
                assert (home / _MART).read_text() == _MART_SQL  # A repair remains a diff until Apply.
                assert "where id >= 1" in chat.proposal.dbt_drafts[0].text
                assert await pilot.click("#ai-apply")
                await wait_for_workflow(chat)
                await pilot.pause()
            assert len(validations) == min(failures + 1, 4), chat.status_text + "\n" + chat.diagnostics.text
            assert chat.dbt_workflow_run is not None
            assert chat.dbt_workflow_run.repairs == min(failures, 3)
            assert "Keep staging description" in (home / _PROPERTIES).read_text()
            assert (home / _STAGING).read_text() == _UPDATED
            assert all(validations[i] != validations[i - 1] for i in range(1, len(validations)))
            assert chat.question is None and chat.proposal is None
            assert chat.status == ("idle" if failures == 1 else "error"), chat.status_text
            assert "compile: passed" in chat.status_text if failures == 1 else "Repair limit" in chat.status_text
            assert "not run" in chat.transcript and not app.session.history
    asyncio.run(scenario())


def test_cancel_validation_keeps_saved_files_and_revokes_repair(tmp_path, monkeypatch, d1_source):
    home = setup_project(tmp_path)
    requests = workflow_provider(monkeypatch, repair=True)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def validate(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    monkeypatch.setattr(workflow_ui, "validate_workflow", validate)

    async def scenario():
        app = make_app(tmp_path, d1_source, automatic=True)
        app.session.update_settings(ai_post_hooks=("compile",))
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await choose_action(app, pilot, "open-ai")
            app.query_one("#ai-input", TextArea).load_text("Update staging and add a records mart with tests")
            app.ai_panel.action_send()
            chat = app.ai_panel.chat
            assert chat is not None
            await asyncio.wait_for(started.wait(), 5)
            count = len(requests)
            worker = chat.worker
            assert worker is not None
            app.ai_panel.action_cancel()
            await asyncio.wait_for(stopped.wait(), 5)
            with pytest.raises(WorkerCancelled):
                await worker.wait()
            assert chat.status == "cancelled" and "retained" in chat.status_text
            assert (home / _STAGING).read_text() == _UPDATED and (home / _MART).read_text() == _MART_SQL
            assert len(requests) == count and not app.session.busy and chat.proposal is None
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["checks-disabled", "execution-disabled", "profile-changed", "hooks-restored", "configured"])
def test_workflow_execution_respects_settings_and_reviewed_target(tmp_path, monkeypatch, d1_source, mode):
    home = setup_project(tmp_path)
    requests = workflow_provider(monkeypatch)
    dispatched = []
    hooks = ("list", "test", "compile", "run", "build")

    async def validate(*args, **kwargs):
        assert mode == "configured" and kwargs["current"]()
        dispatched.append(kwargs["hooks"])
        return WorkflowValidation(success=True, statuses=dict.fromkeys(("parse", *hooks), "passed"),
                                  feedback="", retryable=False)
    monkeypatch.setattr(workflow_ui, "validate_workflow", validate)

    async def scenario():
        app = make_app(tmp_path, d1_source, automatic=True)
        app.session.update_settings(ai_post_hooks=hooks, ai_test_queries=mode != "checks-disabled",
                                    ai_allow_query_execution=mode != "execution-disabled")
        if mode in {"profile-changed", "hooks-restored"}:
            await_lane = app.ai_chats._await_context_lane

            async def change_while_queued(chat, generation):
                await await_lane(chat, generation)
                if chat.dbt_workflow_run is not None:
                    if mode == "profile-changed":
                        put(home, "profiles.yml", "demo: {target: other, outputs: {other: {type: postgres, schema: prod}}}\n")
                    else:
                        app.session.update_settings(ai_post_hooks=())
                        app.session.update_settings(ai_post_hooks=hooks)

            monkeypatch.setattr(app.ai_chats, "_await_context_lane", change_while_queued)
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await choose_action(app, pilot, "open-ai")
            app.query_one("#ai-input", TextArea).load_text("Update staging and create the dim_records mart with tests")
            app.ai_panel.action_send()
            chat = app.ai_panel.chat
            assert chat is not None
            await wait_for_workflow(chat)
            assert chat.question is None and not app.query_one("#ai-question").is_on_screen
            assert dispatched == ([hooks] if mode == "configured" else [])
            if mode == "configured":
                assert chat.status == "idle" and "isolated_workflow" in chat.transcript
                assert "; ".join(f"{hook}: passed" for hook in hooks) in chat.status_text
            elif mode in {"profile-changed", "hooks-restored"}:
                assert chat.status == "error" and "stopped" in chat.status_text
            else:
                assert chat.status == "idle" and "No dbt hooks ran" in chat.status_text
            assert (home / _MART).read_text() == _MART_SQL and not app.session.busy
            if mode == "checks-disabled":
                count = len(requests)
                app.session.update_settings(ai_allow_schema_refreshes=False)
                app.query_one("#ai-input", TextArea).load_text("Describe those tables again")
                app.ai_panel.action_send()
                await app.workers.wait_for_complete()
                assert len(requests) == count and "sharing permission changed" in chat.status_text
                assert (home / _STAGING).read_text() == _UPDATED
    asyncio.run(scenario())


def test_plan_field_feedback_recovers_without_exhausting_provider_rounds(tmp_path, monkeypatch, d1_source):
    home = setup_project(tmp_path)
    attempts = []
    bad = plan_payload()
    bad["files"][-1]["models"] = ["stg_records", "dim_records"]

    def respond(messages, tools):
        step = len(attempts)
        attempts.append(step)
        assert 'profile_dbt_table' not in tools
        if step == 0:
            return calls(("discover_dbt_project", {}))
        if step == 1:
            return calls(*(("read_dbt_project", {"path": path}) for path in
                           ("dbt_project.yml", _STAGING, _SOURCES, _PROPERTIES)))
        if step == 2:
            return calls(("inspect_dbt_table", {"table": "records"}))
        if step == 3:
            receipt = json.loads(messages[-1]["content"])
            assert receipt["refreshed_this_workflow"] and receipt["table"] == relation_name("records")
            return calls(("edit_dbt_yaml", {"path": _PROPERTIES, "old_text": "Keep key description", "new_text": "clobbered"}))
        if step == 4:
            assert "unavailable" in json.loads(messages[-1]["content"])["error"]
            return calls(("plan_dbt_workflow", {"plan": bad}))
        if step == 5:
            error = json.loads(messages[-1]["content"])["error"]
            assert "plan.files[3]" in error and "models" in error and "schema_path" in error
            assert (home / _PROPERTIES).read_text() == _PROPERTY_TEXT and not (home / _MART).exists()
            return calls(("plan_dbt_workflow", {"plan": plan_payload()}))
        if step == 6:
            assert json.loads(messages[-1]["content"])["planned"]
            return calls(("stage_dbt_workflow", {"edits": stage_payload()[::-1]}))
        assert step == 7 and json.loads(messages[-1]["content"])["pending_apply"]
        return stream_response(completed("The full layer is ready for review."))

    provider(monkeypatch, respond)
    async def scenario():
        app = make_app(tmp_path, d1_source)
        app.session.update_settings(ai_test_queries=False)
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await send(app, pilot, "Build a multi-model records layer and its tests")
            chat = app.ai_panel.chat
            assert chat is not None
            assert chat.proposal is not None, chat.status_text
            assert len(attempts) == 8 and not (home / _MART).exists()
            assert await pilot.click("#ai-apply")
            await wait_for_workflow(chat)
            assert (home / _MART).read_text() == _MART_SQL
            assert (home / _STAGING).read_text() == _UPDATED
            assert "Keep key description" in (home / _PROPERTIES).read_text()
            assert "clobbered" not in (home / _PROPERTIES).read_text()
            assert chat.proposal is None and not app.session.history
            app.session.update_settings(ai_allow_schema_refreshes=False)
            app.query_one("#ai-input", TextArea).load_text("Explain those database columns again")
            app.ai_panel.action_send()
            await app.workers.wait_for_complete()
            assert len(attempts) == 8 and "sharing permission changed" in chat.status_text
    asyncio.run(scenario())


def test_disconnected_workflow_stops_before_provider_planning(tmp_path, monkeypatch):
    from datapug.engine import DataSource
    from datapug.sql import ColumnDef

    home = setup_project(tmp_path)
    source = DataSource("offline", "Offline synthetic warehouse", "", "disconnected", "postgres",
                        datasets={relation_name("raw", "records"): {"rows": None, "columns":
                                  (ColumnDef("id", "integer"), ColumnDef("label", "text"))}}, default_schema="public")
    requests = []
    def respond(messages, tools):
        requests.append(messages[-1]["role"])
        if len(requests) == 1:
            return calls(("discover_dbt_project", {}))
        assert len(requests) == 2, "The provider kept planning against a disconnected catalog"
        assert json.loads(messages[-1]["content"])["connected"] is False
        return calls(("inspect_dbt_table", {"table": "raw.records"}))
    provider(monkeypatch, respond)

    async def scenario():
        app = make_app(tmp_path, source)
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await send(app, pilot, "Create a warehouse layer for customer retention, usage and billing")
            chat = app.ai_panel.chat
            assert chat is not None
            assert chat.status == "error", chat.status_text
            assert "disconnected" in chat.status_text and "Reconnect" in chat.status_text
            assert len(requests) == 2 and chat.proposal is None and app.query_one("#ai-apply", Button).disabled
            assert not (home / _MART).exists() and (home / _STAGING).read_text() == _ORIGINAL
            assert (home / _PROPERTIES).read_text() == _PROPERTY_TEXT
    asyncio.run(scenario())


def test_workflow_recovers_from_mid_turn_atem_leaked_tool_call_without_plan_error(tmp_path, monkeypatch, d1_source):
    home = setup_project(tmp_path)
    leaked = (
        '<|start|>assistant to=read_dbt_project<|message|><atem:function_calls>\n'
        '<atem:invoke name="read_dbt_project">\n'
        '<atem:parameter name="path">models/staging/stg_records.sql</atem:parameter>\n'
        '</atem:invoke>\n'
        '</atem:function_calls><|eom|>'
    )
    steps = [
        calls(("discover_dbt_project", {})),
        stream_response(completed(leaked)),
        calls(("read_dbt_project", {"path": "dbt_project.yml"}), ("read_dbt_project", {"path": _STAGING}),
              ("read_dbt_project", {"path": _SOURCES}), ("read_dbt_project", {"path": _PROPERTIES}),
              ("refresh_dbt_schema", {})),
        calls(("inspect_dbt_model", {"name": "stg_records"})),
        calls(("plan_dbt_workflow", {"plan": plan_payload()})),
        calls(("stage_dbt_workflow", {"edits": stage_payload()})),
        stream_response(completed("The planned files are staged for review.")),
    ]
    seen_steps = 0

    def respond(messages, tools):
        nonlocal seen_steps
        seen_steps += 1
        return steps.pop(0)

    provider(monkeypatch, respond)

    async def scenario():
        app = make_app(tmp_path, d1_source)
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await send(app, pilot, "Update stg_records and add dim_records with sources")
            chat = app.ai_panel.chat
            assert chat is not None
            assert chat.status == "idle", chat.status_text
            assert chat.proposal is not None, chat.status_text
            assert seen_steps == 7
            assert "<|start|>" not in chat.transcript and "<atem:" not in chat.transcript
            assert "complete workflow plan" not in chat.status_text.lower()
    asyncio.run(scenario())


def test_unrecovered_leaked_atem_tool_call_never_leaks_or_reports_missing_plan(tmp_path, monkeypatch, d1_source):
    home = setup_project(tmp_path)
    leaked = (
        '<|start|>assistant to=read_dbt_project<|message|><atem:function_calls>\n'
        '<atem:invoke name="read_dbt_project">\n'
        '<atem:parameter name="path">models/staging/stg_records.sql</atem:parameter>\n'
        '</atem:invoke>\n'
        '</atem:function_calls><|eom|>'
    )
    seen = []

    def respond(messages, tools):
        seen.append(len(seen))
        if len(seen) == 1:
            return calls(("discover_dbt_project", {}))
        return stream_response(completed(leaked))

    provider(monkeypatch, respond)

    async def scenario():
        app = make_app(tmp_path, d1_source)
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await send(app, pilot, "Update this model to add sources and make it dbt")
            chat = app.ai_panel.chat
            assert chat is not None
            assert chat.status == "error"
            assert chat.proposal is None
            assert "structured tool call" in chat.status_text
            assert "complete workflow plan" not in chat.status_text.lower()
            assert "<|start|>" not in chat.transcript and "<atem:" not in chat.transcript
    asyncio.run(scenario())


def test_readonly_project_discovery_plain_answer_does_not_fail_with_missing_plan(tmp_path, monkeypatch, d1_source):
    home = setup_project(tmp_path)
    step = 0

    def respond(messages, tools):
        nonlocal step
        step += 1
        if step == 1:
            return calls(("discover_dbt_project", {}))
        if step == 2:
            return calls(("read_dbt_project", {"path": _STAGING}))
        return stream_response(completed("stg_records selects id from source('landing', 'records')."))

    provider(monkeypatch, respond)

    async def scenario():
        app = make_app(tmp_path, d1_source)
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await send(app, pilot, "Which source does stg_records read from?")
            chat = app.ai_panel.chat
            assert chat is not None
            assert chat.status == "idle", chat.status_text
            assert chat.proposal is None
            assert "complete workflow plan" not in chat.status_text.lower()
            assert "landing" in chat.transcript
    asyncio.run(scenario())


def test_workflow_unplanned_sql_fence_after_discovery_still_requires_plan(tmp_path, monkeypatch, d1_source):
    home = setup_project(tmp_path)
    step = 0

    def respond(messages, tools):
        nonlocal step
        step += 1
        if step == 1:
            return calls(("discover_dbt_project", {}))
        return stream_response(completed("```sql\nselect 1 as id\n```"))

    provider(monkeypatch, respond)

    async def scenario():
        app = make_app(tmp_path, d1_source)
        async with app.run_test(size=(160, 66)) as pilot:
            await attach_project(app, pilot, home)
            await send(app, pilot, "Rewrite the model")
            chat = app.ai_panel.chat
            assert chat is not None
            assert chat.status == "error"
            assert chat.proposal is None
            assert "complete workflow plan" in chat.status_text.lower()
            assert (home / _STAGING).read_text() == _ORIGINAL
    asyncio.run(scenario())
