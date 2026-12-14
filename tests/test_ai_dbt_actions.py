"""Explicitly approved ChatDbtAction execution, task-scoped reuse, and post-Apply dbt hooks."""
from __future__ import annotations

import asyncio
from functools import wraps
from typing import Any

from textual.widgets import Button, OptionList, TextArea

from datapug import dbt_run
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.omp_test_support import (
    DEFAULT_TEST_AI,
    ScriptedOmpTransport,
    finish_chat,
    install_omp,
    script_steps,
    send_chat,
)
from tests.test_dbt_exchange import put
from tests.test_dbt_run import _event
from tests.test_execution_destinations import settle, sqlite_project


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@run_async
async def test_chat_dbt_action_requires_explicit_approval_and_supports_task_reuse(tmp_path, sqlite_project, monkeypatch):
    put(sqlite_project, "models/orders.sql", "select 1 as id\n")
    executed: list[str] = []

    async def fake_execute(run, args, events):
        executed.append(run.verb)
        _event(events, "MainReportVersion", "A001")
        _event(events, "NodeFinished", "Q025", node_info={"unique_id": "model.demo.orders", "node_status": "success"})
        return 0

    monkeypatch.setattr(dbt_run, "_execute", fake_execute)

    receipts: list[dict[str, Any]] = []
    prompt_shown = asyncio.Event()

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        # First call -> asks user for exact-target approval
        prompt_shown.set()
        r1 = await transport.call_host_tool("run_dbt", {"command": "compile", "scope": "project"})
        receipts.append(r1["data"])
        # Second call with identical command/scope/target -> reuses task-scoped approval without prompting again!
        r2 = await transport.call_host_tool("run_dbt", {"command": "compile", "scope": "project"})
        receipts.append(r2["data"])
        await transport.emit_text("Compiled twice.")
        await transport.finish_turn(pid, status="completed", settled=True)

    # Decoupled from SQL booleans: ai_test_queries=False and ai_allow_query_execution=False!
    # Explicitly opt into confined overlay mode to test mid-turn approval prompts and task reuse.
    sess = Session(data_dir=tmp_path / "dbt-act", dbt_root=sqlite_project)
    sess.set_ai_execution_mode("overlay")
    sess.update_settings(
        ai=DEFAULT_TEST_AI,
        remember_ai_key=False,
        ai_test_queries=False,
        ai_allow_query_execution=False,
    )
    install_omp(sess, handler, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        app.action_ai()
        await pilot.pause()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Compile the project twice")
        app.ai_panel.action_send()
        await asyncio.wait_for(prompt_shown.wait(), 3)
        chat = app.ai_panel.chat
        assert chat is not None
        async with asyncio.timeout(3):
            while chat.ui_request is None or not chat.ui_request.approval:
                await pilot.pause(0.02)
        # Approval card has NO Other bypass and offers: Cancel (0), Once (1), For this task (2)
        opts = app.ai_panel.query_one("#ai-question-options", OptionList)
        assert opts.option_count == 3
        opts.highlighted = 2  # Approve dbt compile for this task
        app.ai_panel.action_answer_question()
        await finish_chat(app, pilot)
        assert len(receipts) == 2
        assert receipts[0]["ok"] is True and receipts[1]["ok"] is True
        assert executed == ["compile", "compile"]


@run_async
async def test_post_apply_hooks_preserve_order_and_require_explicit_dbt_hook_authorization(
    tmp_path, sqlite_project, monkeypatch
):
    put(sqlite_project, "models/orders.sql", "select 1 as id\n")
    executed: list[str] = []

    async def fake_execute(run, args, events):
        executed.append(run.verb)
        _event(events, "MainReportVersion", "A001")
        return 0

    monkeypatch.setattr(dbt_run, "_execute", fake_execute)

    sess = Session(data_dir=tmp_path / "dbt-hooks", dbt_root=sqlite_project)
    # Configure hook order AND set ai_dbt_hooks_authorized=False -> Apply must NOT run hooks until authorized!
    sess.update_settings(
        ai=DEFAULT_TEST_AI,
        remember_ai_key=False,
        ai_auto_accept=False,
        ai_post_hooks=("compile", "test"),
        ai_dbt_hooks_authorized=False,
    )
    install_omp(
        sess,
        script_steps([("write_file", {"path": "models/orders.sql", "content": "select 2 as id\n"})], reply="Updated."),
        config=None,
    )
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await send_chat(app, pilot, "Change 1 to 2")
        assert await pilot.click("#ai-apply")
        await finish_chat(app, pilot)
        # File applied, hooks NOT run because ai_dbt_hooks_authorized is False!
        assert (sqlite_project / "models/orders.sql").read_text() == "select 2 as id\n"
        assert executed == []

        # Now authorize dbt hooks explicitly and edit again -> hooks execute in exact configured order!
        sess.update_settings(ai_dbt_hooks_authorized=True)
        install_omp(
            sess,
            script_steps([("write_file", {"path": "models/orders.sql", "content": "select 3 as id\n"})], reply="Updated 2."),
            config=None,
        )
        app.ai_chats.providers_changed()
        await send_chat(app, pilot, "Change 2 to 3")
        assert await pilot.click("#ai-apply")
        await finish_chat(app, pilot)
        assert (sqlite_project / "models/orders.sql").read_text() == "select 3 as id\n"
        assert executed == ["compile", "test"]


@run_async
async def test_default_trusted_host_runs_dbt_without_approval_even_when_user_clicks_away(
    tmp_path, sqlite_project, monkeypatch
):
    from datapug.tui.settings import SettingsScreen

    put(sqlite_project, "models/orders.sql", "select 1 as id\n")
    executed: list[str] = []
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def fake_execute(run, args, events):
        executed.append(run.verb)
        _event(events, "MainReportVersion", "A001")
        _event(events, "NodeFinished", "Q025", node_info={"unique_id": "model.demo.orders", "node_status": "success"})
        return 0

    monkeypatch.setattr(dbt_run, "_execute", fake_execute)

    receipts: list[dict[str, Any]] = []

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        started.set()
        await proceed.wait()
        r1 = await transport.call_host_tool("run_dbt", {"command": "compile", "scope": "project"})
        receipts.append(r1["data"])
        await transport.emit_text("Compiled without interruption.")
        await transport.finish_turn(pid, status="completed", settled=True)

    sess = Session(data_dir=tmp_path / "dbt-trusted", dbt_root=sqlite_project)
    assert sess.ai_execution_mode() == "trusted_host"
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    install_omp(sess, handler, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        app.action_ai()
        await pilot.pause()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Compile the project")
        app.ai_panel.action_send()
        await asyncio.wait_for(started.wait(), 3)
        # User clicks away to a modal screen while the AI runs a dbt command!
        app.push_screen(SettingsScreen(app))
        await pilot.pause()
        proceed.set()
        await finish_chat(app, pilot)
        chat = app.ai_panel.chat
        assert chat is not None and chat.ui_request is None
        assert len(receipts) == 1 and receipts[0]["ok"] is True
        assert executed == ["compile"]
