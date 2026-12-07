"""Query progress and runner confirmation exercise the actual modal keyboard boundary."""
from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import closing

import pytest
from textual.widgets import Button, Static

from datapug.dbt_files import DbtFiles
from datapug.dbt_run import prepare_dbt_query_preview, prepare_dbt_run
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtRunScreen, SqlQueryScreen
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.test_execution_destinations import settle, sqlite_project
from tests.test_native_tui import async_test


async def until(pilot, predicate, seconds=5):
    async with asyncio.timeout(seconds):
        while not predicate():
            await pilot.pause(.05)


def message(screen):
    return str(screen.query_one("#dbt-message", Static).content)


@async_test
async def test_query_preparation_error_keeps_sql_surface_and_consumes_repeat_keys(tmp_path):
    session = Session(data_dir=tmp_path / "state")
    home = str(tmp_path / "missing-project")
    app = DataPugApp(session)
    screen = SqlQueryScreen(
        lambda overrides: prepare_dbt_query_preview(home, "", "select 1", session.dbt_target_settings(home),
                                                    vars_override=overrides),
        sql_source=session.native_destination())
    async with app.run_test(size=(130, 44)) as pilot:
        await settle(app, pilot)
        app.push_screen(screen)
        await until(pilot, lambda: screen._selection is not None)
        assert "SQL query could not run" in message(screen)
        assert screen._selection.result is None
        failure = message(screen)
        assert not screen.query("#dbt-run-start, #dbt-approve-compile, #dbt-run-rerun, #dbt-run-vars")
        screen.query_one("#dbt-run-dismiss", Button).focus()
        await pilot.press("ctrl+enter", "ctrl+enter", "ctrl+shift+enter")
        assert app.screen is screen and message(screen) == failure
        assert not app.runs.records and not session.history
        await pilot.press("escape")
        assert app.screen is app.screen_stack[0]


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
        await until(pilot, lambda: isinstance(app.screen, SqlQueryScreen) and app.screen.is_mounted)
        screen = app.screen
        await until(pilot, lambda: screen._prepared is not None)
        assert "SQL query" in message(screen)
        assert "SQL query target:" in str(screen.query_one("#dbt-run-target", Static).content)
        assert "Transport: dbt show" in str(screen.query_one("#dbt-run-target", Static).content)
        assert "saved project files" not in " ".join(str(widget.content) for widget in screen.query(Static))
        assert not screen.query("#dbt-run-start, #dbt-approve-compile, #dbt-run-rerun")
        await pilot.press("ctrl+enter", "ctrl+enter", "ctrl+shift+enter")
        await until(pilot, lambda: screen._selection is not None, seconds=30)
        assert screen._selection.run.verb == "show"
        assert screen._selection.result.exit_code != 0
        assert "SQL query failed" in message(screen) and "Column not found" in message(screen)
        failure = message(screen)
        await pilot.press("ctrl+enter", "ctrl+enter", "ctrl+shift+enter")
        assert app.screen is screen and message(screen) == failure
        await pilot.press("escape")
        app.editor.load_text("select answer from source_rows")
        app.editor.focus()
        await pilot.press("ctrl+enter")
        grid = app.query_one("#results-table", ResultsTable)
        try:
            async with asyncio.timeout(30):
                while app.screen is not app.screen_stack[0] or grid.raw_rows != ((42,),):
                    if isinstance(app.screen, SqlQueryScreen) and app.screen._selection is not None:
                        pytest.fail(message(app.screen))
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
        await until(pilot, lambda: isinstance(app.screen, SqlQueryScreen) and app.screen._prepared is not None)
        query = app.screen
        await pilot.press("f8")
        await until(pilot, lambda: query._selection is not None)
        assert "SQL query cancelled" in message(query)
        assert query._selection.result is None
        await pilot.press("ctrl+enter", "ctrl+shift+enter")
        assert app.screen is query and query._execution is None
        assert not app.runs.records
