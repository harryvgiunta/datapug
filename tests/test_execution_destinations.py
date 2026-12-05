"""Project links are navigation, not execution; native and dbt guards follow different identities."""
from __future__ import annotations

from unittest.mock import Mock

from psycopg.pq import TransactionStatus
from textual.widgets import Button, Checkbox, Input, Select, Static

from datapug.dbt_run import DbtRun
from datapug.engine import DataSource
from datapug.source_keys import POSTGRES_FIELDS, profile_key
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_chat_and_model_run import choose_run
from tests.test_dbt_exchange import project, put
from tests.test_edit_connection import choose_connection
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test


PROFILE = {"host": "internal.example.test", "port": "5432", "database": "native_dev", "user": "analyst",
           "schema": "workspace", "sslmode": "require", "display": "Development", "password": "not-in-labels"}


def home_with_targets(tmp_path):
    home = project(tmp_path, extra={"profile": "analytics"})
    put(home, "profiles.yml", """analytics:
  target: prod
  outputs:
    prod: {type: postgres, host: private.prod, dbname: warehouse, schema: reports}
    dev: {type: postgres, host: private.dev, dbname: scratch, schema: "{{ env_var('PRIVATE_SCHEMA') }}"}
""")
    put(home, "models/orders.sql", "select 2 as orders\n")
    return home


async def settle(app, pilot):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


async def choose_project_database(app, pilot):
    assert app.query_one("#run-mode", Select).value == "sql"
    native = app.query_one("#native-destination", Static)
    assert native.display and "project-only workspace" in str(native.content)
    assert await pilot.click("#run-query")
    picker = app.screen.query_one("#project-postgres", Select)
    picker.focus()
    await pilot.press("enter", "end", "enter")
    assert picker.value == profile_key(PROFILE)


@async_test
async def test_project_links_only_after_choice_and_restores_independent_drafts(tmp_path, monkeypatch):
    home = home_with_targets(tmp_path)
    setup = Session()
    setup.remember_postgres(PROFILE)
    key = profile_key(PROFILE)
    setup.restore_source(key)
    setup.save_workspace(document="select 'native draft'", source=key, dialect="postgres")
    session = Session(dbt_root=home)
    project_key = session.source_key()
    connects = []

    def connect(**fields):
        connects.append(fields["database"])
        con = Mock(closed=False)
        con.info.transaction_status = TransactionStatus.IDLE
        return DataSource("connected-dev", fields["display"], "", "postgres-live", "postgres", con=con,
                          postgres={k: str(fields[k]) for k in POSTGRES_FIELDS})

    monkeypatch.setattr(session, "build_postgres_source", connect)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 52)) as pilot:
        await settle(app, pilot)
        assert session.source_key() == project_key and not connects
        assert "analytics / prod · database warehouse · schema reports" in str(app.query_one("#dbt-destination").content)
        app.editor.load_text("select 'project draft'")
        await choose_project_database(app, pilot)
        await pilot.press("escape")
        assert session.source_key() == project_key and not connects
        assert not session.workspace["source_workspaces"][project_key].get("linked_postgres")
        await choose_project_database(app, pilot)
        assert await pilot.click("#dest-open")
        await settle(app, pilot)
        assert connects == ["native_dev"] and session.source_key() == key
        assert session.dbt_project_dir == str(home) and app.editor.text == "select 'native draft'"
        assert not session.history and app._main_outcome is None
        assert session.workspace["source_workspaces"][project_key]["linked_postgres"] == key
        native = str(app.query_one("#native-destination").content)
        assert "database native_dev · schema workspace · login role analyst" in native
        assert PROFILE["host"] not in native and PROFILE["password"] not in native
        assert app.select_source(project_key)
        await settle(app, pilot)
        assert app.editor.text == "select 'project draft'" and session.source_key() == project_key

    reopened = Session(dbt_root=home)
    monkeypatch.setattr(reopened, "build_postgres_source", connect)
    again = DataPugApp(reopened)
    async with again.run_test(size=(145, 52)) as pilot:
        await settle(again, pilot)
        assert reopened.source_key() == project_key and again.editor.text == "select 'project draft'"
        assert connects == ["native_dev"] and not reopened.history
        assert await pilot.click("#run-query")
        assert again.screen.query_one("#project-postgres", Select).value == key
        await pilot.press("escape")


@async_test
async def test_missing_credential_cancel_keeps_project_and_link_unchanged(tmp_path, credential_backend):
    home = home_with_targets(tmp_path)
    Session().remember_postgres(PROFILE)
    credential_backend.values.clear()
    session = Session(dbt_root=home)
    origin = session.source_key()
    app = DataPugApp(session)
    async with app.run_test(size=(135, 48)) as pilot:
        await settle(app, pilot)
        await choose_project_database(app, pilot)
        assert await pilot.click("#dest-open")
        await pilot.pause()
        assert isinstance(app.screen, AddSourceModal)
        await pilot.press("escape")
        assert session.source_key() == origin and not session.source_connected()
        assert not session.workspace["source_workspaces"][origin].get("linked_postgres") and not session.history


@async_test
async def test_independent_protections_block_dispatch_and_follow_target_override(tmp_path, monkeypatch):
    home = home_with_targets(tmp_path)
    con = Mock(closed=False)
    con.info.transaction_status = TransactionStatus.IDLE
    source = DataSource("dev", "Development", "", "postgres-live", "postgres", con=con,
                        postgres={k: PROFILE[k] for k in POSTGRES_FIELDS})
    session = Session({source.id: source})
    monkeypatch.setattr(session, "preflight_run", lambda captured: captured is source)
    exec_dbt = Mock(side_effect=AssertionError("protected dbt output ran"))
    monkeypatch.setattr(DbtRun, "execute", exec_dbt)
    con.wait_expired = False
    app = DataPugApp(session)
    async with app.run_test(size=(154, 54)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
        await settle(app, pilot)
        await choose_connection(app, pilot, "Execution protection…")
        assert await pilot.click("#protect-native")
        assert not app.screen.query_one("#protect-dbt", Checkbox).value
        assert await pilot.click("#dest-save")
        await pilot.pause()
        native = app.query_one("#native-destination", Static)
        assert native.display and "PROTECTED" in str(native.content) and "READ ONLY" in str(native.content)
        assert app.query_one("#run-mode", Select).value == "sql"
        assert "PROTECTED" not in str(app.query_one("#dbt-destination").content)
        app.editor.load_text("delete from orders")
        assert await pilot.click("#run-query")
        await settle(app, pilot)
        assert app._main_outcome and "read-only" in app._main_outcome.error.lower()
        con.cursor.assert_not_called()
        assert not session.run_all("create table x(n int)", paged_read=False)[0].ok
        con.cursor.assert_not_called()
        await choose_connection(app, pilot, "Execution protection…")
        assert await pilot.click("#protect-native")
        assert await pilot.click("#protect-dbt")
        assert await pilot.click("#dest-save")
        await pilot.pause()
        assert not session.native_protected() and "PROTECTED" in str(app.query_one("#dbt-destination").content)
        app.open_dbt_file(str(home), "models/orders.sql")
        await settle(app, pilot)
        screen = await choose_run(app, pilot, "run-with-descendants")
        assert "PROTECTED" in str(screen.query_one("#dbt-message", Static).content)
        assert screen.query_one("#dbt-run-start", Button).disabled
        await pilot.press("escape")
        app.show_dbt_explorer()
        await pilot.pause()
        assert await pilot.click("#dbt-home")
        app.screen.query_one("#dbt-target-override", Input).value = "dev"
        assert await pilot.click("#dbt-open")
        await settle(app, pilot)
        desc = str(app.query_one("#dbt-destination").content)
        assert "analytics / dev · database scratch · schema unknown" in desc
        assert "PROTECTED" not in desc and "PRIVATE_SCHEMA" not in desc and "private.dev" not in desc
        assert "native_dev" in str(app.query_one("#native-destination").content)
        screen = await choose_run(app, pilot, "run")
        assert not screen.query_one("#dbt-run-start", Button).disabled
        await pilot.press("escape")
        exec_dbt.assert_not_called()


def test_protected_run_is_read_only_on_the_server_even_in_native_mode(postgres_source):
    session = Session({postgres_source.id: postgres_source})
    key = session.source_key()
    states = {k: dict(v) for k, v in session.workspace["source_workspaces"].items()}
    states[key]["native_protected"] = True
    session.save_workspace(source_workspaces=states)
    result, = session.run_all("select current_setting('transaction_read_only')", paged_read=False)
    assert result.ok and result.rows == [["on"]]
    assert not session.run_all("select 1; create table no_write(n int)", paged_read=False)[0].ok
    assert not session.run_all("create temp table no_write(n int)", paged_read=False)[0].ok
