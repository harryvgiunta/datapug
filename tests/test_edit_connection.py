"""Connection edits replace one login or file without changing workspace ownership."""
from __future__ import annotations

import os
from unittest.mock import Mock

import duckdb
import pytest
from textual.widgets import Checkbox, Input, OptionList, Select, Static

from datapug.engine import DataSource, close_source
from datapug.source_keys import POSTGRES_FIELDS, profile_key
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug.tui.connection import build_saved_source
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.d1_support import API_TOKEN, DATABASE_ID, DATABASE_NAME
from tests.test_d1_session import OTHER_DATABASE, postgres_profile, profile
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test


async def choose_connection(app, pilot, label):
    picker = app.query_one("#source-select", Select)
    picker.focus()
    await pilot.press("enter")
    menu = picker.query_one(OptionList)
    menu.highlighted = next(i for i in range(menu.option_count) if menu.get_option_at_index(i).prompt.plain == label)
    await pilot.press("enter")


async def open_editor(app, pilot, *, settings=False):
    if settings:
        await pilot.press("ctrl+comma")
        sidebar = app.screen.query_one("#settings-sidebar", OptionList)
        sidebar.highlighted = sidebar.get_option_index("sources")
        await pilot.press("right")
        menu = app.screen.query_one("#settings-menu", OptionList)
        menu.highlighted = next(i for i, row in enumerate(app.screen.rows) if row.label == "Edit connection…")
        await pilot.press("enter")
    else:
        await choose_connection(app, pilot, "Edit connection…")
    assert isinstance(app.screen, AddSourceModal)
    return app.screen


async def submit(app, pilot, button):
    assert await pilot.click(button)
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("backend", ["postgres", "d1"])
@async_test
async def test_add_reselect_rename_never_promotes_session_only_credentials(backend, d1_harness, credential_backend,
                                                                          monkeypatch):
    from psycopg.pq import TransactionStatus

    session = Session()
    if backend == "postgres":
        saved = postgres_profile()
        session.remember_postgres(saved, persist=False)

        def connected(**fields):
            con = Mock(closed=False)
            con.info.transaction_status = TransactionStatus.IDLE
            return DataSource("test-postgres", fields["display"], "", "postgres-live", "postgres", con=con,
                              postgres={key: fields[key] for key in POSTGRES_FIELDS})

        monkeypatch.setattr(session, "build_postgres_source", connected)
    else:
        saved = profile()
        session.remember_d1(saved, persist=False)
    app = DataPugApp(session)
    async with app.run_test(size=(130, 44)) as pilot:
        app.action_add_source()
        await pilot.pause()
        modal = app.screen
        backend_picker = modal.query_one("#source-backend", Select)
        backend_picker.value = backend
        await pilot.pause()
        modal.query_one(f"#{backend}-profile", Select).value = 0
        await pilot.pause()
        remember = modal.query_one("#remember-credentials", Checkbox)
        assert not remember.value
        backend_picker.value = "d1" if backend == "postgres" else "postgres"
        await pilot.pause()
        remember.value = True
        backend_picker.value = backend
        await pilot.pause()
        assert not remember.value
        modal.query_one("#display-name", Input).value = "Renamed"
        await submit(app, pilot, "#add")
        assert app.screen is not modal and session.source.display == "Renamed"
    close_source(session.source)
    session.save_fn("unrelated", "", "SELECT 1", "")
    assert not credential_backend.values
    restarted = Session()
    assert not restarted.postgres_profiles and not restarted.d1_profiles


@async_test
async def test_edit_retargets_parquet_and_keeps_drafts_history_and_functions(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source})
    key = session.source_key()
    session.save_fn("read_data", "", "SELECT * FROM data", "")
    path = tmp_path / "next.parquet"
    with duckdb.connect() as writer:
        writer.execute("COPY (SELECT 73 AS answer) TO ? (FORMAT PARQUET)", [str(path)])
    app = DataPugApp(session)
    async with app.run_test(size=(105, 38)) as pilot:
        app.editor.load_text("SELECT count(*) FROM data")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.raw_rows == ((3,),)
        draft = "DROP VIEW data"
        app.editor.load_text(draft)
        page = app._document_identity
        modal = await open_editor(app, pilot)
        assert modal.query_one("#source-template", Select).value == key
        assert modal.query_one("#source-backend", Select).disabled
        assert modal.query_one("#parquet-path", Input).value == parquet_source.connection_key
        modal.query_one("#parquet-path", Input).value = str(path)
        modal.query_one("#display-name", Input).value = "Next file"
        await submit(app, pilot, "#test")
        assert session.source is parquet_source and grid.raw_rows == ((3,),)
        await submit(app, pilot, "#add")
        assert app.screen is not modal and session.source_key() == key
        assert session.source.display == "Next file" and parquet_source.con is None
        assert app.editor.text == draft and app._document_identity == page and not grid.raw_rows
        assert [entry.doc for entry in session.history] == ["SELECT count(*) FROM data"]
        assert session.run("SELECT * FROM read_data()", record=False).rows == [[73]]
        assert session.source_options() == [("Next file", session.active_id)]
    close_source(session.source)

    restored = Session()
    assert restored.source_key() == key and restored.workspace["document"] == draft
    assert set(restored.connection_templates()) == {key}
    saved = restored.saved_source_profile(key)
    assert saved is not None
    built = build_saved_source(restored, profile=saved)
    try:
        restored.register(built)
        assert restored.source_key() == key and restored.run("SELECT * FROM read_data()", record=False).rows == [[73]]
        for template in ({"kind": "parquet"}, saved):
            original = build_saved_source(restored, profile={**template, "path": parquet_source.connection_key})
            try:
                restored.register(original)
                assert restored.source_key() != key and not restored.fns and not restored.history
                assert restored.run("SELECT count(*) FROM data", record=False).rows == [[3]]
                assert restored.source_connected(built.id)
            finally:
                close_source(original)
    finally:
        close_source(built)


@pytest.mark.parametrize("remember", [True, False])
@async_test
async def test_edit_inactive_login_from_settings(parquet_source, d1_harness, credential_backend, remember):
    session = Session({parquet_source.id: parquet_source})
    old = profile(database=OTHER_DATABASE, api_token="old-saved-token")
    key = profile_key(old)
    session.remember_d1(old)
    pg = postgres_profile()
    session.remember_postgres(pg, persist=False)
    app = DataPugApp(session)
    async with app.run_test(size=(110, 40)) as pilot:
        app.editor.load_text("SELECT label FROM data")
        modal = await open_editor(app, pilot, settings=True)
        picker = modal.query_one("#source-template", Select)
        picker.value = profile_key(pg)
        await pilot.pause()
        password = modal.query_one("#postgres-password", Input)
        checkbox = modal.query_one("#remember-credentials", Checkbox)
        assert password.password and password.value == pg["password"] and not checkbox.value
        picker.value = key
        await pilot.pause()
        token = modal.query_one("#d1-token", Input)
        assert token.password and token.value == old["api_token"] and checkbox.value
        assert not password.value and not d1_harness.requests
        database = modal.query_one("#d1-database", Input)
        assert database.value == OTHER_DATABASE
        database.value = DATABASE_NAME
        modal.query_one("#display-name", Input).value = "Cloud reports"
        await submit(app, pilot, "#add")  # The harness rejects the obsolete token.
        before = session.saved_source_profile(key)
        assert app.screen is modal and before is not None and before["display"] == old["display"]
        assert old["api_token"] not in str(modal.query_one("#add-source-message", Static).content)
        token.value = API_TOKEN
        checkbox.value = remember
        await submit(app, pilot, "#test")
        requests = len(d1_harness.requests)
        assert session.saved_source_profile(key) == before
        await submit(app, pilot, "#add")
        assert app.screen is not modal and len(d1_harness.requests) == requests
        assert session.source is parquet_source and app.editor.text == "SELECT label FROM data"
        edited = next(source for source in session.sources.values() if source.kind == "d1-live")
        assert edited.display == "Cloud reports" and session.source_key(edited.id) == key
        current, checked = session.connection_edit_profile(key)
        assert checked == remember and current["api_token"] == API_TOKEN and current["database"] == DATABASE_ID
    close_source(edited)

    # An unrelated save must not promote a session-only token or resurrect the old one.
    session.save_fn("local_one", "", "SELECT 1", "")
    restored = Session()
    saved, checked = restored.connection_edit_profile(key)
    assert checked == remember and saved["display"] == "Cloud reports"
    assert saved["api_token"] == (API_TOKEN if remember else "")
    assert bool(saved.get("credentials_missing")) != remember
    assert old["api_token"] not in credential_backend.values.values()
    for document in session.storage_path.parent.glob("*.json"):
        text = document.read_text(encoding="utf-8")
        assert API_TOKEN not in text and old["api_token"] not in text and pg["password"] not in text

    if not remember:
        requests = len(d1_harness.requests)
        reopened = DataPugApp(restored)
        async with reopened.run_test(size=(110, 40)) as pilot:
            await reopened.workers.wait_for_complete()
            parquet = restored.source
            await choose_connection(reopened, pilot, "Cloud reports · disconnected")
            form = reopened.screen
            assert isinstance(form, AddSourceModal) and len(d1_harness.requests) == requests
            assert form.query_one("#d1-database", Input).value == DATABASE_ID
            assert not form.query_one("#d1-token", Input).value
            form.query_one("#d1-token", Input).value = API_TOKEN
            assert not form.query_one("#remember-credentials", Checkbox).value
            await submit(reopened, pilot, "#add")
            assert restored.source_key() == key and restored.source_connected()
        close_source(restored.source)
        close_source(parquet)


def test_stale_edit_keeps_original_handle_and_other_writers_login(d1_source, credential_backend):
    session = Session({d1_source.id: d1_source})
    key = session.source_key()
    session.remember_d1(profile())
    other = Session()
    other.remember_d1(profile(api_token="newer-login", display="Newer edit"))
    entered = {"kind": "d1-live", **profile(display="Stale edit")}
    candidate = build_saved_source(session, profile=entered)
    try:
        with pytest.raises(ValueError):
            session.apply_connection_edit(key, candidate, entered, remember=True)
        assert session.source is d1_source and session.run("SELECT count(*) FROM records", record=False).rows == [[3]]
        saved, _ = Session().connection_edit_profile(key)
        assert saved["api_token"] == "newer-login" and saved["display"] == "Newer edit"
        assert list(credential_backend.values.values()) == ["newer-login"]
    finally:
        close_source(candidate)


@async_test
async def test_failed_edit_and_cancel_preserve_open_transaction(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    assert session.run("BEGIN", record=False).ok
    assert session.run("CREATE TEMP TABLE pending AS SELECT 19 AS n", record=False).ok
    app = DataPugApp(session)
    async with app.run_test(size=(100, 36)) as pilot:
        modal = await open_editor(app, pilot)
        modal.query_one("#display-name", Input).value = "Discarded name"
        await submit(app, pilot, "#test")
        await submit(app, pilot, "#add")
        assert app.screen is modal and session.source is parquet_source
        assert session.tx_state().open and session.run("SELECT n FROM pending", record=False).rows == [[19]]
        await pilot.press("escape")
        assert app.screen is not modal and session.run("ROLLBACK", record=False).ok
        assert Session().connection_templates()[session.source_key()]["display"] == parquet_source.display


@async_test
async def test_edit_postgres_reconnects_with_same_workspace(postgres_source):
    from psycopg.conninfo import conninfo_to_dict

    source = postgres_source
    session = Session({source.id: source})
    key = session.source_key()
    params = conninfo_to_dict(os.environ["DATAPUG_TEST_POSTGRES_DSN"])
    password = params.get("password", os.environ.get("PGPASSWORD", ""))
    session.remember_postgres({**source.postgres, "password": password, "display": source.display}, persist=False)
    app = DataPugApp(session)
    async with app.run_test(size=(110, 40)) as pilot:
        modal = await open_editor(app, pilot)
        assert modal.query_one("#postgres-user", Input).value == source.postgres["user"]
        assert not modal.query_one("#remember-credentials", Checkbox).value
        modal.query_one("#display-name", Input).value = "Updated PostgreSQL"
        await submit(app, pilot, "#add")
        assert app.screen is not modal and source.con is None and session.source_key() == key
        assert session.run("SELECT current_user", record=False).rows == [[source.postgres["user"]]]
    close_source(session.source)
    profile_after, remember = Session().connection_edit_profile(key)
    assert profile_after["display"] == "Updated PostgreSQL" and not remember and not profile_after["password"]
