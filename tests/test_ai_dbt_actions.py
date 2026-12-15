"""OMP-native approval modes, Auto-Apply ShadowGit turn history, and autonomous background execution."""
from __future__ import annotations

import asyncio
from functools import wraps
from typing import Any

from textual.widgets import OptionList, TextArea

from datapug.diff_state import DiffMode
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen
from tests.omp_test_support import (
    DEFAULT_TEST_AI,
    ScriptedOmpTransport,
    finish_chat,
    install_omp,
    script_steps,
    send_chat,
)
from tests.test_dbt_exchange import put
from tests.test_execution_destinations import settle, sqlite_project


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@run_async
async def test_auto_approve_off_uses_write_mode_and_inline_approval_card(tmp_path, sqlite_project):
    put(sqlite_project, "models/orders.sql", "select 1 as id\n")
    prompt_shown = asyncio.Event()
    received: list[dict[str, Any]] = []

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        prompt_shown.set()
        reply = await transport.ask_ui(
            "select",
            title="Approve bash command",
            message="Run dbt compile?",
            approval=True,
            options=[
                {"value": "deny", "label": "Cancel"},
                {"value": "once", "label": "Allow once"},
                {"value": "task", "label": "Allow for task"},
            ],
        )
        received.append(reply)
        await transport.emit_native_tool("bash", {"command": "dbt compile"})
        await transport.emit_text("Compiled after explicit approval.")
        await transport.finish_turn(pid, status="completed", settled=True)

    sess = Session(data_dir=tmp_path / "dbt-act", dbt_root=sqlite_project)
    sess.update_settings(
        ai=DEFAULT_TEST_AI,
        remember_ai_key=False,
        ai_auto_approve_tools=False,
        ai_test_queries=False,
        ai_allow_query_execution=False,
    )
    transports = install_omp(sess, handler, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        app.action_ai()
        await pilot.pause()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Compile the project")
        app.ai_panel.action_send()
        await asyncio.wait_for(prompt_shown.wait(), 3)
        chat = app.ai_panel.chat
        assert chat is not None
        async with asyncio.timeout(3):
            while chat.ui_request is None or not chat.ui_request.approval:
                await pilot.pause(0.02)
        # Approval card has NO Other bypass and offers the 3 approval options
        opts = app.ai_panel.query_one("#ai-question-options", OptionList)
        assert opts.option_count == 3
        opts.highlighted = 2
        app.ai_panel.action_answer_question()
        await finish_chat(app, pilot)
        assert len(received) == 1 and received[0].get("value") == "task"
        cmd = transports[0].cmd
        idx = cmd.index("--approval-mode")
        assert cmd[idx + 1] == "write"


@run_async
async def test_auto_apply_separates_applied_turn_history_from_pending_review(tmp_path, sqlite_project):
    put(sqlite_project, "models/orders.sql", "select 1 as id\n")
    sess = Session(data_dir=tmp_path / "dbt-auto-apply", dbt_root=sqlite_project)
    sess.update_settings(
        ai=DEFAULT_TEST_AI,
        remember_ai_key=False,
        ai_auto_accept=False,
    )
    install_omp(
        sess,
        script_steps(disk_writes={"models/orders.sql": "select 2 as id\n"}, reply="Pending update."),
        config=None,
    )
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await send_chat(app, pilot, "Change 1 to 2")
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW
        assert mgr.shadow.list_turn_history()[0].status == "pending"
        assert (sqlite_project / "models/orders.sql").read_text() == "select 2 as id\n"
        assert await pilot.click("#ai-keep-turn")
        await pilot.pause(0.2)
        assert mgr.mode == DiffMode.GIT_DIFF

        # Enable Auto-Apply -> OMP edits land directly as applied in turn history with Revert available!
        sess.update_settings(ai_auto_accept=True)
        install_omp(
            sess,
            script_steps(disk_writes={"models/orders.sql": "select 3 as id\n"}, reply="Applied update."),
            config=None,
        )
        app.ai_chats.providers_changed()
        await send_chat(app, pilot, "Change 2 to 3")
        assert mgr.mode == DiffMode.GIT_DIFF
        latest = mgr.shadow.list_turn_history()[0]
        assert latest.status == "applied"
        assert (sqlite_project / "models/orders.sql").read_text() == "select 3 as id\n"
        # Reverting the applied turn restores pre-turn contents!
        assert app.diff_controller.revert_omp_turn(str(sqlite_project), latest.turn_id)
        await pilot.pause(0.2)
        assert (sqlite_project / "models/orders.sql").read_text() == "select 2 as id\n"


@run_async
async def test_default_yolo_mode_runs_autonomously_even_when_user_clicks_away(tmp_path, sqlite_project):
    put(sqlite_project, "models/orders.sql", "select 1 as id\n")
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        started.set()
        await proceed.wait()
        await transport.emit_native_tool("bash", {"command": "dbt compile"})
        (sqlite_project / "models/orders.sql").write_text("select 99 as id\n", encoding="utf-8")
        await transport.emit_native_tool("edit", {"path": "models/orders.sql"})
        await transport.emit_text("Compiled and edited without interruption.")
        await transport.finish_turn(pid, status="completed", settled=True)

    sess = Session(data_dir=tmp_path / "dbt-yolo", dbt_root=sqlite_project)
    assert sess.ai_auto_approve_tools is True and sess.ai_auto_accept is True
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    transports = install_omp(sess, handler, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 55)) as pilot:
        await settle(app, pilot)
        app.action_ai()
        await pilot.pause()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Compile and update orders")
        app.ai_panel.action_send()
        await asyncio.wait_for(started.wait(), 3)
        # User clicks away to a modal screen while OMP executes autonomously!
        app.push_screen(SettingsScreen(app))
        await pilot.pause()
        proceed.set()
        await finish_chat(app, pilot)
        chat = app.ai_panel.chat
        assert chat is not None and chat.ui_request is None
        assert (sqlite_project / "models/orders.sql").read_text() == "select 99 as id\n"
        cmd = transports[0].cmd
        idx = cmd.index("--approval-mode")
        assert cmd[idx + 1] == "yolo"
