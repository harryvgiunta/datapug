"""Run diagnostics are rendered against the submitted revision, never the next draft."""
import asyncio
from functools import wraps
from threading import Event

import pytest
from textual.widgets import Input, Static, TabbedContent, TextArea
from textual.widgets.text_area import Selection

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.toolbar_support import action_available, choose_action


def pilot_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


async def submit(pilot, key="f5"):
    await pilot.press(key)
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def error_line(app):
    tabs = app.query_one("#result-tabs", TabbedContent)
    selector = "#results-error" if tabs.active == "tab-results" else ".data-error"
    return str(tabs.get_pane(tabs.active).query_one(selector, Static).content)


def rendered_at(editor, location):
    x, y = editor.wrapped_document.location_to_offset(location) - editor.scroll_offset
    assert 0 <= y < editor.content_size.height, "reported location was not revealed"
    strip = editor.render_line(y)
    cell = strip.crop(x + editor.gutter_width, x + editor.gutter_width + 1)
    return next(iter(cell))


@pilot_test
async def test_cursor_position_uses_document_characters_not_bytes_or_screen_cells(tmp_path):
    app = DataPugApp(Session(data_dir=tmp_path))
    async with app.run_test(size=(80, 25)) as pilot:
        readout = app.query_one("#cursor-position", Static)
        editor = app.editor
        editor.load_text("\u03bb\t\r\n\u754cX")
        for caret, expected in [((0, 1), "Char 2 '\\t' · Ln 1 Col 2"),
                                ((0, 2), "Char 3 '\\r\\n' · Ln 1 Col 3"),
                                ((1, 1), "Char 6 'X' · Ln 2 Col 2"),
                                ((1, 2), "Char 7 EOF · Ln 2 Col 3")]:
            editor.move_cursor(caret)
            await pilot.pause()
            assert str(readout.content) == expected
            assert readout.region.width >= len(expected) and readout.is_on_screen
        editor.load_text("Y")
        await pilot.pause()
        assert str(readout.content) == "Char 1 'Y' · Ln 1 Col 1"
        app.set_pane("sql", True)
        preview = app.query_one("#sql-text", TextArea)
        preview.load_text("preview")
        preview.focus()
        preview.move_cursor((0, 3))
        await pilot.pause()
        assert str(readout.content) == "Char 4 'v' · Ln 1 Col 4"
        editor.focus()
        await pilot.pause()
        assert str(readout.content) == "Char 1 'Y' · Ln 1 Col 1"


@pilot_test
async def test_selection_second_failure_reveals_token_and_keeps_prior_result(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(132, 42)) as pilot:
        editor = app.editor
        # Duplicate spelling before selection; an absolute offset cannot use str.find().
        prefix = "-- absent_col\r\n" * 24 + "/* ignored */ "
        selected = "SELECT 7;\r\nSELECT id,\r\n       absent_col\r\nFROM data;\r\nSELECT 8;"
        editor.load_text(prefix + selected + " SELECT 9;")
        loc = editor.document.get_location_from_index
        start = len(prefix) + selected.index("absent_col")
        token = loc(start)
        selection = Selection(loc(len(prefix) + len(selected)), loc(len(prefix)))
        editor.selection = selection
        await pilot.press("f7")
        assert token[0] - 1 in editor._collapsed
        await submit(pilot)
        assert app._main_outcome.rows == [[7]]
        tabs = app.query_one("#result-tabs", TabbedContent)
        assert tabs.active != "tab-results" and len(app._data_tabs) == 1
        reason = error_line(app)
        assert "statement 2" in reason.lower() and "column" in reason.lower()
        assert f"editor line {token[0] + 1}, column {token[1] + 1}" in reason
        assert editor.selection == selection and token[0] - 1 not in editor._collapsed
        assert all(rendered_at(editor, loc(start + i)).style.underline for i in range(len("absent_col")))
        assert not rendered_at(editor, loc(start - 1)).style.underline
        editor.move_cursor((0, 0))
        await choose_action(app, pilot, "go-to-run-error")
        assert editor.cursor_location == token and rendered_at(editor, token).style.underline
        editor.move_cursor((0, 0))
        await pilot.press("shift+f8")
        assert editor.cursor_location == token
        # A successful subset of the same revision also clears the previous run marker.
        editor.selection = Selection(loc(len(prefix)), loc(len(prefix) + len("SELECT 7")))
        await submit(pilot)
        assert app._main_outcome.rows == [[7]] and not editor.has_run_highlight
        assert not await action_available(app, pilot, "go-to-run-error")


@pilot_test
async def test_point_at_end_of_selection_is_not_preceding_token(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(116, 42)) as pilot:
        editor = app.editor
        editor.load_text("-- context\r\nSELECT 1 +")
        editor.selection = Selection((1, 0), editor.document.end)
        await feedback_ready(app, pilot)
        await submit(pilot, "ctrl+shift+f5")
        assert "editor line 2, column 11" in error_line(app)
        assert rendered_at(editor, (1, 10)).text == "▏"
        # Offline syntax feedback identifies the missing operand at '+'. The server's
        # independent Run location above is the insertion point after it.
        assert rendered_at(editor, (1, 9)).text == '+' and rendered_at(editor, (1, 9)).style.underline
        await pilot.press("shift+f8")
        assert editor.cursor_location == editor.document.end
        await pilot.press("2", "ctrl+z")
        assert editor.text.endswith("SELECT 1 +") and not editor.has_run_highlight
        assert not await action_available(app, pilot, "go-to-run-error")


@pilot_test
async def test_positionless_d1_error_marks_failed_statement_only_and_clears_on_navigation(d1_source, parquet_source):
    session = Session({d1_source.id: d1_source, parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(120, 42)) as pilot:
        editor = app.editor
        editor.load_text("SELECT 1;\nSELECT * FROM private_missing_table;")
        await submit(pilot)
        reason = error_line(app)
        assert "failed statement · editor line 2" in reason and "line 2, column" not in reason
        assert "private_missing_table" not in reason + str(app.query_one("#status", Static).content)
        assert not rendered_at(editor, (1, 14)).style.underline
        assert rendered_at(editor, (1, 14)).style.bgcolor != rendered_at(editor, (0, 0)).style.bgcolor
        prior = app._document_identity
        app.action_new_query()
        await pilot.pause()
        assert not editor.has_run_highlight and not await action_available(app, pilot, "go-to-run-error")
        app.open_page(prior)
        await submit(pilot)
        assert editor.has_run_highlight
        assert app.select_source(parquet_source.id)
        await pilot.pause()
        assert not editor.has_run_highlight and not await action_available(app, pilot, "go-to-run-error")


@pytest.mark.parametrize("mutation", ["edit-and-undo", "identical-reload"])
@pilot_test
async def test_async_failure_never_marks_new_revision_even_with_identical_text(d1_source, d1_harness, mutation):
    entered, release = Event(), Event()

    def fail_after_edit():
        entered.set()
        assert release.wait(8)
        raise ValueError("fixture-private-value")

    d1_harness.connection.create_function("fail_after_edit", 0, fail_after_edit)
    app = DataPugApp(Session({d1_source.id: d1_source}))
    async with app.run_test(size=(120, 40)) as pilot:
        editor = app.editor
        sql = "SELECT fail_after_edit()"
        editor.load_text(sql)
        await pilot.press("ctrl+shift+f5")
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            if mutation == "edit-and-undo":
                await pilot.press("x", "ctrl+z")
            else:
                editor.load_text(sql)
            assert editor.text == sql
        finally:
            release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Editor changed since Run" in error_line(app)
        assert "fixture-private-value" not in error_line(app)
        assert not editor.has_run_highlight and not await action_available(app, pilot, "go-to-run-error")


@pilot_test
async def test_cte_errors_map_copied_sql_without_blaming_the_selected_name_or_function_preview(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(130, 43)) as pilot:
        editor = app.editor
        sql = ("SELECT 'not run';\r\nWITH skipped1 AS (SELECT no_such_field),\r\n"
               "base AS (SELECT missing FROM data),\r\nskipped2 AS (),\r\n"
               "chosen AS (SELECT * FROM base)\r\nSELECT * FROM chosen")
        editor.load_text(sql)
        editor.focus()
        editor.selection = Selection((4, len("chosen AS (SELECT * FROM base)")), (3, 0))
        await submit(pilot, "ctrl+enter")
        reason = error_line(app)
        assert "error · editor line 3, column 17" in reason
        assert rendered_at(editor, (2, 16)).style.underline
        assert not rendered_at(editor, (4, 0)).style.underline
        editor.load_text("SELECT 1")
        app.action_query_to_fn()
        await pilot.pause()
        form = app.function_editor
        form.query_one("#fn-name", Input).value = "broken_preview"
        form.query_one("#fn-body", TextArea).load_text("SELECT missing FROM data")
        form.query_one("#fn-body", TextArea).focus()
        await submit(pilot, "ctrl+r")
        assert "preview failed" in str(form.query_one("#fn-status", Static).content)
        assert not editor.has_run_highlight


@pilot_test
async def test_positionless_cte_failure_identifies_last_selected_definition(d1_source):
    app = DataPugApp(Session({d1_source.id: d1_source}))
    async with app.run_test(size=(120, 42)) as pilot:
        editor = app.editor
        definition = "chosen AS (SELECT * FROM missing_table)"
        editor.load_text(f"WITH first AS (VALUES(1)),\n{definition}\nSELECT 0")
        editor.focus()
        editor.selection = Selection((0, 0), (1, len(definition)))
        await submit(pilot, "ctrl+enter")
        reason = error_line(app)
        assert "selected CTE (generated SQL) · editor line 2" in reason
        assert "editor line 2, column" not in reason


@pilot_test
async def test_expanded_function_and_dbt_errors_separate_editor_and_generated_sql(tmp_path, parquet_source):
    from tests.test_dbt_exchange import manifest, node, project, put

    session = Session({parquet_source.id: parquet_source})
    session.save_fn("bad_query", "", "SELECT private_function_column FROM data", "")
    app = DataPugApp(session)
    async with app.run_test(size=(132, 43)) as pilot:
        app.editor.load_text("SELECT * FROM bad_query()")
        await submit(pilot)
        reason = error_line(app)
        assert "expanded SQL line" in reason and "failed statement · editor line 1" in reason
        assert "editor line 1, column" not in reason
        assert "private_function_column" not in reason + str(app.query_one("#status", Static).content)
        assert not rendered_at(app.editor, (0, 14)).style.underline

        root = project(tmp_path)
        put(root, "models/sources.yml", "sources: [{name: raw, schema: main, tables: [{name: rows, identifier: data}]}]\n")
        manifest(root, {"model.demo.gone": node("gone", '"private_missing_relation"')})
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
        app.editor.load_text("SELECT *\nFROM {{ ref('gone') }}")
        await submit(pilot)
        reason = error_line(app)
        assert "expanded SQL line 2, column 6" in reason
        assert "failed statement · editor lines 1" in reason and "editor line 1, column" not in reason
        assert "private_missing_relation" not in reason
        assert not rendered_at(app.editor, (1, 5)).style.underline

        app.editor.load_text("SELECT missing\nFROM {{ source('raw', 'rows') }}")
        await submit(pilot)
        reason = error_line(app)
        assert "error · editor line 1, column 8" in reason
        assert rendered_at(app.editor, (0, 7)).style.underline
