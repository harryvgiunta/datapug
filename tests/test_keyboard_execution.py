"""Ctrl+Enter executes the editor, while Run keeps its explicitly selected command."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from contextlib import closing
from threading import Event

import pytest
from jinja2 import Environment
from textual.widgets import Button, Static, TextArea
from textual.widgets.text_area import Selection

from datapug import dbt_run
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtRunScreen
from datapug.tui.query_toolbar import RunSplitButton
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.omp_test_support import finish_chat, project_app, script_steps
from tests.test_dbt_exchange import project, put
from tests.test_dbt_run import _event
from tests.test_execution_destinations import settle, sqlite_project
from tests.test_integration_command_effects import command
from tests.test_native_engine import postgres_source
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action, choose_run_mode


@pytest.fixture
def sqlite_dispatch(sqlite_project, monkeypatch):
    dispatched = []
    with closing(sqlite3.connect(sqlite_project / "reports.db")) as con:
        con.execute("create table orders(orders int)")
        con.execute("insert into orders values (12)")
        con.commit()

    async def execute(run, args, events):
        dispatched.append(run)
        _event(events, "MainReportVersion", "A001")
        if events.verb == "show":
            sql = Environment().from_string(args[args.index("--inline") + 1]).render(
                execute=True, modules={"re": re}, builtins={"ref": lambda name: f'main."{name}"'})
            try:
                with closing(sqlite3.connect(sqlite_project / "reports.db")) as con:
                    con.row_factory = sqlite3.Row
                    rows = [dict(row) for row in con.execute(sql)]
            except sqlite3.Error:
                return 1
            _event(events, "ShowNode", "Q041", is_inline=True, node_name="inline_query", output_format="json",
                   preview=json.dumps(rows))
        return 0

    monkeypatch.setattr(dbt_run, "_execute", execute)
    return dispatched


async def rows_shown(app, pilot, rows):
    grid = app.query_one("#results-table", ResultsTable)
    async with asyncio.timeout(5):
        while isinstance(app.screen, DbtRunScreen) or grid.raw_rows != rows:
            await pilot.pause()
    assert grid.is_on_screen
    return grid


async def select_before_shortcut(app, pilot, mode):
    """Finish the intentional menu invocation before measuring the independent shortcut."""
    await choose_run_mode(app, pilot, mode)
    if isinstance(app.screen, DbtRunScreen):
        await pilot.press("escape")
    await settle(app, pilot)
    if app.runs_panel.is_on_screen:
        await pilot.press("escape")
        if app.runs_panel.is_on_screen:
            await pilot.press("escape")
    assert app.query_one(RunSplitButton).selection == mode
    return tuple(run.id for run in app.runs.records)


@pytest.mark.parametrize("entry", ["editor", "toolbar", "palette", "sql-button"])
@pytest.mark.parametrize("kind,mode", [
    ("raw", "dbt-build"),
    ("query", "dbt-test"),
    ("model", "dbt-build"),
    ("edited-model", "dbt-compile"),
    ("test", "dbt-build-test"),
    ("test", "dbt-test-file"),
])
@async_test
async def test_sqlite_keyboard_ignores_toolbar_and_returns_rows(sqlite_project, sqlite_dispatch, kind, mode, entry):
    raw = "select orders + 1 as answer from orders"
    templated = "select orders + {{ 1 }} as answer from {{ ref('orders') }}"
    text = raw if kind == "raw" else templated
    path = "tests/keyboard_rows.sql" if kind == "test" else "models/keyboard_rows.sql"
    if kind in {"model", "edited-model"}:
        text = "{{ config(materialized='table') }}\n" + text
    if kind not in {"raw", "query"}:
        put(sqlite_project, path, "select 999 as answer" if kind == "edited-model" else text)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 50)) as pilot:
        await settle(app, pilot)
        assert not sqlite_dispatch and not app.session.history
        if kind not in {"raw", "query"}:
            app.open_dbt_file(str(sqlite_project), path)
            await settle(app, pilot)
        if kind in {"raw", "query", "edited-model"}:
            app.editor.load_text(text)
        prior = await select_before_shortcut(app, pilot, mode)
        start = len(sqlite_dispatch)
        if entry == "palette":
            await command(app, pilot, "run")
        elif entry == "sql-button":
            assert await pilot.click("#run-sql")
        else:
            # A toolbar focus must not turn Ctrl+Enter into a click on its selected command.
            (app.query_one("#run-query", Button) if entry == "toolbar" else app.editor).focus()
            await pilot.press("ctrl+enter")
        await rows_shown(app, pilot, ((13,),))
        assert [run.verb for run in sqlite_dispatch[start:]] == ["show"]
        assert app.query_one(RunSplitButton).selection == mode
        assert app.editor.text == text and tuple(run.id for run in app.runs.records) == prior
        assert not app.session.source_connected() and not app.session.history
        with closing(sqlite3.connect(sqlite_project / "reports.db")) as con:
            assert con.execute("select name from sqlite_schema where name='keyboard_rows'").fetchall() == []


@pytest.mark.parametrize("mode", ["dbt-build", "dbt-test", "dbt-compile"])
@async_test
async def test_repeated_query_shortcut_after_error_never_materializes(sqlite_project, sqlite_dispatch, mode):
    path = "models/failed_query.sql"
    text = "{{ config(materialized='table') }}\nselect * from missing_relation"
    put(sqlite_project, path, text)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 50)) as pilot:
        app.open_dbt_file(str(sqlite_project), path)
        await settle(app, pilot)
        prior = await select_before_shortcut(app, pilot, mode)
        start = len(sqlite_dispatch)
        app.query_one("#run-query", Button).focus()
        await pilot.press("ctrl+enter")
        async with asyncio.timeout(5):
            while app._dbt_query_task is not None:
                await pilot.pause()
        assert app.screen is app.screen_stack[0] and app._main_outcome.error
        assert app.editor.has_focus
        await pilot.press("ctrl+enter")
        async with asyncio.timeout(5):
            while app._dbt_query_task is not None:
                await pilot.pause()
        assert app.screen is app.screen_stack[0] and [run.verb for run in sqlite_dispatch[start:]] == ["show", "show"]
        assert tuple(run.id for run in app.runs.records) == prior and not app.session.history
        app.editor.load_text("select 42 as answer")
        app.editor.focus()
        await pilot.press("ctrl+enter")
        await rows_shown(app, pilot, ((42,),))
        assert [run.verb for run in sqlite_dispatch[start:]] == ["show", "show", "show"]
        assert tuple(run.id for run in app.runs.records) == prior and not app.session.source_connected()
        with closing(sqlite3.connect(sqlite_project / "reports.db")) as con:
            assert con.execute("select name from sqlite_schema where name='failed_query'").fetchall() == []


@async_test
async def test_sqlite_keyboard_selection_never_runs_rest_of_model(sqlite_project, sqlite_dispatch):
    selected = "select {{ 40 + 2 }} as answer, '{{ untouched }}' as literal"
    text = "{{ config(materialized='table') }}\nselect * from nonexistent;\n" + selected
    put(sqlite_project, "models/selected.sql", text)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 50)) as pilot:
        app.open_dbt_file(str(sqlite_project), "models/selected.sql")
        await settle(app, pilot)
        app.editor.selection = Selection((2, len(selected)), (2, 0))
        prior = await select_before_shortcut(app, pilot, "dbt-test")
        start = len(sqlite_dispatch)
        app.editor.focus()
        await pilot.press("ctrl+enter")
        await rows_shown(app, pilot, ((42, "{{ untouched }}"),))
        assert [run.verb for run in sqlite_dispatch[start:]] == ["show"]
        assert app.editor.selected_text == selected and app.editor.text == text
        assert tuple(run.id for run in app.runs.records) == prior


@pytest.mark.parametrize("destination", ["native", "dbt-target"])
@async_test
async def test_run_highlighted_jinja_cte_in_unfinished_model(tmp_path, request, destination):
    if destination == "native":
        source = request.getfixturevalue("parquet_source")
        home = project(tmp_path)
        app = DataPugApp(Session({source.id: source}))
    else:
        home = request.getfixturevalue("sqlite_project")
        request.getfixturevalue("sqlite_dispatch")
        app = DataPugApp(Session(dbt_root=home))
    put(home, "vars.yml", "vars: {input: data, answer: 41}\n")
    line = " y as (select n+1 as answer from {{ input }}), "
    text = ("{% set input = var('input') %}\nwith data as (select {{ var('answer') }} as n),\n"
            "unused as (select * from missing_relation),\n" + line)
    path = "models/in_progress.sql"
    put(home, path, text)
    async with app.run_test(size=(130, 45)) as pilot:
        if destination == "native":
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
        app.open_dbt_file(str(home), path)
        await settle(app, pilot)
        selection = Selection((3, 0), (3, len(line)))
        app.editor.selection = selection
        app.editor.focus()
        await pilot.press("ctrl+enter")
        await rows_shown(app, pilot, ((42,),))
        assert app.editor.text == text and app.editor.selection == selection
        assert not app.runs.records


@pytest.mark.parametrize("trigger", ["button", "ctrl+shift+enter", "f5"])
@pytest.mark.parametrize("mode,verb", [("dbt-build", "build"), ("dbt-test", "test"), ("dbt-compile", "compile")])
@async_test
async def test_run_button_honors_selected_model_mode(sqlite_project, sqlite_dispatch, mode, verb, trigger):
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 50)) as pilot:
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await settle(app, pilot)
        await choose_run_mode(app, pilot, mode)
        if verb == "compile":
            assert isinstance(app.screen, DbtRunScreen)
            await pilot.press("escape")
        await settle(app, pilot)
        assert [run.verb for run in sqlite_dispatch] == ([] if verb == "compile" else [verb])
        grid = app.query_one("#results-table", ResultsTable)
        if trigger != "button":
            app.editor.focus()
            await pilot.press(trigger)
        else:
            assert await pilot.click("#run-query")
        if verb == "compile":
            async with asyncio.timeout(5):
                while not isinstance(app.screen, DbtRunScreen) or app.screen.query_one("#dbt-run-start", Button).disabled:
                    await pilot.pause()
            await pilot.pause()  # Mounting the modal precedes its first layout.
            assert not sqlite_dispatch
            assert await pilot.click("#dbt-run-start")
        await settle(app, pilot)
        assert [run.verb for run in sqlite_dispatch] == ([verb] if verb == "compile" else [verb, verb])
        assert not grid.raw_rows


@pytest.mark.parametrize("source_fixture", ["parquet_source", pytest.param("postgres_source", marks=pytest.mark.postgres)])
@async_test
async def test_native_keyboard_runs_linked_jinja_despite_build_mode(tmp_path, request, source_fixture):
    source = request.getfixturevalue(source_fixture)
    home = project(tmp_path)
    text = "select {{ 6 * 7 }} as answer"
    put(home, "models/keyboard.sql", text)
    app = DataPugApp(Session({source.id: source}))
    async with app.run_test(size=(140, 50)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
        app.open_dbt_file(str(home), "models/keyboard.sql")
        await settle(app, pilot)
        prior = await select_before_shortcut(app, pilot, "dbt-build")
        app.editor.focus()
        await pilot.press("ctrl+enter")
        await settle(app, pilot)
        await rows_shown(app, pilot, ((42,),))
        assert app.session.history[0].doc == text and tuple(run.id for run in app.runs.records) == prior
        await command(app, pilot, "run")
        await settle(app, pilot)
        assert len(app.session.history) == 2 and tuple(run.id for run in app.runs.records) == prior
        await pilot.press("f5")
        await settle(app, pilot)
        assert len(app.session.history) == 3 and tuple(run.id for run in app.runs.records) == prior


@async_test
async def test_chat_keyboard_creates_model_without_running_then_editor_queries_it(tmp_path, sqlite_project,
                                                                               sqlite_dispatch, monkeypatch):
    text = "select orders from {{ ref('orders') }}"
    turn = script_steps(
        [("write_file", {"path": "models/keyboard_created.sql", "content": text, "create_only": True})],
        reply="Model ready.",
    )
    app = project_app(tmp_path, sqlite_project, turn, auto_accept=True)
    async with app.run_test(size=(150, 58)) as pilot:
        await settle(app, pilot)
        await choose_action(app, pilot, "open-ai")
        field = app.query_one("#ai-input", TextArea)
        field.load_text("Create a new dbt model named keyboard_created from select orders from orders")
        field.focus()
        await pilot.press("ctrl+enter")
        await finish_chat(app, pilot)
        await settle(app, pilot)
        assert not sqlite_dispatch and not app.session.history
        path = "models/keyboard_created.sql"
        assert (sqlite_project / path).read_text() == "select orders from {{ ref('orders') }}"
        page, = [page for page in app.session.workspace["pages"] if page.get("dbt_file", {}).get("path") == path]
        app.open_page(page["id"])
        await settle(app, pilot)
        prior = await select_before_shortcut(app, pilot, "dbt-build")
        start = len(sqlite_dispatch)
        app.editor.focus()
        await pilot.press("ctrl+enter")
        await rows_shown(app, pilot, ((12,),))
        assert [run.verb for run in sqlite_dispatch[start:]] == ["show"]
        assert tuple(run.id for run in app.runs.records) == prior


@pytest.mark.parametrize("shortcut", ["ctrl+enter", "f5"])
@async_test
async def test_keyboard_in_function_editor_previews_function_not_query(parquet_source, shortcut):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(140, 50)) as pilot:
        app.editor.load_text("select 99 as query_only")
        app.action_query_to_fn()
        await pilot.pause()
        form = app.function_editor
        form.query_one("#fn-name").value = "keyboard_answer"
        form.query_one("#fn-body", TextArea).load_text("select 42 as answer")
        form.query_one("#fn-body", TextArea).focus()
        await pilot.press(shortcut)
        await settle(app, pilot)
        assert [[str(cell) for cell in form.preview_grid.get_row_at(row)]
                for row in range(form.preview_grid.row_count)] == [["42"]]
        assert app.function_mode and app.editor.text == "select 99 as query_only"
        assert not app.session.history


@pytest.mark.parametrize("external_change", [False, True], ids=["pending-autosave", "external-source-edit"])
@async_test
async def test_query_snapshot_follows_autosave_but_rejects_later_source_edits(
    sqlite_project, sqlite_dispatch, monkeypatch, external_change,
):
    from datapug.tui import app as app_module

    captured, release = Event(), Event()
    prepare = app_module.prepare_dbt_query_preview

    def paused_prepare(*args, **kwargs):
        run = prepare(*args, **kwargs)
        captured.set()
        release.wait(5)
        return run

    monkeypatch.setattr(app_module, "prepare_dbt_query_preview", paused_prepare)
    monkeypatch.setattr(DataPugApp, "_WORKSPACE_SAVE_INTERVAL", 60)
    path = "models/snapshot_query.sql"
    put(sqlite_project, path, "select 1 as answer")
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 50)) as pilot:
        app.open_dbt_file(str(sqlite_project), path)
        await settle(app, pilot)
        app.editor.load_text("select 42 as answer")
        app.editor.focus()
        grid = app.query_one("#results-table", ResultsTable)
        try:
            await pilot.press("ctrl+enter")
            assert await asyncio.to_thread(captured.wait, 5)
            # An idle save must not invalidate the query's own source snapshot.
            app._flush_workspace()
            if external_change:
                (sqlite_project / path).write_text("select 99 as external_edit", encoding="utf-8")
        finally:
            release.set()
        if external_change:
            async with asyncio.timeout(5):
                while app._dbt_query_task is not None:
                    await pilot.pause()
            assert app.screen is app.screen_stack[0]
            assert "changed" in str(app.query_one("#status", Static).content).lower()
            assert not sqlite_dispatch and not grid.raw_rows
        else:
            await rows_shown(app, pilot, ((42,),))
            assert [run.verb for run in sqlite_dispatch] == ["show"]
        assert app.editor.text == "select 42 as answer" and not app.runs.records
        assert not app.session.history and not app.session.source_connected()


@async_test
async def test_full_lineage_does_not_dispatch_hidden_query_actions(tmp_path, d1_source, d1_harness):
    from tests.test_dbt_analysis import feedback_ready

    root = project(tmp_path)
    put(root, 'models/orders.sql', 'select 1 as id')
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(145, 50)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
        app.editor.load_text('SELECT 43 AS hidden; SELECT 44 AS neighbour')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        requests = list(d1_harness.requests)
        await pilot.press('f10', 'f5', 'ctrl+enter')
        assert not app._modal_open() and app.lineage.canvas.view.has_focus
        assert not app.session.history and d1_harness.requests == requests
        await pilot.press('escape')
        await choose_action(app, pilot, 'run-statement')
        await rows_shown(app, pilot, ((43,),))


@async_test
async def test_sqlite_rejects_rendered_view_after_source_remap(sqlite_project, sqlite_dispatch):
    sources = 'sources: [{name: raw, schema: main, tables: [{name: entries, identifier: orders}]}]'
    put(sqlite_project, 'models/sources.yml', sources)
    model = 'models/entries.sql'
    template = "select orders from {{ source('raw', 'entries') }}"
    put(sqlite_project, model, template)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 50)) as pilot:
        app.open_dbt_file(str(sqlite_project), model)
        await settle(app, pilot)
        app.action_dbt(False)
        await pilot.pause()
        assert 'source(' not in app.editor.text and 'orders' in app.editor.text
        await pilot.press('ctrl+enter')
        await rows_shown(app, pilot, ((12,),))
        put(sqlite_project, 'models/sources.yml', sources.replace('identifier: orders', 'identifier: newer'))
        await pilot.press('ctrl+enter')
        await settle(app, pilot)
        assert len(sqlite_dispatch) == 1 and 'stale' in app._main_outcome.error.lower()
        app.action_dbt(True)
        assert app.editor.text == template
