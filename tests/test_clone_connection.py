"""A copy can share the physical target, but never its credentials, drafts or live handle."""
from __future__ import annotations

import json

import pytest
from textual.widgets import Checkbox, Input, Select

from datapug.engine import close_source
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug.tui.connection import build_saved_source
from datapug.tui.session import Session
from tests.d1_support import API_TOKEN, DATABASE_ID
from tests.test_d1_session import postgres_profile, profile
from tests.test_native_tui import async_test


@pytest.mark.parametrize("remember", [False, True])
@async_test
async def test_copy_same_d1_target_has_independent_credentials_and_draft(d1_source, d1_harness, credential_backend, remember):
    session = Session({d1_source.id: d1_source})
    session.remember_d1(profile())
    session.remember_postgres(postgres_profile(), persist=False)
    original_key = session.source_key()
    saved = json.loads(session.storage_path.read_text())["d1_profiles"]
    app = DataPugApp(session)
    async with app.run_test(size=(110, 40)) as pilot:
        original_sql = "DELETE FROM records"
        app.editor.load_text(original_sql)
        requests = len(d1_harness.requests)
        app.action_add_source(clone=True)
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, AddSourceModal)
        picker = modal.query_one("#source-template", Select)
        assert picker.value == original_key and modal.query_one("#d1-database", Input).value == DATABASE_ID
        token = modal.query_one("#d1-token", Input)
        assert token.value == "" and token.password
        token.value = "discard this draft token"
        picker.value = next(key for key, draft in session.connection_templates().items() if draft["kind"] == "postgres-live")
        await pilot.pause()
        assert not token.value and not modal.query_one("#postgres-password", Input).value
        assert modal.query_one("#postgres-user", Input).value == postgres_profile()["user"]
        assert session.source is d1_source and len(d1_harness.requests) == requests
        picker.value = original_key
        await pilot.pause()
        assert not token.value
        token.value = API_TOKEN
        modal.query_one("#remember-credentials", Checkbox).value = remember
        await pilot.pause()
        modal.action_test()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert session.source is d1_source and session.d1_profiles == [profile()]
        assert len(credential_backend.values) == 1
        after_test = len(d1_harness.requests)
        modal.action_add()
        await app.workers.wait_for_complete()
        await pilot.pause()
        copy = session.source
        copy_key = session.source_key()
        assert copy_key != original_key and copy.d1 == d1_source.d1
        assert copy.con is not d1_source.con and session.source_connected(d1_source.id)
        assert copy.display != d1_source.display and app.editor.text == "" and not session.history
        assert len(d1_harness.requests) == after_test  # Add transferred the tested connection.
        app.editor.load_text("SELECT 'copy'")
        assert app.select_source(d1_source.id) and app.editor.text == original_sql
        assert app.select_source(copy.id) and app.editor.text == "SELECT 'copy'"

    close_source(copy)
    restarted = Session()
    assert restarted.source_key() == copy_key and restarted.workspace["document"] == "SELECT 'copy'"
    copy_profile = restarted.saved_source_profile(copy_key)
    assert restarted.saved_source_profile(original_key)["api_token"] == API_TOKEN
    raw = restarted.storage_path.read_text()
    assert API_TOKEN not in raw
    disk = json.loads(raw)["d1_profiles"]
    if remember:
        assert disk[0] == saved[0] and disk[1]["credential_ref"] != saved[0]["credential_ref"]
        reconnected = build_saved_source(restarted, profile=copy_profile)
        try:
            restarted.register(reconnected)
            assert restarted.source_key() == copy_key and restarted.run("SELECT count(*) FROM records").rows == [[3]]
        finally:
            close_source(reconnected)
    else:
        assert disk == saved and copy_profile["credentials_missing"] and not copy_profile["api_token"]
        assert len(d1_harness.requests) == after_test


@async_test
async def test_copy_same_parquet_file_preserves_original_handle_and_reopens_copy(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    original_key = session.source_key()
    app = DataPugApp(session)
    async with app.run_test(size=(100, 35)) as pilot:
        app.action_add_source(clone=True)
        await pilot.pause()
        modal = app.screen
        assert modal.query_one("#parquet-path", Input).value == original_key
        modal.action_add()
        await app.workers.wait_for_complete()
        await pilot.pause()
        copy = session.source
        copy_key = session.source_key()
        assert copy_key != original_key and session.source_connected(parquet_source.id)
        copy.con.execute("CREATE TEMP TABLE copy_only AS SELECT 42 AS answer")
        assert parquet_source.con.execute("SELECT * FROM duckdb_tables() WHERE table_name = 'copy_only'").fetchall() == []
    close_source(copy)
    restarted = Session()
    assert restarted.source_key() == copy_key
    built = build_saved_source(restarted, profile=restarted.saved_source_profile(copy_key))
    try:
        restarted.register(built)
        assert restarted.source_key() == copy_key and built.connection_key == original_key
        assert restarted.run("SELECT count(*) FROM data").rows == [[3]]
    finally:
        close_source(built)
