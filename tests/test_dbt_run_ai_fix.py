"""End-to-end Textual + local HTTP mock tests for AI fixing failed dbt runs."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from textual.widgets import Button, OptionList, TextArea

from datapug import dbt_run
from datapug.ai import client
from datapug.dbt_files import DbtFiles
from datapug.run_history import RunNode, RunRecord
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtRunScreen
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_ai_yaml import calls, project_app
from tests.test_dbt_exchange import project, put
from tests.test_dbt_run import _artifacts, _event
from tests.test_native_tui import async_test
from tests.test_problem_ai_fix import finish, transport
from tests.test_runs_panel import _fix_cell
from tests.test_sqlite_project_schema import settle_catalog


def _setup_project(tmp_path, files: dict[str, str], *, extra: dict | None = None):
    root = project(tmp_path, extra={"profile": "demo", **(extra or {})})
    put(root, "profiles.yml", "demo: {target: dev, outputs: {dev: {type: postgres, schema: scratch}}}\n")
    for rel, content in files.items():
        put(root, rel, content)
    return root


def _mock_dbt_build(monkeypatch, *, model_result=None, extra_nodes=(), exit_code=1, core_error: str = ""):
    async def execute(plan, args, events):
        _event(events, "MainReportVersion", "A001")
        _event(events, "AdapterRegistered", "E034")
        if core_error:
            _event(events, "MainEncounteredError", "Z002", exc=core_error)
            return exit_code
        _artifacts(plan, model_result=model_result or {"status": "success"}, extra=list(extra_nodes))
        return exit_code

    monkeypatch.setattr(dbt_run, "_execute", execute)


async def _start_build(app, root, *, select="*"):
    settings = app.session.dbt_target_settings(str(root))
    run_id = app.runs.start(
        lambda _: dbt_run.prepare_dbt_run(str(root), "", "", settings, "build", select=select),
        label="Build selection",
        vars_override="",
        file_guard=None,
        expected=None,
    )
    deadline = asyncio.get_running_loop().time() + 10
    while app.runs.busy and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert not app.runs.busy
    return run_id


@async_test
async def test_single_failure_fix_in_runs_preserves_running_chat_and_applies(tmp_path, monkeypatch):
    root = _setup_project(tmp_path, {
        "models/report.sql": "select bad_col from raw_orders\n",
        "models/other.sql": "select 1 as id\n",
    })
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    _mock_dbt_build(
        monkeypatch,
        model_result={"status": "error", "message": 'column "bad_col" does not exist'},
        extra_nodes=[
            ({"unique_id": "model.demo.other", "resource_type": "model", "package_name": "demo",
              "original_file_path": "models/other.sql"},
             {"status": "success"}),
        ],
        exit_code=1,
    )
    app = project_app(tmp_path, root)
    app.session.update_settings(ai_auto_accept=False)

    started, release = asyncio.Event(), asyncio.Event()
    turns = []

    async def respond(body):
        turns.append(body)
        messages = body["messages"]
        if messages[-1]["role"] == "user" and messages[-1]["content"] == "Existing chat":
            started.set()
            await release.wait()
            return stream_response(completed("Finished the unrelated chat."))
        if messages[-1]["role"] == "user":
            return calls(("edit_dbt_file", {
                "path": "models/report.sql",
                "old_text": "select bad_col from raw_orders",
                "new_text": "select order_id from raw_orders",
            }))
        return stream_response(completed("Replaced bad_col with order_id in models/report.sql."))

    transport(monkeypatch, respond)
    async with app.run_test(size=(148, 44)) as pilot:
        await settle_catalog(app, pilot)
        # Keep an existing AI conversation running in the background.
        app.action_ai()
        composer = app.ai_panel.query_one("#ai-input", TextArea)
        composer.load_text("Existing chat")
        app.ai_panel.action_send()
        await asyncio.wait_for(started.wait(), 3)
        previous = app.ai_panel.chat
        composer.load_text("Keep my draft")

        # Run dbt build -> fails on models/report.sql.
        await _start_build(app, root)
        await pilot.pause()

        panel = app.runs_panel
        listing = panel.query_one("#runs-nodes", OptionList)
        fix_all = panel.query_one("#runs-fix-all", Button)
        assert fix_all.display and str(fix_all.label) == "FIX ALL FAILURES"
        assert "[FIX]" in str(listing.get_option("model.demo.report").prompt)
        assert "[FIX]" not in str(listing.get_option("model.demo.other").prompt)

        node = app.runs.records[0].nodes["model.demo.report"]
        try:
            assert await pilot.click(listing, offset=_fix_cell(app, listing, node))
            await pilot.pause()
            chat = app.ai_panel.chat
            assert chat is not None and chat is not previous
            assert previous.worker is not None
        finally:
            release.set()
        await finish(app, pilot)

        fix_req = next(t for t in turns if "dbt run failure snapshot" in t["messages"][0]["content"])
        tool_names = {tool["function"]["name"] for tool in fix_req.get("tools", ())}
        assert {"list_dbt_files", "read_dbt_file", "edit_dbt_file"} <= tool_names
        assert not (tool_names & {"execute_dbt", "test_query", "sample_rows", "save_function", "query_history"})
        assert "Existing chat" not in str(fix_req) and "Keep my draft" not in str(fix_req)
        assert "Column not found." in fix_req["messages"][0]["content"]
        assert previous.input == "Keep my draft" and "Finished the unrelated chat." in previous.transcript

        # Manual review: disk unchanged until Apply.
        assert (root / "models/report.sql").read_text() == "select bad_col from raw_orders\n"
        assert chat.proposal is not None and [d.path for d in chat.proposal.dbt_drafts] == ["models/report.sql"]
        assert await pilot.click(app.ai_panel.query_one("#ai-apply", Button))
        await pilot.pause()
        assert (root / "models/report.sql").read_text() == "select order_id from raw_orders\n"
        assert (root / "models/other.sql").read_text() == "select 1 as id\n"
        assert not app.session.history


@async_test
async def test_fix_all_failures_stages_multi_file_bundle_with_inline_review_and_apply(tmp_path, monkeypatch):
    root = _setup_project(tmp_path, {
        "models/report.sql": "select wrong_col from raw_orders\n",
        "models/schema.yml": "version: 2\nmodels:\n  - name: report\n    columns:\n      - name: wrong_col\n        tests:\n          - not_null\n",
        "tests/check_report.sql": "select * from {{ ref('report') }} where bad_flag = 1\n",
    })
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    _mock_dbt_build(
        monkeypatch,
        model_result={"status": "error", "message": 'column "wrong_col" does not exist'},
        extra_nodes=[
            ({"unique_id": "test.demo.not_null_report_wrong_col.123456789a", "resource_type": "test",
              "package_name": "demo", "original_file_path": "models/schema.yml"},
             {"status": "fail", "failures": 3}),
            ({"unique_id": "test.demo.check_report", "resource_type": "test",
              "package_name": "demo", "original_file_path": "tests/check_report.sql"},
             {"status": "error", "message": 'column "bad_flag" does not exist'}),
        ],
        exit_code=1,
    )
    app = project_app(tmp_path, root)
    app.session.update_settings(ai_auto_accept=False)

    requests = []

    async def respond(body):
        requests.append(body)
        messages = body["messages"]
        if messages[-1]["role"] == "user":
            return calls(
                ("edit_dbt_file", {"path": "models/report.sql", "old_text": "wrong_col", "new_text": "order_id"}),
                ("edit_dbt_file", {"path": "models/schema.yml", "old_text": "name: wrong_col", "new_text": "name: order_id"}),
                ("edit_dbt_file", {"path": "tests/check_report.sql", "old_text": "bad_flag", "new_text": "is_valid"}),
            )
        return stream_response(completed("Staged fixes for all 3 failures across SQL, YAML, and singular test."))

    transport(monkeypatch, respond)
    async with app.run_test(size=(148, 44)) as pilot:
        await settle_catalog(app, pilot)
        # Keep an unlinked scratch query open (not any of the failing dbt files).
        app.editor.load_text("select 42")
        await _start_build(app, root)
        await pilot.pause()

        fix_all = app.runs_panel.query_one("#runs-fix-all", Button)
        assert fix_all.display and fix_all.is_on_screen
        assert await pilot.click(fix_all)
        await finish(app, pilot)

        assert requests and '"mode": "fix_all"' in requests[0]["messages"][0]["content"]
        chat = app.ai_panel.chat
        assert chat is not None and chat.proposal is not None
        assert set(d.path for d in chat.proposal.dbt_drafts) == {
            "models/report.sql", "models/schema.yml", "tests/check_report.sql",
        }

        # Clicking a file in #ai-review-files opens inline review and keeps Apply enabled.
        review_list = app.ai_panel.query_one("#ai-review-files", OptionList)
        assert review_list.display and review_list.option_count == 3
        app.pending_edits.open(chat, "models/report.sql")
        await pilot.pause()
        assert app._dbt_file and app._dbt_file["path"] == "models/report.sql"
        apply_btn = app.ai_panel.query_one("#ai-apply", Button)
        assert not apply_btn.disabled

        # One Apply writes all 3 files atomically without executing SQL/dbt.
        assert await pilot.click(apply_btn)
        await pilot.pause()
        assert (root / "models/report.sql").read_text() == "select order_id from raw_orders\n"
        assert "name: order_id" in (root / "models/schema.yml").read_text()
        assert (root / "tests/check_report.sql").read_text() == "select * from {{ ref('report') }} where is_valid = 1\n"
        assert not app.session.history


@async_test
async def test_fix_all_failures_works_for_zero_node_run_failure(tmp_path, monkeypatch):
    root = _setup_project(tmp_path, {
        "models/report.sql": "select 1 as id\n",
        "models/schema.yml": "version: 2\nmodels: [}\n",
    })
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    _mock_dbt_build(
        monkeypatch,
        exit_code=2,
        core_error="Compilation Error: Error parsing models/schema.yml: yaml syntax error",
    )
    app = project_app(tmp_path, root)
    app.session.update_settings(ai_auto_accept=True)

    async def respond(body):
        messages = body["messages"]
        if messages[-1]["role"] == "user":
            return calls(("list_dbt_files", {"query": "schema"}))
        tool_result = json.loads(messages[-1]["content"])
        if "paths" in tool_result:
            return calls(("read_dbt_file", {"path": "models/schema.yml"}))
        if "text" in tool_result:
            return calls(("edit_dbt_file", {
                "path": "models/schema.yml",
                "old_text": "models: [}",
                "new_text": "models:\n  - name: report",
            }))
        return stream_response(completed("Fixed the YAML syntax in models/schema.yml."))

    transport(monkeypatch, respond)
    async with app.run_test(size=(148, 44)) as pilot:
        await settle_catalog(app, pilot)
        await _start_build(app, root)
        await pilot.pause()

        assert not app.runs.records[0].nodes
        fix_all = app.runs_panel.query_one("#runs-fix-all", Button)
        assert fix_all.display
        assert await pilot.click(fix_all)
        await finish(app, pilot)

        assert (root / "models/schema.yml").read_text() == "version: 2\nmodels:\n  - name: report\n"


@async_test
async def test_single_test_failure_can_inspect_and_fix_parent_model_sql(tmp_path, monkeypatch):
    root = _setup_project(tmp_path, {
        "models/report.sql": "select null as id\n",
        "models/schema.yml": "version: 2\nmodels:\n  - name: report\n    columns:\n      - name: id\n        tests:\n          - not_null\n",
    })
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    _mock_dbt_build(
        monkeypatch,
        model_result={"status": "success"},
        extra_nodes=[
            ({"unique_id": "test.demo.not_null_report_id.123456789a", "resource_type": "test",
              "package_name": "demo", "original_file_path": "models/schema.yml",
              "depends_on": {"nodes": ["model.demo.report"]}},
             {"status": "fail", "failures": 1}),
        ],
        exit_code=1,
    )
    app = project_app(tmp_path, root)
    app.session.update_settings(ai_auto_accept=True)

    async def respond(body):
        messages = body["messages"]
        if messages[-1]["role"] == "user":
            return calls(("read_dbt_file", {"path": "models/report.sql"}))
        tool_result = json.loads(messages[-1]["content"])
        if "text" in tool_result:
            return calls(("edit_dbt_file", {
                "path": "models/report.sql",
                "old_text": "select null as id",
                "new_text": "select 1 as id",
            }))
        return stream_response(completed("Fixed null id in models/report.sql."))

    transport(monkeypatch, respond)
    async with app.run_test(size=(148, 44)) as pilot:
        await settle_catalog(app, pilot)
        await _start_build(app, root)
        await pilot.pause()

        listing = app.runs_panel.query_one("#runs-nodes", OptionList)
        node = app.runs.records[0].nodes["test.demo.not_null_report_id.123456789a"]
        assert await pilot.click(listing, offset=_fix_cell(app, listing, node))
        await finish(app, pilot)

        assert (root / "models/report.sql").read_text() == "select 1 as id\n"


@async_test
async def test_historical_failed_run_from_disk_can_be_fixed_without_execution(tmp_path, monkeypatch):
    root = _setup_project(tmp_path, {"models/report.sql": "select 1)\n"})
    app = project_app(tmp_path, root)
    app.session.update_settings(ai_auto_accept=True)
    files = DbtFiles(root)
    rev = files.read("models/report.sql").revision
    saved = RunRecord(
        "hist1",
        app.session.source_key(),
        str(root),
        "Run model",
        "demo / dev",
        1700000000.0,
        status="failed",
        finished=1700000003.0,
        exit_code=1,
        nodes={"model.demo.report": RunNode(
            "model.demo.report", "error", "Check SQL syntax in the node and its macros.",
            "models/report.sql", 0, rev,
        )},
        file="models/report.sql",
    )
    app.runs.store.save(saved)

    async def respond(body):
        return stream_response(completed("```sql\nselect 1\n```"))

    transport(monkeypatch, respond)
    async with app.run_test(size=(148, 44)) as pilot:
        await settle_catalog(app, pilot)
        app.show_runs()
        await app.workers.wait_for_complete()
        await pilot.pause()

        listing = app.runs_panel.query_one("#runs-nodes", OptionList)
        assert app.runs_panel.query_one("#runs-fix-all", Button).display
        assert await pilot.click(listing, offset=_fix_cell(app, listing, saved.nodes["model.demo.report"]))
        await finish(app, pilot)

        assert (root / "models/report.sql").read_text() == "select 1\n"


@async_test
async def test_dbtignore_csv_header_confinement_and_stale_file_guards(tmp_path, monkeypatch):
    root = _setup_project(tmp_path, {
        "models/report.sql": "select bad_col from raw\n",
        "models/private.sql": "select 'super_secret_ignored_literal'\n",
        "seeds/input.csv": "id,id\n1,private_seed_row\n",
    })
    put(root, ".dbtignore", "models/private.sql\n")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    _mock_dbt_build(
        monkeypatch,
        model_result={"status": "error", "message": 'column "bad_col" does not exist'},
        extra_nodes=[
            ({"unique_id": "model.demo.private", "resource_type": "model", "package_name": "demo",
              "original_file_path": "models/private.sql"},
             {"status": "error", "message": 'column "x" does not exist'}),
            ({"unique_id": "seed.demo.input", "resource_type": "seed", "package_name": "demo",
              "original_file_path": "seeds/input.csv"},
             {"status": "error", "message": "duplicate column"}),
        ],
        exit_code=1,
    )
    app = project_app(tmp_path, root)
    app.session.update_settings(ai_auto_accept=False)

    requests = []
    tool_receipts = []

    async def respond(body):
        requests.append(body)
        messages = body["messages"]
        last = messages[-1]
        if last["role"] == "tool":
            tool_receipts.clear()
            tool_receipts.extend(json.loads(m["content"]) for m in messages if m["role"] == "tool")
        if '"mode": "fix_all"' not in messages[0]["content"]:
            # Single fix on ignored file -> advice only, no tools.
            return stream_response(completed("Remove models/private.sql from .dbtignore or fix it manually."))
        if last["role"] == "user":
            # Probe forbidden reads + edit CSV header + fix report.sql.
            return calls(
                ("read_dbt_file", {"path": "models/private.sql"}),
                ("read_dbt_file", {"path": "profiles.yml"}),
                ("read_dbt_file", {"path": "../outside.sql"}),
                ("edit_dbt_file", {"path": "seeds/input.csv", "old_text": "id,id", "new_text": "id,label"}),
                ("edit_dbt_file", {"path": "models/report.sql", "old_text": "bad_col", "new_text": "good_col"}),
            )
        return stream_response(completed("Fixed seed header and models/report.sql."))

    transport(monkeypatch, respond)
    async with app.run_test(size=(148, 44)) as pilot:
        await settle_catalog(app, pilot)
        await _start_build(app, root)
        await pilot.pause()

        # 1. Single [FIX] on ignored file is strictly advice-only with no tools or secret contents.
        listing = app.runs_panel.query_one("#runs-nodes", OptionList)
        private_node = app.runs.records[0].nodes["model.demo.private"]
        assert await pilot.click(listing, offset=_fix_cell(app, listing, private_node))
        await finish(app, pilot)
        assert requests and not requests[0].get("tools")
        assert "super_secret_ignored_literal" not in str(requests[0])
        assert app.ai_panel.query_one("#ai-apply", Button).disabled

        # 2. FIX ALL FAILURES excludes ignored file, preserves CSV rows, and blocks profiles.yml / traversal.
        app.show_runs()
        await pilot.pause()
        assert await pilot.click(app.runs_panel.query_one("#runs-fix-all", Button))
        await finish(app, pilot)
        all_text = str(requests[1:])
        assert "super_secret_ignored_literal" not in all_text
        assert "private_seed_row" not in all_text
        assert len(tool_receipts) == 5
        assert all("error" in r for r in tool_receipts[:3])  # private.sql, profiles.yml, ../outside.sql refused
        assert tool_receipts[3]["pending_apply"] is True and tool_receipts[4]["pending_apply"] is True

        # 3. External disk modification before Apply rejects stale overwrite.
        put(root, "models/report.sql", "select user_manual_edit from raw\n")
        assert await pilot.click(app.ai_panel.query_one("#ai-apply", Button))
        await pilot.pause()
        assert (root / "models/report.sql").read_text() == "select user_manual_edit from raw\n"
        assert (root / "seeds/input.csv").read_text() == "id,id\n1,private_seed_row\n"
        assert "changed" in app.ai_panel.chat.status_text.lower()


@async_test
async def test_missing_provider_opens_setup_without_request(tmp_path, monkeypatch):
    root = _setup_project(tmp_path, {"models/report.sql": "select bad_col from raw\n"})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    monkeypatch.setattr(client, "create_client", lambda *_: pytest.fail("No provider was configured"))
    _mock_dbt_build(monkeypatch, model_result={"status": "error", "message": 'column "bad_col" does not exist'}, exit_code=1)
    app = DataPugApp(Session(data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(148, 44)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
        await app.workers.wait_for_complete()
        await _start_build(app, root)
        await pilot.pause()

        assert await pilot.click(app.runs_panel.query_one("#runs-fix-all", Button))
        await pilot.pause()
        assert isinstance(app.screen, AIProviderScreen)
        assert not any(chat.turns for chat in app.ai_chats.chats.values())


@async_test
async def test_dbt_run_screen_failure_supports_fix_all_failures(tmp_path, monkeypatch):
    root = _setup_project(tmp_path, {"models/report.sql": "select bad_col from raw\n"})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))

    async def execute(plan, args, events):
        _event(events, "MainReportVersion", "A001")
        _event(events, "MainEncounteredError", "Z002", exc="Compilation Error in models/report.sql: jinja error")
        return 2

    monkeypatch.setattr(dbt_run, "_execute", execute)
    app = project_app(tmp_path, root)
    app.session.update_settings(ai_auto_accept=True)

    async def respond(body):
        messages = body["messages"]
        if messages[-1]["role"] == "user":
            return calls(("read_dbt_file", {"path": "models/report.sql"}))
        tool_result = json.loads(messages[-1]["content"])
        if "text" in tool_result:
            return calls(("edit_dbt_file", {
                "path": "models/report.sql",
                "old_text": "bad_col",
                "new_text": "good_col",
            }))
        return stream_response(completed("Fixed models/report.sql."))

    transport(monkeypatch, respond)
    async with app.run_test(size=(148, 44)) as pilot:
        await settle_catalog(app, pilot)
        app.action_dbt_compile_project()
        await pilot.pause()
        assert isinstance(app.screen, DbtRunScreen)
        approve = app.screen.query_one("#dbt-approve-compile", Button)
        for _ in range(40):
            if approve.display:
                break
            await pilot.pause(0.05)
        assert approve.display
        assert await pilot.click(approve)
        fix_all = app.screen.query_one("#dbt-run-fix-all", Button)
        for _ in range(40):
            if fix_all.display:
                break
            await pilot.pause(0.05)
        assert fix_all.display and str(fix_all.label) == "FIX ALL FAILURES"
        assert await pilot.click(fix_all)
        await finish(app, pilot)
        assert (root / "models/report.sql").read_text() == "select good_col from raw\n"
