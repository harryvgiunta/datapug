"""Project links are navigation, not execution; native and dbt guards follow different identities."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest
from jinja2 import Environment
from psycopg.pq import TransactionStatus
from textual.widgets import Button, Checkbox, DataTable, Input, OptionList, Select, Static
from textual.widgets.text_area import Selection

from datapug_dbt import dbt_run
from datapug_dbt.dbt_run import DbtRun
from datapug.engine import DataSource
from datapug.source_keys import POSTGRES_FIELDS, profile_key
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DBTScreen, DbtRunOptionsForm, DbtRunScreen
from datapug.tui.query_toolbar import RunSplitButton
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_dbt_run import _event
from tests.test_edit_connection import choose_connection
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test
from tests.toolbar_support import assert_empty_editor, choose_action, choose_run_mode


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


@pytest.fixture
def sqlite_project(tmp_path, monkeypatch):
    home = project(tmp_path, extra={"profile": "local_reports"})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(home))
    put(home, "profiles.yml", f"""local_reports:
  target: offline
  outputs:
    offline:
      type: sqlite
      threads: 1
      database: reports
      schema: main
      schemas_and_paths: {{main: {json.dumps((home / 'reports.db').as_posix())}}}
      schema_directory: {json.dumps(home.as_posix())}
""")
    put(home, "README.md", "# Local reports\n")
    put(home, "models/orders.sql", "select 12 as orders\n")
    return home


async def settle(app, pilot):
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.fixture
def dispatches(monkeypatch):
    plans = []

    async def execute(plan, progress=None, *, node_progress=None):
        plans.append(plan)
        return dbt_run.DbtRunResult(0)

    monkeypatch.setattr(DbtRun, "execute", execute)
    return plans


async def select_model_command(app, pilot, command):
    await choose_run_mode(app, pilot, f"dbt-{command}")


async def choose_project_database(app, pilot):
    assert app.query_one(RunSplitButton).selection == "sql"
    native = app.query_one("#native-destination", Static)
    assert native.display and str(native.content) == "Native SQL · Offline"
    assert "project-only workspace" in str(native.tooltip)
    assert str(app.query_one("#run-query", Button).label) == "Connect to run"
    assert await pilot.click("#run-query")
    picker = app.screen.query_one("#project-postgres", Select)
    picker.focus()
    await pilot.press("enter", "end", "enter")
    assert picker.value == profile_key(PROFILE)


@async_test
async def test_run_model_prefers_uv_and_repeat_respects_saved_runtime(tmp_path, monkeypatch, dispatches):
    from textual.widgets import Checkbox

    home = home_with_targets(tmp_path)
    uv = tmp_path / "tool bin" / ("uv.exe" if os.name == "nt" else "uv")
    dbt = home / ".venv" / ("Scripts/dbt.exe" if os.name == "nt" else "bin/dbt")
    monkeypatch.setattr(os, "get_exec_path", lambda *args: [str(uv.parent)])
    monkeypatch.setattr(dbt_run, "_native_dbt", lambda path: path in {uv, dbt})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(home))
    monkeypatch.setenv("DBT_TARGET", "dev")
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    app = DataPugApp(Session(dbt_root=home))
    async with app.run_test(size=(132, 48)) as pilot:
        app.open_dbt_file(str(home), "models/orders.sql")
        await settle(app, pilot)
        # Default auto-detect uses project's .venv rather than forcing uv run dbt.
        await select_model_command(app, pilot, "run")
        await settle(app, pilot)
        assert dispatches[-1].runtime.argv == (str(dbt),)
        assert dispatches[-1].selector == "package:demo,path:models/orders.sql"
        # Toggle "Use uv run dbt" checkbox ON in Project Home.
        form = DBTScreen(app)
        app.push_screen(form)
        await pilot.pause()
        toggle = form.query_one("#dbt-use-uv-run", Checkbox)
        assert toggle.value is False
        toggle.value = True
        await pilot.pause()
        assert form.query_one("#dbt-runtime-path", Input).value == "uv run dbt"
        assert "uv run dbt" in str(form.query_one("#dbt-runtime-status", Static).content)
        assert await pilot.click("#dbt-open")
        await settle(app, pilot)
        assert app.session.dbt_runtime_path == "uv run dbt"
        assert await pilot.click("#run-query")
        await settle(app, pilot)
        assert dispatches[-1].runtime.argv == (str(uv), "run", "dbt")
        assert dispatches[-1].target.name == "dev" and dispatches[-1].verb == "run"
        # Toggle OFF and verify explicit override input also syncs cleanly.
        form2 = DBTScreen(app)
        app.push_screen(form2)
        await pilot.pause()
        toggle2 = form2.query_one("#dbt-use-uv-run", Checkbox)
        assert toggle2.value is True
        toggle2.value = False
        await pilot.pause()
        assert form2.query_one("#dbt-runtime-path", Input).value == ""
        form2.query_one("#dbt-runtime-path", Input).value = ".venv"
        await pilot.pause()
        assert toggle2.value is False
        assert await pilot.click("#dbt-list-targets")
        assert ".venv" in str(form2.query_one("#dbt-runtime-status", Static).content)
        assert await pilot.click("#dbt-open")
        await settle(app, pilot)
        assert app.session.dbt_runtime_path == ".venv"
        assert await pilot.click("#run-query")
        await settle(app, pilot)
        assert dispatches[-1].runtime.argv == (str(dbt),)


@async_test
async def test_project_model_menu_launches_exact_model_and_scope(sqlite_project, dispatches):
    path = "models/orders.sql"
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(130, 48)) as pilot:
        app.open_dbt_file(str(sqlite_project), "README.md")
        await settle(app, pilot)
        workspace = app.screen
        commands = ("run", "run-with-deps", "run-with-descendants", "run-with-both", "build", "test")
        for index, command in enumerate(commands):
            await select_model_command(app, pilot, command)
            if index == 0:
                assert app.screen is workspace and not dispatches and not app.runs.records
                assert not (sqlite_project / "target").exists() and not (sqlite_project / "logs").exists()
                models = app.runs_panel.query_one("#dbt-run-models", OptionList)
                assert models.is_on_screen
                models.highlighted = models.get_option_index(path)
                models.focus()
                await pilot.press("enter")
            await settle(app, pilot)
            assert app.screen is workspace and app.runs_panel.is_on_screen
            assert len(dispatches) == len(app.runs.records) == index + 1
            plan = dispatches[-1]
            assert (plan.root, plan.model_path, plan.target.adapter, plan.target.name) == (sqlite_project, path, "sqlite", "offline")
            assert (plan.verb, plan.model_scope) == ((command, "run") if command in {"build", "test"} else ("run", command))
            assert app.runs.records[0].status == "success"
        assert not app.session.history and not app.session.source_connected()


@async_test
async def test_sqlite_run_offers_selection_for_readme_and_blank_page(sqlite_project, monkeypatch):
    dispatch = Mock(side_effect=AssertionError("choosing a dbt action must not launch dbt"))
    monkeypatch.setattr(dbt_run, "_execute", dispatch)
    session = Session(dbt_root=sqlite_project)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 44)) as pilot:
        app.open_dbt_file(str(sqlite_project), "README.md")
        await settle(app, pilot)
        workspace = app.screen
        mode = app.query_one(RunSplitButton)
        assert mode.selection == "dbt-selection"
        await choose_run_mode(app, pilot, "dbt-build")
        assert app.runs_panel.query_one("#dbt-run-models").is_on_screen
        await pilot.press("escape", "escape")
        app.editor.focus()
        await pilot.press("ctrl+enter")
        assert app.screen is workspace and not app.runs_panel.is_on_screen
        dispatch.assert_not_called()
        await choose_run_mode(app, pilot, "dbt-selection")
        assert app.screen is workspace and app.runs_panel.query_one(DbtRunOptionsForm).is_on_screen
        await pilot.press("escape")
        assert await pilot.click("#dbt-close-file")
        assert_empty_editor(app)
        assert await pilot.click("#tab-new")
        assert app.editor.text == "" and mode.selection == "dbt-selection"
        assert await pilot.click("#run-query")
        assert app.screen is workspace and app.runs_panel.query_one(DbtRunOptionsForm).is_on_screen
        await pilot.press("escape")

        picker = app.query_one("#source-select", Select)
        picker.focus()
        await pilot.press("enter")
        menu = picker.query_one(OptionList)
        assert all("Link / open PostgreSQL" not in str(option.prompt) for option in menu.options)
        await pilot.press("escape")

        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await settle(app, pilot)
        assert mode.selection == "dbt-preview"
        assert await pilot.click("#run-query")
        await pilot.pause()  # The newly pushed confirmation must finish mounting its controls.
        assert isinstance(app.screen, DbtRunScreen)
        assert str(app.screen.query_one("#dbt-run-start", Button).label) == "Compile"
        await pilot.press("escape")
        dispatch.assert_not_called()
        assert not session.source_connected() and not session.history

    reopened = DataPugApp(Session(dbt_root=sqlite_project))
    async with reopened.run_test(size=(120, 44)) as pilot:
        await settle(reopened, pilot)
        assert reopened.editor.text == (sqlite_project / "models/orders.sql").read_text("utf-8")
        assert reopened.query_one(RunSplitButton).selection == "dbt-preview"
        dispatch.assert_not_called()


@async_test
async def test_singular_test_modes_require_current_project_inventory(sqlite_project, dispatches):
    home = sqlite_project
    config = home / "dbt_project.yml"
    put(home, "dbt_project.yml", config.read_text("utf-8") + "test-paths: [checks]\n")
    path = "checks/nested/assert_orders.sql"
    others = ("tests/assert_orders.sql", "checks/generic/validation.sql", "checks/fixtures/orders.sql",
              "checks/vendor/tests/in_package.sql", "checks/ignored.sql")
    put(home, "checks/vendor/dbt_project.yml", "name: other\n")
    put(home, ".dbtignore", "checks/ignored.sql\n")
    for name in (path, *others):
        put(home, name, "select 1 where 1 = 0\n")
    app = DataPugApp(Session(dbt_root=home))
    async with app.run_test(size=(120, 44)) as pilot:
        await settle(app, pilot)
        mode = app.query_one(RunSplitButton)
        for name in others:
            app.open_dbt_file(str(home), name)
            await pilot.pause()
            assert "dbt-build-test" not in mode.modes and "dbt-test-file" not in mode.modes
        app.open_dbt_file(str(home), path)
        await pilot.pause()
        assert mode.selection == "dbt-build-test"
        protection = app._destination_target.protection_key
        app.session.save_workspace(protected_dbt_outputs={protection: True})
        assert not dispatches and not (home / "target").exists()
        workspace = app.screen
        await choose_run_mode(app, pilot, "dbt-test-file")
        await settle(app, pilot)
        blocked, = app.runs.records
        assert app.screen is workspace and app.runs_panel.is_on_screen
        assert blocked.status == "failed" and any("PROTECTED" in msg for msg in blocked.messages)
        assert not dispatches
        app.session.save_workspace(protected_dbt_outputs={})
        assert await pilot.click("#run-query")
        await settle(app, pilot)
        plan, = dispatches
        assert (plan.root, plan.model_path, plan.verb, plan.singular_test) == (home, path, "test", True)
        assert [r.status for r in app.runs.records] == ["success", "failed"]


@pytest.mark.parametrize("trigger", ["ctrl+enter", "shift+enter", "actions"])
@async_test
async def test_selected_test_fragment_previews_only_literal_sql(sqlite_project, monkeypatch, trigger):
    path = "tests/assert_orders.sql"
    fragment = "select 42 as n, '{{ 2 + 2 }}' as literal"
    put(sqlite_project, path, f"select * from {{{{ ref('orders') }}}}\nunion all\n{fragment}\n")
    calls = []

    async def execute(run, args, events):
        calls.append((events.verb, run.target.adapter, run.target.name))
        sql = Environment().from_string(args[args.index("--inline") + 1]).render()
        with closing(sqlite3.connect(":memory:")) as con:
            con.row_factory = sqlite3.Row
            rows = [dict(row) for row in con.execute(sql)]
        _event(events, "MainReportVersion", "A001")
        _event(events, "ShowNode", "Q041", is_inline=True, node_name="inline_query", output_format="json",
               preview=json.dumps(rows))
        return 0

    monkeypatch.setattr(dbt_run, "_execute", execute)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(120, 44)) as pilot:
        app.open_dbt_file(str(sqlite_project), path)
        await settle(app, pilot)
        mode = app.query_one(RunSplitButton)
        assert mode.selection == "dbt-build-test"
        app.editor.focus()
        app.editor.selection = Selection((2, len(fragment)), (2, 0))
        await pilot.pause()
        assert mode.selection == "dbt-query"
        grid = app.query_one("#results-table", ResultsTable)
        if trigger == "actions":
            await choose_action(app, pilot, "dbt-test-query")
        else:
            await pilot.press(trigger)
        async with asyncio.timeout(5):
            while not grid.row_count:
                await pilot.pause()
        assert calls == [("show", "sqlite", "offline")]
        assert grid.raw_rows == ((42, "{{ 2 + 2 }}"),) and not app.session.history
        app.editor.move_cursor((0, 0))
        await pilot.pause()
        assert mode.selection == "dbt-build-test"


@pytest.mark.parametrize("preview_key", ["shift+enter", "ctrl+enter"])
@async_test
async def test_shift_enter_obeys_find_and_protection_without_replacing_f5(sqlite_project, dispatches, preview_key):
    path = "tests/assert_orders.sql"
    text = "select orders from {{ ref('orders') }}\n"
    put(sqlite_project, path, text)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(120, 44)) as pilot:
        app.open_dbt_file(str(sqlite_project), path)
        await settle(app, pilot)
        app.editor.focus()
        app.editor.move_cursor((0, 0))
        await pilot.press("ctrl+f")
        field = app.query_one("#find-query", Input)
        field.value = "orders"
        await pilot.pause()
        first = app.editor.selection
        await pilot.press("shift+enter")
        assert field.has_focus and app.editor.selected_text == "orders" and app.editor.selection != first
        assert not dispatches

        await pilot.press("escape")
        app.editor.move_cursor((1, 0))
        protection = app._destination_target.protection_key
        app.session.save_workspace(protected_dbt_outputs={protection: True})
        await pilot.press(preview_key)
        async with asyncio.timeout(5):
            while app._dbt_query_task is not None or "PROTECTED" not in str(
                app.query_one("#status", Static).content
            ):
                await pilot.pause()
        assert not dispatches and app.screen is app.screen_stack[0]
        assert "PROTECTED" in app._main_outcome.error
        assert app.editor.text == text
        app.session.save_workspace(protected_dbt_outputs={})
        app.editor.focus()
        await pilot.press("f5")
        await settle(app, pilot)
        plan, = dispatches
        assert (plan.verb, plan.singular_test, plan.model_path) == ("build", True, path)


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
@async_test
async def test_shift_enter_previews_pagila_test_rows_on_sqlite_target(sqlite_project, monkeypatch):
    monkeypatch.setenv("UV_OFFLINE", "1")
    sql = ("select count(*) as failing_count\n"
           "from {{ ref('pagila_analytics_row_count') }}\n"
           "having count(*) <> 1 or count(row_count) <> 1 or min(row_count) < 0\n")
    put(sqlite_project, "models/pagila_analytics_row_count.sql",
        "{{ config(alias='published_counts', materialized='table') }}\nselect -999 as row_count\n")
    whole = "tests/valid_row_count.sql"
    selection = "tests/extended_row_count.sql"
    put(sqlite_project, whole, sql)
    put(sqlite_project, selection, sql + "union all select 99 as failing_count\n")
    db = sqlite_project / "reports.db"
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("create table published_counts(row_count integer)")
        con.execute("insert into published_counts values (37)")

    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(120, 44)) as pilot:
        await settle(app, pilot)
        grid = app.query_one("#output-slot #results-table", ResultsTable)
        for path in (whole, selection):
            app.open_dbt_file(str(sqlite_project), path)
            await pilot.pause()
            text = (sqlite_project / path).read_text("utf-8")
            app.editor.focus()
            if path == whole:
                app.editor.move_cursor((3, 0))  # Empty line beyond the query.
                assert not app.editor.selected_text
            else:
                with closing(sqlite3.connect(db)) as con, con:
                    con.execute("insert into published_counts values (42)")
                app.editor.selection = Selection((3, 0), (0, 0))
                assert app.editor.selected_text == sql
            previous = app._main_outcome
            await pilot.press("shift+enter")
            async with asyncio.timeout(45):
                while app._main_outcome is previous or app._main_outcome is None:
                    await pilot.pause(.05)
            outcome = app._main_outcome
            assert outcome.ok, outcome.error
            assert grid.is_on_screen and outcome.total == len(grid.raw_rows)
            status = str(app.query_one("#results-status", Static).content)
            assert "dbt target offline" in status and f"{outcome.total} row(s)" in status
            if path == whole:
                assert grid.raw_rows == ()
            else:
                assert (grid.raw_columns, grid.raw_rows) == (("failing_count",), ((2,),))
            assert app.editor.text == text == (sqlite_project / path).read_text("utf-8")
        assert not app.runs.records and not app.session.history and not app.session.source_connected()
        assert not (sqlite_project / "target").exists() and not (sqlite_project / "logs").exists()
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("select row_count from published_counts order by row_count").fetchall() == [(37,), (42,)]


@async_test
async def test_sqlite_scratch_run_previews_exact_query_via_dbt_show(sqlite_project, monkeypatch):
    calls = []

    async def execute(run, args, events):
        calls.append((events.verb, run.target.adapter, run.target.name, args))
        _event(events, "MainReportVersion", "A001")
        _event(events, "ShowNode", "Q041", is_inline=True, node_name="inline_query", output_format="json",
               preview=json.dumps([{"films": len(calls)}]))
        return 0

    monkeypatch.setattr(dbt_run, "_execute", execute)
    session = Session(dbt_root=sqlite_project)
    origin = session.source_key()
    app = DataPugApp(session)
    async with app.run_test(size=(120, 44)) as pilot:
        await settle(app, pilot)
        workspace = app.screen
        grid = app.query_one("#output-slot #results-table", DataTable)
        single = "select count(*) as films from film"
        selected = "select 'literal;value' as films"
        at_caret = "select 3 as films"
        draft = f"delete from film;\n{selected};\n{at_caret}"
        for number, (shortcut, expected) in enumerate(((None, single), ("ctrl+enter", selected),
                                                       ("run-statement", at_caret)), 1):
            app.editor.focus()
            if shortcut is None:
                app.editor.load_text(single)
            elif shortcut == "ctrl+enter":
                app.editor.load_text(draft)
                app.editor.selection = Selection((1, len(selected)), (1, 0))
            else:
                app.editor.move_cursor((2, 4))
            await pilot.pause()
            assert app.query_one(RunSplitButton).selection == "dbt-query"
            if shortcut is None:
                assert await pilot.click("#run-query")
            elif shortcut == "run-statement":
                await choose_action(app, pilot, "run-statement")
            else:
                await pilot.press(shortcut)
            async with asyncio.timeout(5):
                while (len(calls) < number or app.screen is not workspace or not grid.row_count
                       or str(grid.get_row_at(0)[0]) != str(number)):
                    await pilot.pause()
            assert len(calls) == number
            verb, adapter, target, args = calls[-1]
            assert (verb, adapter, target) == ("show", "sqlite", "offline")
            with closing(sqlite3.connect(":memory:")) as con:
                con.execute("create table film(id int)")
                con.execute("insert into film values (1), (2)")
                rendered = Environment().from_string(args[args.index("--inline") + 1]).render()
                assert con.execute(rendered).fetchall() == con.execute(expected).fetchall()
            assert [str(cell) for cell in grid.get_row_at(0)] == [str(number)]
            assert grid.is_on_screen and grid.region.y >= app.editor.region.bottom
            assert app.editor.text == (single if shortcut is None else draft)
            assert session.source_key() == origin and not session.source_connected() and not session.history
        assert not session.postgres_profiles

        app.editor.focus()
        app.editor.load_text("delete from film")
        await pilot.press("f5")
        assert app.screen is workspace and len(calls) == 3
        assert "without SQL writes" in str(app.query_one("#status", Static).content)
        app.editor.load_text(single)
        session.save_workspace(protected_dbt_outputs={app._destination_target.protection_key: True})
        await pilot.press("ctrl+enter")
        async with asyncio.timeout(5):
            while app._dbt_query_task is not None or "PROTECTED" not in str(app.query_one("#status", Static).content):
                await pilot.pause()
        assert len(calls) == 3 and not session.history and app.screen is workspace
        assert "PROTECTED" in app._main_outcome.error


@async_test
async def test_project_links_only_after_choice_and_restores_independent_drafts(tmp_path, monkeypatch, dispatches):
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
        target = app.query_one("#dbt-destination")
        assert "analytics / prod" in target.render_line(0).text
        assert "analytics / prod · database warehouse · schema reports" in str(target.tooltip)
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
        assert not app.runs.records and not dispatches
        path = "models/orders.sql"
        app.open_dbt_file(str(home), path)
        await settle(app, pilot)
        await select_model_command(app, pilot, "build")
        await settle(app, pilot)
        native_run, = app.runs.records
        assert native_run.workspace == key and native_run.status == "success"
        assert app.select_source(project_key)
        await settle(app, pilot)
        assert app.editor.text == "select 'project draft'" and session.source_key() == project_key
        assert not app.runs.records
        draft_page = app._document_identity
        app.open_dbt_file(str(home), path)
        await settle(app, pilot)
        await select_model_command(app, pilot, "test")
        await settle(app, pilot)
        project_run, = app.runs.records
        assert project_run.workspace == project_key and project_run.id != native_run.id
        assert project_run.status == "success"
        assert [(p.root, p.model_path, p.verb) for p in dispatches] == [(home, path, "build"), (home, path, "test")]
        app.open_page(draft_page)
        await pilot.pause()

    reopened = Session(dbt_root=home)
    monkeypatch.setattr(reopened, "build_postgres_source", connect)
    again = DataPugApp(reopened)
    async with again.run_test(size=(145, 52)) as pilot:
        await settle(again, pilot)
        assert reopened.source_key() == project_key and again.editor.text == "select 'project draft'"
        assert connects == ["native_dev"] and not reopened.history
        assert [r.id for r in again.runs.records] == [project_run.id]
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
async def test_independent_protections_block_dispatch_and_follow_target_override(tmp_path, monkeypatch, dispatches):
    home = home_with_targets(tmp_path)
    con = Mock(closed=False)
    con.info.transaction_status = TransactionStatus.IDLE
    source = DataSource("dev", "Development", "", "postgres-live", "postgres", con=con,
                        postgres={k: PROFILE[k] for k in POSTGRES_FIELDS})
    session = Session({source.id: source})
    monkeypatch.setattr(session, "preflight_run", lambda captured: captured is source)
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
        assert "READ ONLY" not in str(native.content) and "TX idle" not in str(native.content)
        resting = "\n".join(row.text for row in app.screen._compositor.render_strips())
        assert "native_dev / workspace" in resting and "analytics / prod" in resting
        assert "TX idle" not in resting and "READ ONLY" not in resting and "saved-postgres:" not in resting
        con.info.transaction_status = TransactionStatus.INERROR
        app._show_destinations()
        await pilot.pause()
        assert "TX FAILED · ROLLBACK" in "\n".join(row.text for row in app.screen._compositor.render_strips())
        con.info.transaction_status = TransactionStatus.IDLE
        app._show_destinations()
        assert "PROTECTED READ ONLY" in str(app.query_one("#run-query").tooltip)
        assert app.query_one(RunSplitButton).selection == "sql"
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
        await select_model_command(app, pilot, "run-with-descendants")
        await settle(app, pilot)
        blocked, = app.runs.records
        assert blocked.status == "failed" and any("PROTECTED" in msg for msg in blocked.messages)
        assert not dispatches
        app.show_dbt_explorer()
        await pilot.pause()
        assert await pilot.click("#dbt-home")
        app.screen.query_one("#dbt-target-override", Input).value = "dev"
        assert await pilot.click("#dbt-open")
        await settle(app, pilot)
        dest = app.query_one("#dbt-destination")
        assert "analytics / dev" in dest.render_line(0).text
        desc = str(dest.tooltip)
        assert "analytics / dev · database scratch · schema unknown" in desc
        assert "PROTECTED" not in desc and "PRIVATE_SCHEMA" not in desc and "private.dev" not in desc
        assert "native_dev" in str(app.query_one("#native-destination").content)
        assert "native_dev / workspace" in "".join(s.text for s in app.screen._compositor.render_strips())
        await select_model_command(app, pilot, "run")
        await settle(app, pilot)
        plan, = dispatches
        assert (plan.root, plan.model_path, plan.target.name) == (home, "models/orders.sql", "dev")
        assert app.runs.records[0].status == "success"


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


@async_test
async def test_use_uv_run_dbt_checkbox_and_settings_toggle(tmp_path, monkeypatch):
    from datapug_dbt.dbt_run import UV_RUN_DBT_RUNTIME
    from datapug.tui.settings import SettingsScreen

    home = home_with_targets(tmp_path)
    fake_uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    fake_uv.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_uv.chmod(0o755)
    monkeypatch.setattr(dbt_run, "_uv_on_path", lambda: fake_uv)

    session = Session(data_dir=tmp_path / "state")
    app = DataPugApp(session)
    async with app.run_test(size=(120, 44)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
        await settle(app, pilot)
        assert session.dbt_runtime_path == ""

        # 1. Project Home checkbox toggles uv run dbt and remembers custom override text.
        app.push_screen(DBTScreen(app))
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, DBTScreen)
        checkbox = screen.query_one("#dbt-use-uv-run", Checkbox)
        runtime_input = screen.query_one("#dbt-runtime-path", Input)
        assert checkbox.value is False and runtime_input.value == ""

        runtime_input.value = str(tmp_path / "custom-venv")
        await pilot.pause()
        assert checkbox.value is False

        checkbox.value = True
        await pilot.pause()
        assert runtime_input.value == UV_RUN_DBT_RUNTIME

        checkbox.value = False
        await pilot.pause()
        assert runtime_input.value == str(tmp_path / "custom-venv")

        checkbox.value = True
        await pilot.pause()
        assert runtime_input.value == UV_RUN_DBT_RUNTIME
        assert await pilot.click("#dbt-open")
        await settle(app, pilot)
        assert session.dbt_runtime_path == UV_RUN_DBT_RUNTIME

        # 2. Settings -> Workspace Settings row toggles Use uv run dbt off and back on.
        settings = SettingsScreen(app, menu="workspace")
        app.push_screen(settings)
        await pilot.pause()
        idx = next(i for i, row in enumerate(settings.rows) if row.action == "dbt-use-uv-run")
        assert settings.rows[idx].detail.startswith("on")
        menu = settings.query_one("#settings-menu", OptionList)
        menu.focus()
        menu.highlighted = idx
        await pilot.press("enter")
        await pilot.pause()
        assert session.dbt_runtime_path == ""
        assert settings.rows[idx].detail.startswith("off")

        await pilot.press("enter")
        await pilot.pause()
        assert session.dbt_runtime_path == UV_RUN_DBT_RUNTIME
        assert settings.rows[idx].detail.startswith("on")

