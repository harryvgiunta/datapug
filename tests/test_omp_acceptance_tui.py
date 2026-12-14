"""Section 14 OMP migration acceptance tests: Tier 1 20-test overlay, partial failure retention,
non-Git PublicationJournal rollback, busy-decoupled inline completion, strict v4 storage & PGTUI
import, 5-section AI Settings + Setup Guide routing, background page-doc Cancel, Dreams utility
usage accounting, and dbt-disabled isolation.
"""
from __future__ import annotations

import asyncio
from functools import wraps
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from textual.widgets import Button, Input, OptionList, Static, TextArea

from datapug.ai import client
from datapug.ai.client import AIConfig
from datapug.ai.overlay import OverlayError, PublicationJournal, WorkspaceOverlay
from datapug.migration import migrate_from_pgtui
from datapug.storage import SettingsStore
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen
from datapug.tui.setup_guide import SetupGuide
from tests.omp_test_support import (
    DEFAULT_TEST_AI,
    ScriptedOmpTransport,
    finish_chat,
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
async def test_tier1_zero_docker_authors_20_tests_incrementally_in_overlay(tmp_path):
    """Tier 1 (Confined overlay, zero Docker): create 20 tests incrementally, zero host writes before Apply."""
    home = project(tmp_path)
    put(home, "models/orders.sql", "select 1 as id, 100 as amount\n")
    steps = [("list_files", {"prefix": "models"})] + [
        (
            "write_file",
            {
                "path": f"tests/orders_check_{i:02d}.sql",
                "content": f"select * from {{{{ ref('orders') }}}} where id = {i} and amount < 0\n",
                "create_only": True,
            },
        )
        for i in range(20)
    ]

    sess = Session(data_dir=tmp_path / "tier1-20", dbt_root=home)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False, ai_auto_accept=False)
    assert sess.ai_execution_mode() == "trusted_host"
    sess.set_ai_execution_mode("overlay")
    assert sess.ai_execution_mode() == "overlay"
    install_omp(sess, script_steps(steps, reply="Created 20 singular tests in overlay."), config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(150, 56)) as pilot:
        await send_chat(app, pilot, "Create 20 data tests for orders")
        chat = app.ai_panel.chat
        assert chat is not None and chat.proposal is not None
        assert len(chat.proposal.dbt_drafts) == 20
        # Zero host files created prior to Apply!
        assert not list((home / "tests").glob("orders_check_*.sql"))
        assert await pilot.click("#ai-apply")
        await finish_chat(app, pilot)
        created = sorted(p.name for p in (home / "tests").glob("orders_check_*.sql"))
        assert len(created) == 20


@run_async
async def test_partial_error_retains_valid_staged_overlay_artifacts(tmp_path):
    """When a later step fails or hits a ceiling, earlier valid overlay files stay reviewable."""
    home = project(tmp_path)
    put(home, "models/orders.sql", "select 1 as id\n")

    async def failing_late_turn(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        await transport.call_host_tool(
            "write_file",
            {"path": "tests/good_1.sql", "content": "select * from {{ ref('orders') }} where id < 0\n", "create_only": True},
        )
        await transport.call_host_tool(
            "write_file",
            {"path": "tests/good_2.sql", "content": "select * from {{ ref('orders') }} where id is null\n", "create_only": True},
        )
        await transport.finish_turn(pid, status="error", settled=True, error="Simulated transient provider error")

    sess = Session(data_dir=tmp_path / "partial-retain", dbt_root=home)
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False, ai_auto_accept=False)
    install_omp(sess, failing_late_turn, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(145, 54)) as pilot:
        await send_chat(app, pilot, "Create tests")
        chat = app.ai_panel.chat
        assert chat is not None
        assert chat.status == "error"
        # Both valid staged files are preserved for inspection/Apply!
        assert chat.proposal is not None
        assert sorted(d.path for d in chat.proposal.dbt_drafts) == ["tests/good_1.sql", "tests/good_2.sql"]


def test_non_git_publication_journal_rolls_back_ai_changes_preserving_later_user_edits_and_refuses_on_failure(tmp_path):
    """When Git is absent, PublicationJournal guarantees atomic rollback and refuses publish if capture fails."""
    root = tmp_path / "nogit-project"
    root.mkdir()
    (root / "models").mkdir()
    orig = root / "models" / "orders.sql"
    orig.write_text("select 1 as id\n", encoding="utf-8")
    edited_later = root / "models" / "keep_user_edit.sql"
    edited_later.write_text("select 'v1'\n", encoding="utf-8")

    journal_dir = tmp_path / "journals"
    journal = PublicationJournal.capture(
        root,
        ["models/orders.sql", "models/keep_user_edit.sql", "models/new_ai_model.sql"],
        journal_dir=journal_dir,
    )
    # Simulate AI Apply writing all 3 files
    orig.write_text("select 2 as id\n", encoding="utf-8")
    edited_later.write_text("select 'ai_v2'\n", encoding="utf-8")
    new_file = root / "models" / "new_ai_model.sql"
    new_file.write_text("select 99\n", encoding="utf-8")
    journal.record_post_write(["models/orders.sql", "models/keep_user_edit.sql", "models/new_ai_model.sql"])

    # User manually edits keep_user_edit.sql AFTER Apply!
    edited_later.write_text("select 'user_v3'\n", encoding="utf-8")

    report = journal.rollback()
    assert orig.read_text(encoding="utf-8") == "select 1 as id\n"
    assert not new_file.exists()
    # User's later manual edit was NOT clobbered!
    assert edited_later.read_text(encoding="utf-8") == "select 'user_v3'\n"
    assert "models/keep_user_edit.sql" in report.skipped_modified

    # If journal directory cannot be written (e.g. points to a file), capture MUST raise OverlayError (never swallow!)
    bad_dir = tmp_path / "not_a_dir"
    bad_dir.write_text("blocker", encoding="utf-8")
    with pytest.raises(OverlayError):
        PublicationJournal.capture(root, ["models/orders.sql"], journal_dir=bad_dir)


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
        # Simulate an active long-running SQL query making session.busy truthy!
        sess.busy = "Running SQL query"
        try:
            await pilot.press("f4")
            await app.workers.wait_for_complete()
            await pilot.pause()
        finally:
            sess.busy = ""
        assert len(requests) == 1
        assert "tools" not in requests[0]


def test_storage_v4_strict_schema_and_pgtui_import_never_auto_authorizes_dbt_hooks(
    tmp_path, credential_backend, monkeypatch
):
    # 1) Older v3 settings.json is strictly rejected by v4 DataPug storage without rewriting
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

    # Fresh v4 store defaults safely: dbt hooks unauthorized, query execution off
    v4_dir = tmp_path / "datapug-v4"
    store = SettingsStore(v4_dir)
    assert not store.error
    assert store.document["version"] == 4
    assert store.document["ai_dbt_hooks_authorized"] is False
    assert store.document["ai_allow_query_execution"] is False

    # 2) --migrate-from-pgtui cleanly imports a PGTUI v3 settings.json into v4 DataPug storage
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
    assert migrated_store.document["ai_dbt_hooks_authorized"] is False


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

        # Setup Guide "Review AI permissions" routes straight to ai_permissions!
        app.push_screen(SetupGuide(app))
        await pilot.pause()
        guide = app.screen
        assert isinstance(guide, SetupGuide)
        state = guide._ai_state()
        assert "trusted host" in state.lower()
        sess.set_ai_execution_mode("overlay")
        assert "confined" in guide._ai_state().lower() or "overlay" in guide._ai_state().lower()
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
        # Launch via the background helper path (e.g. from toolbar/background trigger)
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
async def test_dbt_disabled_workspace_exposes_no_project_file_tools(tmp_path):
    home = project(tmp_path)
    put(home, "models/secret_model.sql", "select 'hidden'\n")
    sess = Session(data_dir=tmp_path / "dbt-off")
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False)
    assert sess.dbt_enabled is False

    seen_tools: list[str] = []

    async def inspect_tools(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        seen_tools.extend(t.get("name", "") for t in transport.host_tools)
        await transport.emit_text("Native SQL only.")
        await transport.finish_turn(pid, status="completed", settled=True)

    install_omp(sess, inspect_tools, config=None)
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 48)) as pilot:
        await send_chat(app, pilot, "What tools are available?")
        assert "stage_sql_page" in seen_tools
        assert "list_files" not in seen_tools
        assert "read_file" not in seen_tools
        assert "run_dbt" not in seen_tools
