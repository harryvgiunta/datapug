"""OMP-native acceptance tests: live disk edits + ShadowGit multi-turn history/revert,
autosave of dirty dbt tabs, busy-decoupled inline completion, strict v4 storage & PGTUI import,
5-section AI Settings + Setup Guide routing, background page-doc Cancel, Dreams utility usage,
and dbt-disabled host-tool isolation.
"""
from __future__ import annotations

import asyncio
from functools import wraps
import json
from pathlib import Path
from typing import Any

import httpx
from textual.widgets import Button, Input, OptionList, Static

from datapug.ai import client
from datapug.diff_state import DiffMode
from datapug.migration import migrate_from_pgtui
from datapug.storage import SettingsStore
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen
from datapug.tui.setup_guide import SetupGuide
from tests.omp_test_support import (
    DEFAULT_TEST_AI,
    ScriptedOmpTransport,
    install_omp,
    script_steps,
    send_chat,
)
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_exchange import project, put
from tests.toolbar_support import choose_action


def run_async(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


@run_async
async def test_omp_native_live_edits_record_shadow_git_turn_history_and_revert(tmp_path):
    """Auto-apply ON writes directly to disk, records ShadowGit history, and supports clean one-click Revert."""
    home = project(tmp_path)
    orig_sql = "select 1 as id, 100 as amount\n"
    put(home, "models/orders.sql", orig_sql)
    writes = {
        f"tests/orders_check_{i:02d}.sql": f"select * from {{{{ ref('orders') }}}} where id = {i} and amount < 0\n"
        for i in range(5)
    }
    writes["models/orders.sql"] = "select 1 as id, 200 as amount\n"

    sess = Session(data_dir=tmp_path / "omp-live", dbt_root=home)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False, ai_auto_accept=True)
    install_omp(sess, script_steps(disk_writes=writes, reply="Updated model and created 5 tests."), config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(150, 56)) as pilot:
        app.open_dbt_file(str(home), "models/orders.sql")
        await send_chat(app, pilot, "Update orders and create 5 tests")
        chat = app.ai_panel.chat
        assert chat is not None and chat.last_turn_id
        assert len(chat.last_turn_paths) == 6
        assert (home / "models/orders.sql").read_text(encoding="utf-8") == "select 1 as id, 200 as amount\n"
        assert app.editor.text == "select 1 as id, 200 as amount\n"
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.GIT_DIFF
        history = mgr.turn_history()
        assert len(history) == 1 and history[0].status == "applied" and history[0].chat_id == chat.id

        # One-click Revert Turn restores pre-turn disk state & deletes AI-created tests!
        assert app.diff_controller.revert_omp_turn(str(home), chat.last_turn_id)
        await pilot.pause()
        assert (home / "models/orders.sql").read_text(encoding="utf-8") == orig_sql
        assert app.editor.text == orig_sql
        assert not list((home / "tests").glob("orders_check_*.sql"))
        assert mgr.turn_history()[0].status == "reverted"


@run_async
async def test_auto_apply_off_leaves_edits_unlocked_in_single_step_ai_review(tmp_path):
    """Auto-apply OFF flags written files pending in unlocked AI_REVIEW with single-step Keep/Revert."""
    home = project(tmp_path)
    put(home, "models/orders.sql", "select 1 as id\n")
    sess = Session(data_dir=tmp_path / "omp-review", dbt_root=home)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False, ai_auto_accept=False)
    install_omp(
        sess,
        script_steps(disk_writes={"models/orders.sql": "select 2 as id\n"}, reply="Updated orders."),
        config=None,
    )
    app = DataPugApp(sess)
    async with app.run_test(size=(150, 56)) as pilot:
        app.open_dbt_file(str(home), "models/orders.sql")
        await send_chat(app, pilot, "Change id to 2")
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW
        # Never locks editor during AI review!
        assert not mgr.is_locked("models/orders.sql")
        assert not app.editor.diff_lock_reason
        assert mgr.turn_history()[0].status == "pending"

        # Keeping all marks turn applied and drops cleanly to GIT_DIFF
        app.diff_controller.handle_bar_action("accept-all")
        await pilot.pause()
        assert mgr.mode == DiffMode.GIT_DIFF
        assert mgr.turn_history()[0].status == "applied"
        assert (home / "models/orders.sql").read_text(encoding="utf-8") == "select 2 as id\n"


@run_async
async def test_dirty_dbt_tab_autosaves_before_turn_and_blocks_on_external_conflict(tmp_path):
    """Clean-revision dirty dbt tabs auto-save right before OMP runs; genuine disk conflicts block safely."""
    home = project(tmp_path)
    target = put(home, "models/orders.sql", "select 1 as id\n")
    seen_disk: list[str] = []

    async def inspect_disk(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        seen_disk.append((Path(transport.cwd) / "models/orders.sql").read_text(encoding="utf-8"))
        await transport.emit_text("Saw latest draft.")
        await transport.finish_turn(str(frame.get("id") or ""), status="completed", settled=True)

    sess = Session(data_dir=tmp_path / "autosave-pre", dbt_root=home)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    install_omp(sess, inspect_disk, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 50)) as pilot:
        app.open_dbt_file(str(home), "models/orders.sql")
        await pilot.pause()
        app.editor.load_text("select 99 as id -- unsaved edit\n")
        await send_chat(app, pilot, "Inspect orders")
        assert seen_disk == ["select 99 as id -- unsaved edit\n"]

        # External disk edit while editor also has unsaved edits -> conflict blocks turn cleanly!
        app.editor.load_text("select 100 as id -- local edit\n")
        target.write_text("select 777 as id -- external edit\n", encoding="utf-8")
        await send_chat(app, pilot, "Inspect again")
        assert len(seen_disk) == 1
        assert app.ai_panel.chat is not None
        assert "changed externally" in app.ai_panel.chat.status_text.lower()


@run_async
async def test_inline_ai_completion_stays_unblocked_while_session_is_busy(parquet_source, tmp_path, monkeypatch):
    requests: list[dict[str, Any]] = []

    def respond(request):
        requests.append(json.loads(request.content))
        return stream_response(completed('{"suggestions":[{"insert":"label","detail":"column"}]}'))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "inline-busy")
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 48)) as pilot:
        app.editor.load_text("SELECT la FROM data")
        app.editor.move_cursor((0, 9))
        app.editor.focus()
        sess.busy = "Running SQL query"
        try:
            await pilot.press("f4")
            await app.workers.wait_for_complete()
            await pilot.pause()
        finally:
            sess.busy = ""
        assert len(requests) == 1
        assert "tools" not in requests[0]


def test_storage_v4_strict_schema_and_pgtui_import(tmp_path, credential_backend, monkeypatch):
    data_dir = tmp_path / "datapug-v3"
    data_dir.mkdir()
    v3 = {
        "version": 3,
        "ai_active_provider": "11111111-2222-3333-4444-555555555555",
        "ai_providers": [
            {
                "id": "11111111-2222-3333-4444-555555555555",
                "name": "Team",
                "remember": False,
                "config": {
                    "base_url": "https://provider.invalid/v1",
                    "model": "team-model",
                    "api_key_ref": None,
                    "headers_ref": None,
                    "max_tool_rounds": 40,
                    "max_tool_calls": 12,
                    "thinking_level": "high",
                    "reasoning_effort": "low",
                },
            }
        ],
        "ai_test_queries": True,
        "ai_post_hooks": ["compile", "test"],
    }
    raw = json.dumps(v3).encode()
    (data_dir / "settings.json").write_bytes(raw)

    rejected = SettingsStore(data_dir)
    assert rejected.error
    assert (data_dir / "settings.json").read_bytes() == raw

    v4_dir = tmp_path / "datapug-v4"
    store = SettingsStore(v4_dir)
    assert not store.error
    assert store.document["version"] == 4
    assert store.document["ai_auto_accept"] is True
    assert store.document["ai_auto_approve_tools"] is True
    assert store.document["ai_allow_query_execution"] is False

    legacy_pgtui = tmp_path / "pgtui-home"
    legacy_pgtui.mkdir()
    (legacy_pgtui / "settings.json").write_bytes(raw)
    target_home = tmp_path / "migrated-datapug"
    monkeypatch.setenv("DATAPUG_DATA_DIR", str(target_home))
    summary = migrate_from_pgtui(str(legacy_pgtui), apply=True)
    assert "AI provider" in summary or "Migrated" in summary or "settings" in summary.lower()
    migrated_store = SettingsStore(target_home)
    assert migrated_store.document["version"] == 4
    assert migrated_store.document["ai_providers"][0]["name"] == "Team"


@run_async
async def test_5_section_ai_settings_and_setup_guide_routing(tmp_path):
    sess = Session(data_dir=tmp_path / "settings-nav")
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    app = DataPugApp(sess)
    async with app.run_test(size=(130, 44)) as pilot:
        app.push_screen(SettingsScreen(app))
        await pilot.pause()
        sidebar = app.screen.query_one("#settings-sidebar", OptionList)
        ids = [sidebar.get_option_at_index(i).id for i in range(sidebar.option_count)]
        for expected in ("ai_providers", "ai_runtime", "ai_permissions", "ai_assistance", "ai_usage"):
            assert expected in ids
        app.pop_screen()

        app.push_screen(SetupGuide(app))
        await pilot.pause()
        guide = app.screen
        assert isinstance(guide, SetupGuide)
        state = guide._ai_state()
        assert "auto-approve" in state.lower()
        assert "auto-apply" in state.lower()
        guide.open_step_action("ai-permissions")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        assert app.screen.menu == "ai_permissions"


@run_async
async def test_background_page_details_cancel_button_cancels_inflight_worker(tmp_path, monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_complete(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(client, "complete_once", slow_complete)
    sess = Session(data_dir=tmp_path / "bg-page-doc")
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    app = DataPugApp(sess)
    async with app.run_test(size=(150, 48)) as pilot:
        app.editor.load_text("SELECT 1 AS a")
        await choose_action(app, pilot, "page-details-toggle")
        from datapug.tui.page_details import PageDetails
        app.query_one(PageDetails).generate_background(app._document_identity)
        await asyncio.wait_for(started.wait(), 3)
        await pilot.pause()
        cancel_btn = app.query_one("#page-details-cancel", Button)
        assert cancel_btn.display is True and not cancel_btn.disabled
        await pilot.click("#page-details-cancel")
        await asyncio.wait_for(cancelled.wait(), 3)
        await pilot.pause()
        assert app.query_one("#page-name", Input).value == ""


@run_async
async def test_dreams_ai_explanation_records_utility_usage_in_workspace(parquet_source, tmp_path, monkeypatch):
    def respond(_request):
        return stream_response(completed("These columns reflect the active schema."))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "dreams-usage")
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 48)) as pilot:
        scope = app.dreams.identity()
        app.dreams.store.enable(scope)
        for sql in ("SELECT 'a' AS marker", "SELECT 'b' AS marker"):
            app.editor.load_text(sql)
            app.editor.focus()
            await pilot.press("f5")
            await app.workers.wait_for_complete()
            await pilot.pause()
        app.dreams.open()
        await pilot.pause()
        screen = app.screen
        status = screen.query_one("#dream-status", Static)
        async with asyncio.timeout(5):
            while not status.content:
                await pilot.pause(0.02)
        await pilot.pause()
        assert await pilot.click("#dream-explain")
        await pilot.pause()
        assert await pilot.click("#dream-send")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert sess.ai_usage()["utility"]["requests"] >= 1


@run_async
async def test_dbt_disabled_workspace_exposes_only_sql_and_db_tools(tmp_path):
    home = project(tmp_path)
    put(home, "models/secret_model.sql", "select 'hidden'\n")
    sess = Session(data_dir=tmp_path / "dbt-off")
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    assert sess.dbt_enabled is False

    seen_tools: list[str] = []
    seen_cmds: list[list[str]] = []

    async def inspect_tools(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        seen_tools.extend(t.get("name", "") for t in transport.host_tools)
        seen_cmds.append(list(transport.cmd))
        await transport.emit_text("Native SQL only.")
        await transport.finish_turn(pid, status="completed", settled=True)

    install_omp(sess, inspect_tools, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 48)) as pilot:
        await send_chat(app, pilot, "What tools are available?")
        assert "edit_current_sql" in seen_tools
        assert "inspect_schema" in seen_tools
        assert "list_files" not in seen_tools
        assert "read_file" not in seen_tools
        assert "run_dbt" not in seen_tools
        # OMP command itself only allows ask and disables project context files
        assert seen_cmds[0][seen_cmds[0].index("--tools") + 1] == "ask"
        assert "--no-context-files" in seen_cmds[0]
