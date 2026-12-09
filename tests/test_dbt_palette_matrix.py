"""Run dbt editor commands through the visible palette against isolated projects."""
import asyncio
import os

import pytest
import yaml
from textual import events
from textual.widgets import Button, Input, Select, Static, TextArea, Tree
from textual.widgets.text_area import Selection

from datapug.tui.app import DataPugApp
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put, source
from tests.test_dbt_workspace import tree_node
from tests.test_execution_destinations import sqlite_project as sqlite_project
from tests.test_integration_command_effects import command
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_run_mode


async def command_at(app, pilot, name, line, column):
    editor = app.editor
    before = editor.text
    editor.focus()
    editor.move_cursor((line, column))
    app.post_message(events.Paste("\\" + name))
    await pilot.press("ctrl+space")
    choices = app.palette
    assert choices.suggestions_visible, name
    choices.highlighted = next(i for i, e in enumerate(choices.view.entries) if e.action == name)
    await pilot.press(app.session.completion_keys["completion_accept"])
    assert editor.text == before


@pytest.mark.parametrize("action,entered,destination,body", [
    ("dbt-new-file", "analysis/retained.yml", "analysis/retained.yml", "version: 2\n"),
    ("dbt-new-model", "new_name", "models/new_name.sql", "select 2 as id\n"),
])
@async_test
async def test_palette_creates_file_only_at_reviewed_destination(tmp_path, action, entered, destination, body):
    root = project(tmp_path)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.press("ctrl+n")
        await command(app, pilot, action)
        if action == "dbt-new-model":
            assert await pilot.click("#dbt-model-manual")
        path = app.screen.query_one("#dbt-create-path", Input)
        path.value = entered
        app.screen.query_one("#dbt-create-body", TextArea).load_text(body)
        assert not (root / destination).exists()
        await pilot.press("ctrl+s")
        assert app.editor.text == (root / destination).read_text() == body
        if action == "dbt-new-model":
            await command(app, pilot, "dbt-move-model")
            picker = app.screen.query_one("#dbt-move-model", Select)
            assert picker.value == destination
            folder = app.screen.query_one("#dbt-move-destination", Input)
            folder.value = "models/marts"
            folder.focus()
            await pilot.press("enter")
            assert (root / destination).read_text() == body and not (root / "models/marts/new_name.sql").exists()
            assert "models/marts/new_name.sql" in str(app.screen.query_one("#dbt-message", Static).content)
            await pilot.press("enter")
            assert not (root / destination).exists() and (root / "models/marts/new_name.sql").read_text() == body
        assert not app.session.history


@pytest.mark.parametrize("valid", [True, False], ids=["output-column", "input-expression"])
@async_test
async def test_palette_column_rename_previews_then_rewrites_only_verified_bindings(tmp_path, valid):
    root = project(tmp_path)
    # A digit in the alias also lets the command start inside it without swallowing its suffix.
    declaration = "select 21 as k2"
    source = put(root, "models/base.sql", declaration)
    usage = "select b.k2 from {{ ref('base') }} b"
    consumer = put(root, "models/downstream.sql", usage)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(135, 46)) as pilot:
        app.open_dbt_file(str(root), "models/base.sql")
        await app.workers.wait_for_complete()
        await command_at(app, pilot, "dbt-rename-column", 0, declaration.index("k2") + 1 if valid else 7)
        modal = app.screen
        field = modal.query_one("#dbt-rename-name", Input)
        field.value = "new_key"
        field.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        assert source.read_text() == declaration and consumer.read_text() == usage
        if valid:
            patch = modal.query_one("#dbt-rename-diff", TextArea)
            assert patch.is_on_screen and '+select 21 as "new_key"' in patch.text and '+select b."new_key"' in patch.text
            assert await pilot.click("#dbt-rename-submit")
            await app.workers.wait_for_complete()
            assert source.read_text() == app.editor.text == 'select 21 as "new_key"'
            assert consumer.read_text() == usage.replace('b.k2', 'b."new_key"')
        else:
            assert "Put the caret on an authored output column name" in str(modal.query_one("#dbt-message", Static).content)
            assert not modal.query_one("#dbt-rename-diff").display
            await pilot.press("escape")
        assert not app.session.history and not (root / "target").exists()


@pytest.mark.parametrize("action", ["dbt-report", "dbt-results"])
@async_test
async def test_runs_palette_opens_project_history_without_authorizing_an_empty_run(tmp_path, action):
    root = project(tmp_path)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 45)) as pilot:
        await pilot.press("ctrl+n")
        app.editor.load_text("select 34")
        await command(app, pilot, action)
        assert app.runs_panel.is_on_screen
        assert str(app.query_one("#runs-summary", Static).content) == "No runs in this project."
        assert not app.query_one("#runs-rerun").display or app.query_one("#runs-rerun", Button).disabled
        assert not app.runs.records and not app.session.history and not (root / "target").exists()


@async_test
async def test_debug_reports_missing_local_profile_without_using_a_database(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "absent", "config-version": 2})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(130, 42)) as pilot:
        await pilot.press("ctrl+n")
        app.editor.load_text("select 34")
        await command(app, pilot, "dbt-debug")
        dismiss = app.screen.query_one("#dbt-run-dismiss", Button)
        async with asyncio.timeout(30):
            while str(dismiss.label) != "Close":
                await pilot.pause()
        receipt = str(app.screen.query_one("#dbt-run-target", Static).content)
        assert "Command: dbt debug" in receipt and str(root) in receipt
        message = str(app.screen.query_one("#dbt-message", Static).content)
        assert "Exit " in message and "Exit 0" not in message and "profiles.yml" in message, message
        assert await pilot.click(dismiss)
        assert app.editor.text == "select 34" and not app.session.history and not (root / "target").exists()


@async_test
async def test_compile_then_preview_cte_refuses_caret_outside_definition(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "demo", "version": "1.0.0", "config-version": 2})
    put(root, "profiles.yml", "demo:\n  target: dev\n  outputs:\n"
        "    dev: {type: postgres, host: 127.0.0.1, port: 1, user: nobody, pass: unused, "
        "dbname: demo, schema: local, threads: 1}\n")
    monkeypatch.setenv("DBT_POPULATE_CACHE", "false")
    sql = "with numbers as (select 2 as n)\nselect n + 3 as answer from numbers"
    model = put(root, "models/numbers_plus.sql", sql)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 46)) as pilot:
        app.open_dbt_file(str(root), "models/numbers_plus.sql")
        await app.workers.wait_for_complete()
        await command(app, pilot, "dbt-compile-project")
        button = app.screen.query_one("#dbt-approve-compile", Button)
        async with asyncio.timeout(10):
            while not button.is_on_screen:
                await pilot.pause()
        assert str(button.label) == "Compile Project" and not (root / "target").exists()
        await pilot.press("escape")
        await command(app, pilot, "dbt-preview-cte")
        assert await pilot.click("#dbt-run-start")
        async with asyncio.timeout(30):
            while "top-level CTE" not in str(app.query_one("#status", Static).content):
                await pilot.pause()
        assert app.query_one("#dbt-compiled-sql", TextArea).text == model.read_text() == sql
        assert not app.query_one("#results-table", ResultsTable).raw_rows and not app.session.history


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
@async_test
async def test_preview_cte_returns_only_chosen_cte_rows(sqlite_project, monkeypatch):
    monkeypatch.setenv("UV_OFFLINE", "1")
    put(sqlite_project, "macros/increment.sql", "{% macro increment(n) %}{{ n + 1 }}{% endmacro %}")
    path_vars = sqlite_project / "dbt_project.yml"
    path_vars.write_text(path_vars.read_text() + "\nvars: {seed: 40}\n")
    chosen = " y as (select n+1 as answer from data), "
    sql = "with data as (select {{ increment(var('seed')) }} as n),\n" + chosen
    path = "models/numbers_plus.sql"
    model = put(sqlite_project, path, sql)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(140, 46)) as pilot:
        app.open_dbt_file(str(sqlite_project), path)
        await app.workers.wait_for_complete()
        await command(app, pilot, "dbt-debug")
        close = app.screen.query_one("#dbt-run-dismiss", Button)
        async with asyncio.timeout(30):
            while str(close.label) != "Close":
                await pilot.pause()
        message = str(app.screen.query_one("#dbt-message", Static).content)
        assert "Exit 0" in message and "the target connection works" in message, message
        assert await pilot.click(close)
        await choose_run_mode(app, pilot, "dbt-preview-cte")
        app.editor.selection = Selection((1, 0), (1, len(chosen)))
        app.editor.focus()
        await pilot.press("ctrl+shift+enter")
        assert await pilot.click("#dbt-run-start")
        grid = app.query_one("#results-table", ResultsTable)
        async with asyncio.timeout(45):
            while not grid.raw_rows:
                await pilot.pause()
        assert grid.raw_rows == ((42,),) and "CTE y" in str(app.query_one("#status", Static).content)
        assert model.read_text() == app.editor.text == sql and not app.session.history


@async_test
async def test_custom_selection_validates_input_and_shows_exact_plan(tmp_path):
    root = project(tmp_path)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(150, 55)) as pilot:
        await pilot.press("ctrl+n")
        await command(app, pilot, "dbt-selection")
        form = app.query_one("#dbt-run-options")
        select = form.query_one("#dbt-run-options-select", Input)
        assert select.has_focus
        await pilot.press("enter")
        assert "Enter a named selector" in str(form.query_one("#dbt-message", Static).content)
        select.value = "tag:daily"
        form.query_one("#dbt-run-options-exclude", Input).value = "tag:expensive"
        await pilot.pause()
        assert str(form.query_one("#dbt-run-options-plan", Static).content) == (
            "Selection to preview: dbt build --select tag:daily --exclude tag:expensive")
        assert not form.query_one("#dbt-run-options-run").display
        await pilot.press("escape")
        assert not app.runs.records and not (root / "target").exists()


@async_test
async def test_unit_fixture_command_validates_and_writes_exact_yaml(tmp_path):
    root = project(tmp_path)
    put(root, "models/up.sql", "select 3 as n")
    body = "select n from {{ ref('up') }}"
    model = put(root, "models/copy.sql", body)
    path = root / "models/copy__retains.yml"
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 50)) as pilot:
        app.open_dbt_file(str(root), "models/copy.sql")
        await app.workers.wait_for_complete()
        await command(app, pilot, "dbt-create-unit-test")
        form = app.screen
        form.query_one("#unit-name", Input).value = "retains"
        given = form.query_one("#unit-given", TextArea)
        assert yaml.safe_load(given.text) == [{"input": "ref('up')", "rows": []}]
        expected = form.query_one("#unit-expect", TextArea)
        expected.load_text("rows: not-a-list")
        create = form.query_one("#unit-create", Button)
        create.focus()
        await pilot.press("enter")
        assert "Fixture rows must be a list" in str(form.query_one("#dbt-message", Static).content) and not path.exists()
        expected.focus()
        await pilot.press("ctrl+a")
        app.post_message(events.Paste("rows: [{n: 3}]"))
        await pilot.pause()
        assert await pilot.click("#unit-create")
        assert yaml.safe_load(path.read_text()) == {"version": 2, "unit_tests": [{"name": "retains", "model": "copy",
            "given": [{"input": "ref('up')", "rows": []}], "expect": {"rows": [{"n": 3}]}}]}
        assert model.read_text() == body and not app.session.history


@async_test
async def test_project_tool_palette_refuses_unselected_executable(tmp_path):
    root = project(tmp_path)
    path = put(root, "models/retain.sql", "select 36")
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(150, 55)) as pilot:
        app.open_dbt_file(str(root), "models/retain.sql")
        await app.workers.wait_for_complete()
        await command(app, pilot, "dbt-project-tools")
        form = app.screen
        assert form.query_one("#tool-scope", Select).value == "current"
        assert await pilot.click("#tool-run")
        await app.workers.wait_for_complete()
        assert "absolute path to the selected tool" in str(form.query_one("#dbt-message", Static).content)
        assert not form.query_one("#tool-apply", Button).is_on_screen
        await pilot.press("escape")
        assert path.read_text() == app.editor.text == "select 36" and not app.session.history


@async_test
async def test_impact_palette_compares_metadata_without_reading_a_warehouse(tmp_path):
    from tests.test_dbt_impact import make_project

    root = make_project(tmp_path)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(145, 50)) as pilot:
        app.open_dbt_file(str(root), "models/orders.sql")
        await app.workers.wait_for_complete()
        await command(app, pilot, "dbt-impact")
        form = app.screen
        field = form.query_one("#impact-baseline", Input)
        field.value = "state"
        field.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        report = str(form.query_one("#impact-report", Static).content)
        assert "model.demo.orders" in report and "exposure.demo.dashboard" in report and "- old" in report
        field.value = "other"
        await pilot.pause()
        assert str(form.query_one("#impact-report", Static).content) == "No reviewed baseline."
        assert form.query_one("#impact-read", Button).disabled and not app.session.history


@pytest.mark.parametrize("action", ["dbt-lineage", "dbt-problems"])
@async_test
async def test_analysis_command_navigates_to_its_authored_evidence(tmp_path, action):
    root = project(tmp_path)
    upstream = put(root, "models/up.sql", "select 3 as n")
    body = "select n from {{ ref('up') }}" if action == "dbt-lineage" else "select 7)"
    model = put(root, "models/subject.sql", body)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(130, 50)) as pilot:
        app.open_dbt_file(str(root), "models/subject.sql")
        await command(app, pilot, action)
        async with asyncio.timeout(5):
            while not app.dbt_authoring.current:
                await pilot.pause()
        if action == "dbt-lineage":
            from datapug.tui.lineage_inspector import DbtLineage, LineageRow
            inspector = app.query_one(DbtLineage)
            assert inspector.is_on_screen and inspector.path == 'models/subject.sql'
            row = next(r for r in inspector.query_one('#lineage-upstream-rows').query(LineageRow) if r.label == 'up')
            row.focus()
            await pilot.press('enter')
            assert app.editor.text == upstream.read_text() and app.editor.has_focus
        else:
            listing = app.query_one("#problems-output-list")
            assert listing.has_focus
            await pilot.press("n")
            assert app.editor.has_focus and app.editor.cursor_location == (0, body.index(")"))
            assert app.editor.text == model.read_text() == body
        assert not app.session.history


@async_test
async def test_dbt_switch_converts_authored_source_without_rewriting_file(tmp_path):
    root = project(tmp_path)
    source(root)
    text = "select * from {{ source('landing', 'orders') }}"
    model = put(root, "models/local.sql", text)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(145, 50)) as pilot:
        app.open_dbt_file(str(root), "models/local.sql")
        app.editor.focus()
        app.editor.move_cursor(app.editor.document.end)
        app.post_message(events.Paste("\\dbt"))
        await pilot.press("ctrl+space")
        app.palette.highlighted = app.palette.view.labels.index("dbt")
        await pilot.press(app.session.completion_keys["completion_accept"])
        assert app.editor.text.replace('"', '') == "select * from raw.orders"
        assert model.read_text() == text and not app.session.history


@async_test
async def test_references_command_follows_consumer_of_open_model(tmp_path):
    root = project(tmp_path)
    statement = "select 1 as n"
    put(root, "models/up.sql", statement)
    consumer = put(root, "models/consumer.sql", "select n from {{ ref('up') }}")
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(145, 50)) as pilot:
        app.open_dbt_file(str(root), "models/up.sql")
        async with asyncio.timeout(5):
            while not app.dbt_authoring.current:
                await pilot.pause()
        await command_at(app, pilot, "dbt-references", 0, len("select"))
        async with asyncio.timeout(5):
            while not app.screen.query("#dbt-usage-list"):
                await pilot.pause()
        listing = app.screen.query_one("#dbt-usage-list")
        assert [str(o.prompt).split(':')[0] for o in listing.options] == ["models/consumer.sql"]
        listing.focus()
        await pilot.press("enter")
        assert app.editor.text == consumer.read_text() and app.editor.cursor_location[0] == 0
        assert not app.session.history


@async_test
async def test_unlinked_sql_cannot_run_yaml_unit_or_rename_a_model_column(tmp_path):
    root = project(tmp_path)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.press("ctrl+n")
        sql = "select 88 as untouched"
        app.editor.load_text(sql)
        main = app.screen
        for action in ("dbt-rename-column", "dbt-run-unit-test", "dbt-create-unit-test", "dbt-impact", "dbt-compiled-counterpart"):
            await command(app, pilot, action)
            assert app.screen is main and app.editor.has_focus and app.editor.text == sql
        assert not app.session.history and not app.runs.records and not (root / "target").exists()


@async_test
async def test_pending_reference_lookup_cannot_jump_after_caret_moves(tmp_path, monkeypatch):
    root = project(tmp_path)
    put(root, "models/up.sql", "select 1 as n")
    put(root, "models/consumer.sql", "select n from {{ ref('up') }}")
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(145, 50)) as pilot:
        app.open_dbt_file(str(root), "models/up.sql")
        async with asyncio.timeout(5):
            while not app.dbt_authoring.current:
                await pilot.pause()
        started, release = asyncio.Event(), asyncio.Event()
        analyze = app.dbt_authoring._work

        async def gated(*args):
            started.set()
            await release.wait()
            await analyze(*args)

        monkeypatch.setattr(app.dbt_authoring, "_work", gated)
        main = app.screen
        try:
            await command_at(app, pilot, "dbt-references", 0, len("select"))
            await asyncio.wait_for(started.wait(), 5)
            await pilot.press("end")
        finally:
            release.set()
        await app.workers.wait_for_complete()
        assert app.screen is main and app.editor.has_focus and app.editor.cursor_location == app.editor.document.end
        assert app.editor.text == "select 1 as n" and not app.session.history
