"""Editor queries stay nonmodal; saved-model runners require explicit confirmation."""
from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from threading import Event

import pytest
from textual.widgets import Button, Static

from datapug_dbt import dbt_run
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_run import prepare_dbt_query_preview, prepare_dbt_run
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtRunScreen
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.test_execution_destinations import settle, sqlite_project
from tests.test_keyboard_execution import sqlite_dispatch
from tests.test_native_tui import async_test


async def until(pilot, predicate, seconds=5):
    async with asyncio.timeout(seconds):
        while not predicate():
            await pilot.pause(.05)


def message(screen):
    return str(screen.query_one("#dbt-message", Static).content)


@async_test
async def test_query_preparation_error_keeps_editor_and_results_available(sqlite_project):
    session = Session(dbt_root=sqlite_project)
    home = str(sqlite_project / "missing-project")
    app = DataPugApp(session)
    async with app.run_test(size=(130, 44)) as pilot:
        await settle(app, pilot)
        app.editor.focus()
        app._show_dbt_preview("SQL", lambda overrides: prepare_dbt_query_preview(
            home, "", "select 1", session.dbt_target_settings(home), vars_override=overrides))
        await until(pilot, lambda: app._dbt_query_task is None)
        assert app.screen is app.screen_stack[0] and app.editor.has_focus
        assert "SQL query could not run" in app._main_outcome.error
        assert app.pane_visible("results") and not app.session.busy
        assert not app.runs.records and not session.history


@pytest.mark.parametrize("change", ["document", "target"])
@async_test
async def test_query_changed_during_preparation_never_dispatches(sqlite_project, sqlite_dispatch, monkeypatch, change):
    from datapug.tui import app as app_module

    captured, release = Event(), Event()
    prepare = app_module.prepare_dbt_query_preview

    def paused_prepare(*args, **kwargs):
        run = prepare(*args, **kwargs)
        captured.set()
        release.wait(5)
        return run

    monkeypatch.setattr(app_module, "prepare_dbt_query_preview", paused_prepare)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(130, 44)) as pilot:
        await settle(app, pilot)
        app.editor.load_text("select 42 as answer")
        app.editor.focus()
        try:
            await pilot.press("ctrl+enter")
            assert await asyncio.to_thread(captured.wait, 5)
            assert app.screen is app.screen_stack[0] and app.editor.has_focus
            if change == "document":
                await pilot.press("end", "space")
            else:
                app._destination_target = replace(app._destination_target, name="different-target")
        finally:
            release.set()
        await until(pilot, lambda: app._dbt_query_task is None)
        assert not sqlite_dispatch and not app.runs.records and not app.session.busy
        assert not app.query_one("#results-table", ResultsTable).raw_rows


@async_test
async def test_query_cancel_waits_for_runtime_cleanup_without_modal(sqlite_project, sqlite_dispatch, monkeypatch):
    started, cancelled, reaped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    execute = dbt_run._execute

    async def paused_execute(run, args, events):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await reaped.wait()
            raise

    monkeypatch.setattr(dbt_run, "_execute", paused_execute)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(130, 44)) as pilot:
        await settle(app, pilot)
        app.editor.load_text("select 42 as answer")
        app.editor.focus()
        try:
            await pilot.press("ctrl+enter")
            await until(pilot, started.is_set)
            status = app.query_one("#status", Static)
            output = app.query_one("#output-controls .pane-title", Static)
            assert "Running query" in status.render_line(0).text
            assert output.render_line(0).text.strip() != "Output"
            page = app._document_identity
            await pilot.press("ctrl+enter", "ctrl+shift+enter")
            app.action_new_query()
            assert app._document_identity == page and not app.runs.records
            await pilot.press("f8")
            await until(pilot, cancelled.is_set)
            assert app._dbt_query_task is not None and app.session.busy
            assert "Cancelling" in status.render_line(0).text
            assert output.render_line(0).text.strip() != "Output"
            assert app.query_one("#run-query", Button).disabled
            assert app.query_one("#run-arrow", Button).disabled
            await pilot.press("alt+r")
            assert app.screen is app.screen_stack[0] and app.editor.has_focus
            await pilot.press("f8", "ctrl+enter")
            assert app._dbt_query_task is not None
        finally:
            reaped.set()
        await until(pilot, lambda: app._dbt_query_task is None)
        assert not app.session.busy and not app.query_one("#run-query", Button).disabled
        assert not app.query_one("#run-arrow", Button).disabled
        assert "SQL query cancelled" in str(app.query_one("#status", Static).content)
        assert output.render_line(0).text.strip() == "Output" and "Cancelling" not in status.render_line(0).text
        monkeypatch.setattr(dbt_run, "_execute", execute)
        await pilot.press("ctrl+enter")
        await until(pilot, lambda: app.query_one("#results-table", ResultsTable).raw_rows == ((42,),))
        assert [run.verb for run in sqlite_dispatch] == ["show"]


@async_test
async def test_query_result_does_not_replace_edited_document_results(sqlite_project, sqlite_dispatch, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    execute = dbt_run._execute

    async def paused_execute(run, args, events):
        started.set()
        await release.wait()
        return await execute(run, args, events)

    monkeypatch.setattr(dbt_run, "_execute", paused_execute)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(130, 44)) as pilot:
        await settle(app, pilot)
        app.editor.load_text("select 42 as answer")
        app.editor.focus()
        try:
            await pilot.press("ctrl+enter")
            await until(pilot, started.is_set)
            await pilot.press("end", "space")
        finally:
            release.set()
        await until(pilot, lambda: app._dbt_query_task is None)
        assert app.screen is app.screen_stack[0] and app.editor.has_focus
        assert not app.query_one("#results-table", ResultsTable).raw_rows
        assert "document changed" in str(app.query_one("#status", Static).content)
        assert [run.verb for run in sqlite_dispatch] == ["show"]


@pytest.mark.parametrize("focus", ["#dbt-run-start", "#dbt-run-vars"])
@async_test
async def test_runner_requires_explicit_shift_shortcut_even_on_focused_confirmation(tmp_path, focus):
    session = Session(data_dir=tmp_path / "state")
    home = str(tmp_path / "missing-project")
    app = DataPugApp(session)
    # A real preparation failure is reached only by explicit runner confirmation.
    screen = DbtRunScreen(
        lambda overrides: prepare_dbt_run(home, "", "", session.dbt_target_settings(home), "compile-project",
                                          vars_override=overrides),
        sql_source=session.native_destination(), run_label="Compile Project")
    async with app.run_test(size=(130, 44)) as pilot:
        await settle(app, pilot)
        app.push_screen(screen)
        await pilot.pause()
        screen.query_one(focus).focus()
        await pilot.press("ctrl+enter", "ctrl+enter")
        assert screen._execution is None and screen._selection is None
        await pilot.press("ctrl+shift+enter")
        await until(pilot, lambda: screen._selection is not None)
        assert "dbt could not run" in message(screen)
        failure = message(screen)
        await pilot.press("ctrl+enter", "ctrl+shift+enter")
        assert app.screen is screen and message(screen) == failure
        assert not app.runs.records


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
@async_test
async def test_real_sqlite_query_progress_error_retry_and_results(sqlite_project, monkeypatch):
    monkeypatch.setenv("UV_OFFLINE", "1")
    database = sqlite_project / "reports.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("create table source_rows(answer int)")
        connection.execute("insert into source_rows values (42)")
        connection.commit()
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 50)) as pilot:
        await settle(app, pilot)
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await settle(app, pilot)
        app.editor.load_text("select missing_column from source_rows")
        app.editor.focus()
        await pilot.press("ctrl+enter")
        assert app.screen is app.screen_stack[0] and app.editor.has_focus
        assert app._dbt_query_task is not None and app.session.busy
        assert app.query_one("#run-query", Button).disabled
        await pilot.press("ctrl+enter", "ctrl+enter", "ctrl+shift+enter")
        await until(pilot, lambda: app._dbt_query_task is None, seconds=30)
        assert app.screen is app.screen_stack[0] and app.editor.has_focus
        assert "SQL query failed" in app._main_outcome.error
        assert "Column not found" in app._main_outcome.error
        assert not app.session.busy and not app.query_one("#run-query", Button).disabled
        app.editor.load_text("select answer from source_rows")
        app.editor.focus()
        await pilot.press("ctrl+enter")
        grid = app.query_one("#results-table", ResultsTable)
        try:
            async with asyncio.timeout(30):
                while app.screen is not app.screen_stack[0] or grid.raw_rows != ((42,),):
                    if app._dbt_query_task is None and app._main_outcome.error:
                        pytest.fail(app._main_outcome.error)
                    await pilot.pause(.05)
        except TimeoutError:
            pytest.fail(f"Query retry stalled: screen={type(app.screen).__name__}; "
                        f"status={app.screen_stack[0].query_one('#status', Static).content}; "
                        f"rows={grid.raw_rows}")
        assert grid.is_on_screen and grid.raw_columns == ("answer",)
        assert not app.runs.records and not app.session.history and not app.session.source_connected()
        assert not (sqlite_project / "target").exists()
        with closing(sqlite3.connect(database)) as connection:
            assert connection.execute("select name from sqlite_schema where name='orders'").fetchall() == []


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
@pytest.mark.parametrize("command", ["run", "compile-project"])
@async_test
async def test_real_sqlite_runner_shift_confirmation_and_query_cancellation(sqlite_project, monkeypatch, command):
    monkeypatch.setenv("UV_OFFLINE", "1")
    session = Session(dbt_root=sqlite_project)
    home = str(sqlite_project)
    path = "models/orders.sql"
    revision = DbtFiles(home).read(path).revision
    app = DataPugApp(session)
    screen = DbtRunScreen(
        lambda overrides: prepare_dbt_run(home, path if command == "run" else "",
                                          revision if command == "run" else "", session.dbt_target_settings(home),
                                          command, vars_override=overrides),
        sql_source=session.native_destination(), run_label="Run model" if command == "run" else "",
        model_guard=(lambda: True) if command == "run" else None,
        compile_reason="Review the project before compilation." if command == "compile-project" else "")
    async with app.run_test(size=(140, 50)) as pilot:
        await settle(app, pilot)
        app.push_screen(screen)
        if command == "run":
            await until(pilot, lambda: screen._reviewed is not None)
            screen.query_one("#dbt-run-start", Button).focus()
        else:
            await until(pilot, lambda: screen._prepared is not None
                        and screen.query_one("#dbt-approve-compile", Button).display)
            screen.query_one("#dbt-approve-compile", Button).focus()
        pending = screen._execution
        await pilot.press("ctrl+enter", "ctrl+enter")
        assert screen._execution is pending and screen._selection is None
        assert not (sqlite_project / "target").exists()
        await pilot.press("ctrl+shift+enter")
        await until(pilot, lambda: screen._selection is not None, seconds=30)
        assert screen._selection.result.exit_code == 0, message(screen)
        if command == "run":
            with closing(sqlite3.connect(sqlite_project / "reports.db")) as connection:
                assert connection.execute("select orders from orders").fetchall() == [(12,)]
        await pilot.press("escape")
        app.editor.load_text("select 1 as answer")
        app.editor.focus()
        await pilot.press("ctrl+enter")
        assert app.screen is app.screen_stack[0] and app._dbt_query_task is not None
        await pilot.press("f8")
        await until(pilot, lambda: app._dbt_query_task is None)
        assert "SQL query cancelled" in str(app.query_one("#status", Static).content)
        assert not app.session.busy and app.editor.has_focus
        assert not app.query_one("#run-query", Button).disabled
        assert not app.runs.records


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
@pytest.mark.parametrize("entry", ["button", "ctrl+enter"])
@async_test
async def test_real_sqlite_source_join_with_authored_limit_runs_without_modal(sqlite_project, monkeypatch, entry):
    monkeypatch.setenv("UV_OFFLINE", "1")
    (sqlite_project / "models" / "sources.yml").write_text(
        "version: 2\nsources:\n  - name: raw_input\n    schema: main\n    tables:\n"
        "      - name: customer\n      - name: payment\n", encoding="utf-8")
    with closing(sqlite3.connect(sqlite_project / "reports.db")) as connection:
        connection.execute("create table customer(customer_id int)")
        connection.execute("create table payment(customer_id int, amount int)")
        connection.executemany("insert into customer values (?)", [(i,) for i in range(1, 13)])
        connection.executemany("insert into payment values (?, ?)", [(i, i) for i in range(1, 13)])
        connection.commit()
    sql = ("select c.customer_id, sum(p.amount) as total\n"
           "from {{ source('raw_input', 'customer') }} c\n"
           "join {{ source('raw_input', 'payment') }} p on p.customer_id = c.customer_id\n"
           "group by c.customer_id order by total desc limit 10")
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 50)) as pilot:
        await settle(app, pilot)
        app.editor.load_text(sql)
        app.editor.focus()
        await pilot.pause()
        if entry == "button":
            assert await pilot.click("#run-query")
        else:
            await pilot.press(entry)
        assert app.screen is app.screen_stack[0] and app.editor.has_focus
        await until(pilot, lambda: app._dbt_query_task is None, seconds=30)
        assert app._main_outcome.ok, app._main_outcome.error
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.is_on_screen and grid.raw_rows == tuple((i, i) for i in range(12, 2, -1))
        assert app.editor.text == sql and not app.runs.records and not app.session.history
        assert not (sqlite_project / "target").exists()
        with closing(sqlite3.connect(sqlite_project / "reports.db")) as connection:
            assert connection.execute("select name from sqlite_schema where name='orders'").fetchall() == []
