"""Focused pilot coverage of the native SQL workspace and source form."""
from __future__ import annotations

import asyncio
from functools import wraps
from textual import events
from textual.widgets import Button, DataTable, Input, OptionList, Select, Static, Tab, TabbedContent, TextArea

from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug.tui.palette import view_for
from datapug.tui.results import ExportModal, ResultsTable
from datapug.tui.session import Session
from datapug.tui.settings import MENUS


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


@async_test
async def test_blank_disconnected_startup_and_offline_sql_preview():
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(130, 42)) as pilot:
        await pilot.pause()
        assert app.title == "DataPug"
        assert app.editor.text == ""
        assert not session.source_connected()
        assert not session.source.datasets
        assert not session.history
        assert app.editor.has_focus and app.query_one("#results-status").is_on_screen
        assert app.query_one("#result-tabs", TabbedContent).active == "tab-results"
        assert not list(app.query("#dialect-select"))
        assert "dialects" not in MENUS
        assert "18.7" in str(app.query_one("#source-version", Static).content)
        app.editor.load_text("SELECT server_owned_syntax FROM absent_table")
        await pilot.press("ctrl+k")
        await pilot.pause()
        assert app.query_one("#sql-text", TextArea).text == app.editor.text
        assert not session.history
        assert not session.source_connected()


def test_completion_uses_cached_metadata_and_native_keywords(parquet_source, monkeypatch):
    session = Session({parquet_source.id: parquet_source})

    def forbidden(*args, **kwargs):
        raise AssertionError("Completion must never fetch rows")

    monkeypatch.setattr(session, "distinct_values", forbidden)
    select = view_for(session, "SEL", "SEL", 3)
    assert select is not None and "SELECT" in select.labels
    table = view_for(session, "SELECT * FROM da", "SELECT * FROM da", 16)
    assert table is not None and "data" in table.labels
    column = view_for(session, "SELECT la", "SELECT la", 9)
    assert column is not None and "label" in column.labels
    param = view_for(session, "SELECT @mi", "SELECT @mi", 10, parameters=("min_id",))
    assert param is not None and param.labels == ["@min_id"]
    assert view_for(session, "SELECT 'la", "SELECT 'la", 10) is None
    assert view_for(session, "-- SELECT la", "-- SELECT la", 12) is None
    actions = view_for(session, "\\", "\\", 1)
    assert actions is not None and all(entry.action for entry in actions.entries)
    assert not any(entry.label in {"\\from", "\\select", "\\where"} for entry in actions.entries)


@async_test
async def test_sql_completion_run_results_and_multiple_tabs(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        app.editor.load_text("SEL")
        app.editor.move_cursor((0, 3))
        app.editor.focus()
        await pilot.pause()
        await pilot.press(session.completion_keys["completion_accept"])
        assert app.editor.text == "SELECT " and app.editor.cursor_location == (0, 7)
        assert app.palette.is_open and app.palette.view.entries
        sql = "SELECT id, label FROM data ORDER BY id; SELECT count(*) AS n FROM data; SELECT 42 AS answer;"
        app.editor.load_text(sql)
        app.editor.focus()
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.raw_columns == ("id", "label")
        assert grid.raw_rows == ((1, "alpha"), (2, "beta"), (3, None))
        tabs = app.query_one("#result-tabs", TabbedContent)
        buttons = [tab for tab in tabs.query(Tab) if tab.display]
        assert [tab.label_text for tab in buttons] == ["Results 1", "Results 2", "Results 3", "SQL", "History", "Problems"]
        assert tabs.active == "tab-results"
        for tab, rows in zip(buttons[1:3], [((3,),), ((42,),)]):
            await pilot.click(tab)
            assert tabs.get_pane(tabs.active).query_one(ResultsTable).raw_rows == rows
        assert [entry.doc for entry in reversed(session.history)] == [statement.strip() for statement in sql.split(";") if statement]
        assert app.editor.text == sql
        assert "DuckDB" in str(app.query_one("#source-version", Static).content)
        footer = str(app.query_one("#status", Static).content)
        assert "3 results" in footer and "3 rows" not in footer


async def _pointer_event(pilot, event, point, *, button=1):
    # Pilot.click bypasses App's MouseDown/MouseUp synthesis.
    pilot.app.post_message(event(None, *point, 0, 0, button, False, False, False))
    await pilot.pause()


async def _click_at(pilot, point):
    await _pointer_event(pilot, events.MouseDown, point)
    await _pointer_event(pilot, events.MouseUp, point)


@async_test
async def test_editor_click_selects_caret_word_and_logical_line():
    session = Session()
    session.update_settings(intellisense=False)
    app = DataPugApp(session)
    async with app.run_test(size=(110, 42)) as pilot:
        editor = app.editor
        word = "注文.order_id"
        line = "\tSELECT " + "value, " * 20 + word + "  FROM orders;  "
        sql = "-- before\r\n" + line + "\r\n-- after"
        editor.soft_wrap = True
        editor.load_text(sql)
        await pilot.pause()

        async def click(column, times):
            point = editor.wrapped_document.location_to_offset((1, column)) - editor.scroll_offset
            offset = (editor.gutter.left + editor.gutter_width + point.x, editor.gutter.top + point.y)
            assert await pilot.click(editor, offset=offset, times=times)

        column = line.index("_")
        assert editor.wrapped_document.location_to_offset((1, column)).y > 1
        await click(column, 1)
        assert editor.cursor_location == (1, column) and not editor.selected_text
        await click(column, 2)
        assert editor.selected_text == word
        await click(column, 3)
        assert editor.selected_text == line  # Includes indentation and trailing spaces, not CRLF.
        space = line.index("  FROM")
        await click(space, 2)
        assert editor.cursor_location == (1, space) and not editor.selected_text
        assert editor.text == sql


@async_test
async def test_editor_shift_click_highlights_between_clicks_across_lines_wraps_and_drags():
    from textual._xterm_parser import XTermParser
    from textual.widgets.text_area import Selection

    session = Session()
    session.update_settings(intellisense=False)
    app = DataPugApp(session)
    async with app.run_test(size=(110, 42)) as pilot:
        editor = app.editor
        word = "注文.order_id"
        middle = "\tSELECT " + "value, " * 20 + word + "  FROM orders;"
        sql = "-- before\r\n" + middle + "\r\n-- after"
        editor.soft_wrap = True
        editor.load_text(sql)
        await pilot.pause()

        def offset_of(location):
            point = editor.wrapped_document.location_to_offset(location) - editor.scroll_offset
            return (editor.gutter.left + editor.gutter_width + point.x, editor.gutter.top + point.y)

        start = (1, middle.index("SELECT"))
        mid = (1, middle.index(word) + len(word))
        after = (2, len("-- af"))
        before = (0, len("-- "))

        # Forward selection across tabs, soft-wrap, wide characters, and CRLF lines.
        assert await pilot.click(editor, offset=offset_of(start))
        assert editor.selection == Selection.cursor(start)
        assert await pilot.click(editor, offset=offset_of(mid), shift=True)
        assert editor.selection == Selection(start, mid)
        assert editor.selected_text == middle[start[1]:mid[1]]

        # Subsequent Shift+Click keeps the original anchor, both forward and backward.
        assert await pilot.click(editor, offset=offset_of(after), shift=True)
        assert editor.selection == Selection(start, after)
        assert editor.selected_text == middle[start[1]:] + "\r\n-- af"
        assert await pilot.click(editor, offset=offset_of(before), shift=True)
        assert editor.selection == Selection(start, before)
        assert editor.selected_text == "before\r\n" + middle[:start[1]]

        # Rapid double Shift+Click keeps the anchor instead of triggering word selection.
        assert await pilot.click(editor, offset=offset_of(mid), shift=True, times=2)
        assert editor.selection == Selection(start, mid)
        assert editor.selected_text == middle[start[1]:mid[1]]

        # Shift+Click back onto the anchor collapses cleanly to that caret.
        assert await pilot.click(editor, offset=offset_of(start), shift=True)
        assert editor.selection == Selection.cursor(start) and not editor.selected_text

        # Shift+MouseDown followed by drag preserves the first click's anchor.
        drag_mid = (1, middle.index("value, ") + 7)
        await pilot.mouse_down(editor, offset=offset_of(drag_mid), shift=True)
        await pilot.hover(editor, offset=offset_of(mid))
        await pilot.mouse_up(editor, offset=offset_of(mid), shift=True)
        assert editor.selection == Selection(start, mid)
        assert editor.selected_text == middle[start[1]:mid[1]]

        # Keyboard extension, copy, replacement, and undo interoperate normally.
        await pilot.press("shift+right", "ctrl+c")
        assert editor.selected_text == middle[start[1]:mid[1] + 1]
        assert app.clipboard == middle[start[1]:mid[1] + 1]
        await pilot.press("x")
        assert editor.text != sql
        await pilot.press("ctrl+z")
        assert editor.text == sql

        # Double-clicking a word then Shift+Clicking extends from the word start.
        word_loc = (1, middle.index("_"))
        line_end = (1, len(middle))
        assert await pilot.click(editor, offset=offset_of(word_loc), times=2)
        assert editor.selected_text == word
        assert await pilot.click(editor, offset=offset_of(line_end), shift=True)
        assert editor.selection == Selection((1, middle.index(word)), line_end)
        assert editor.selected_text == middle[middle.index(word):]

        # Plain click afterwards collapses selection; non-Shift modifiers and right-click do not extend.
        assert await pilot.click(editor, offset=offset_of(before))
        assert editor.selection == Selection.cursor(before)
        await pilot.click(editor, offset=offset_of(after), shift=True, control=True)
        assert editor.selection == Selection.cursor(before) and not editor.selected_text
        await pilot.click(editor, offset=offset_of(after), shift=True, meta=True)
        assert editor.selection == Selection.cursor(after) and not editor.selected_text
        assert await pilot.click(editor, offset=offset_of(before))
        await pilot.click(editor, offset=offset_of(after), shift=True, button=3)
        assert editor.selection == Selection.cursor(after) and not editor.selected_text

        # End-to-end SGR mouse escape sequences through XTermParser (click + Shift+Click).
        parser = XTermParser()
        p1 = editor.region.offset + offset_of((0, 3))
        p2 = editor.region.offset + offset_of((0, 9))
        for seq in (
            f"\x1b[<0;{p1.x + 1};{p1.y + 1}M\x1b[<0;{p1.x + 1};{p1.y + 1}m",
            f"\x1b[<4;{p2.x + 1};{p2.y + 1}M\x1b[<4;{p2.x + 1};{p2.y + 1}m",
        ):
            for msg in parser.feed(seq):
                app.post_message(msg)
            await pilot.pause()
        assert editor.selection == Selection((0, 3), (0, 9))
        assert editor.selected_text == "before"


@async_test
async def test_shift_click_across_folds_ghost_diffs_readonly_views_and_inputs():
    from textual._xterm_parser import XTermParser
    from textual.widgets.input import Selection as InputSelection
    from textual.widgets.text_area import Selection

    from datapug.tui.inline_git import inline_changes

    session = Session()
    session.update_settings(intellisense=False)
    app = DataPugApp(session)
    async with app.run_test(size=(130, 44)) as pilot:
        editor = app.editor
        sql = "WITH alpha AS (\n  SELECT 1 AS id\n)\nSELECT id FROM alpha;\nSELECT 42;"
        editor.load_text(sql)
        await pilot.pause()

        def offset_of(widget, location):
            point = widget.wrapped_document.location_to_offset(location) - widget.scroll_offset
            return (widget.gutter.left + widget.gutter_width + point.x, widget.gutter.top + point.y)

        # Collapse the CTE, then click above and Shift+Click below the fold.
        await pilot.press("f7")
        assert editor.virtual_size.height == 3
        assert await pilot.click(editor, offset=offset_of(editor, (0, 5)))
        assert await pilot.click(editor, offset=offset_of(editor, (4, 9)), shift=True)
        assert editor.selection == Selection((0, 5), (4, 9))
        assert editor.selected_text == "alpha AS (\n  SELECT 1 AS id\n)\nSELECT id FROM alpha;\nSELECT 42"

        # Shift+Clicking the gutter fold column extends selection instead of toggling the fold.
        fold_y = editor.wrapped_document.location_to_offset((0, 0)).y - editor.scroll_offset.y
        assert await pilot.click(editor, offset=(editor.gutter.left + editor.gutter_width - 2, editor.gutter.top + fold_y), shift=True)
        assert editor.virtual_size.height == 3
        assert editor.selection == Selection((0, 5), (0, 0))
        assert editor.selected_text == "WITH "

        # Inline git diff ghost lines do not hijack Shift+Click, while real lines across them map accurately.
        await pilot.press("f7")
        old_sql = "SELECT 1;\nSELECT deleted_line;\nSELECT 2;"
        new_sql = "SELECT 1;\nSELECT kept_line;\nSELECT 2;"
        editor.load_text(new_sql)
        await pilot.pause()
        editor.set_inline_diff(inline_changes(old_sql, new_sql))
        await pilot.pause()
        assert "deleted_line" in editor.render_line(1).text
        assert await pilot.click(editor, offset=offset_of(editor, (0, 7)))
        ghost_y = editor.gutter.top + 1  # Deleted line rendered above row 1.
        await pilot.click(editor, offset=(editor.gutter.left + editor.gutter_width + 3, ghost_y), shift=True)
        assert editor.selection == Selection.cursor((0, 7))
        assert await pilot.click(editor, offset=offset_of(editor, (2, 8)), shift=True)
        assert editor.selection == Selection((0, 7), (2, 8))
        assert editor.selected_text == "1;\nSELECT kept_line;\nSELECT 2"

        # Read-only SQL preview pane (#sql-text) also supports Shift+Click selection and copy.
        editor.set_inline_diff(None)
        await pilot.press("ctrl+k")
        await pilot.pause()
        preview = app.query_one("#sql-text", TextArea)
        assert preview.text == new_sql
        assert await pilot.click(preview, offset=offset_of(preview, (0, 7)))
        assert await pilot.click(preview, offset=offset_of(preview, (1, 11)), shift=True)
        assert preview.selected_text == "1;\nSELECT kept"
        await pilot.press("ctrl+c")
        assert app.clipboard == "1;\nSELECT kept"

        # Single-line Input (#find-query) supports click -> Shift+Click forward, backward, and drag.
        editor.focus()
        await pilot.press("ctrl+f")
        find_input = app.query_one("#find-query", Input)
        find_input.value = "alpha beta gamma"
        await pilot.pause()

        def input_offset(index):
            return (find_input.gutter.left + index - find_input.scroll_offset.x, find_input.gutter.top)

        assert await pilot.click(find_input, offset=input_offset(6))
        assert find_input.selection == InputSelection.cursor(6)
        assert await pilot.click(find_input, offset=input_offset(10), shift=True)
        assert find_input.selection == InputSelection(6, 10)
        assert find_input.selected_text == "beta"
        assert await pilot.click(find_input, offset=input_offset(0), shift=True)
        assert find_input.selection == InputSelection(6, 0)
        assert find_input.selected_text == "alpha "

        # Shift+Drag in Input keeps the first click's anchor, and plain click collapses.
        await pilot.mouse_down(find_input, offset=input_offset(10), shift=True)
        await pilot.hover(find_input, offset=input_offset(16))
        await pilot.mouse_up(find_input, offset=input_offset(16), shift=True)
        assert find_input.selection == InputSelection(6, 16)
        assert find_input.selected_text == "beta gamma"
        assert await pilot.click(find_input, offset=input_offset(2))
        assert find_input.selection == InputSelection.cursor(2)

        # SGR Shift+Click through App.on_event also extends selection in Input.
        parser = XTermParser()
        p2 = find_input.region.offset + input_offset(10)
        for msg in parser.feed(f"\x1b[<4;{p2.x + 1};{p2.y + 1}M\x1b[<4;{p2.x + 1};{p2.y + 1}m"):
            app.post_message(msg)
        await pilot.pause()
        assert find_input.selection == InputSelection(2, 10)
        assert find_input.selected_text == "pha beta"


@async_test
async def test_shift_click_works_with_default_intellisense_compiled_sql_and_all_text_surfaces():
    from textual.widgets.input import Selection as InputSelection
    from textual.widgets.text_area import Selection

    from datapug.tui.palette import CommandPalette

    sample = "\ntestestsets\ntestset\ntestest\ntestsdfgadfasdf\nasdfadfasdf\n"
    expected_range = "\ntestestsets\ntestset\ntestest\ntestsdfgadfasdf\nasdfadfasdf"

    session = Session()
    # Keep default intellisense=True to match real workspace usage.
    app = DataPugApp(session)
    async with app.run_test(size=(130, 44)) as pilot:
        editor = app.editor
        palette = app.query_one("#palette", CommandPalette)

        def offset_of(widget, location):
            point = widget.wrapped_document.location_to_offset(location) - widget.scroll_offset
            return (widget.gutter.left + widget.gutter_width + point.x, widget.gutter.top + point.y)

        # Type the user's exact multiline sample, click top, then Shift+Click bottom.
        editor.load_text("")
        await pilot.pause()
        await pilot.press("enter")
        for line in sample.strip("\n").splitlines():
            for ch in line:
                await pilot.press(ch)
            await pilot.press("enter")
        await pilot.pause()
        assert editor.text == sample

        assert await pilot.click(editor, offset=offset_of(editor, (0, 0)))
        await pilot.pause()
        assert not palette.is_open
        assert editor.selection == Selection.cursor((0, 0))

        assert await pilot.click(editor, offset=offset_of(editor, (5, 11)), shift=True)
        assert editor.text == sample
        assert editor.selection == Selection((0, 0), (5, 11))
        assert editor.selected_text == expected_range
        assert any(seg.text == "testset" and seg.style and seg.style.bgcolor for seg in editor.render_line(2))
        assert app.screen.selections == {}

        # Even if IntelliSense is actively open over lines below the caret, Shift+Click
        # over that popup dismisses it and highlights the editor range without mutating SQL.
        assert await pilot.click(editor, offset=offset_of(editor, (0, 0)))
        await pilot.press("ctrl+space")
        await pilot.pause()
        assert palette.is_open
        target_screen = editor.region.offset + offset_of(editor, (5, 11))
        assert app.screen.get_widget_at(*target_screen)[0] is palette
        await pilot.click(offset=target_screen, shift=True)
        await pilot.pause()
        assert not palette.is_open
        assert editor.text == sample
        assert editor.selection == Selection((0, 0), (5, 11))
        assert editor.selected_text == expected_range

        # Double Shift+Click on editor keeps range and never leaks into Screen.selections.
        await pilot.click(editor, offset=offset_of(editor, (5, 11)), shift=True, times=2)
        assert editor.selection == Selection((0, 0), (5, 11))
        assert app.screen.selections == {}

        # Compiled SQL pane (#dbt-compiled-sql, read_only=True, soft_wrap=True) highlights
        # everything between click and Shift+Click, copies cleanly, and never leaks Screen selection.
        compiled = app.query_one("#dbt-compiled-sql", TextArea)
        app.query_one("#dbt-compiled-pane").display = True
        compiled.load_text(sample)
        await pilot.pause()
        assert await pilot.click(compiled, offset=offset_of(compiled, (0, 0)))
        assert compiled.selection == Selection.cursor((0, 0))
        await pilot.mouse_down(compiled, offset=offset_of(compiled, (5, 11)), shift=True)
        # Releasing Shift before releasing MouseUp still preserves the highlighted range.
        await pilot.mouse_up(compiled, offset=offset_of(compiled, (5, 11)), shift=False)
        assert compiled.selection == Selection((0, 0), (5, 11))
        assert compiled.selected_text == expected_range
        sel_style = compiled.get_component_rich_style("text-area--selection")
        assert any(seg.text == "testset" and seg.style and seg.style.bgcolor == sel_style.bgcolor
                   for seg in compiled.render_line(2))
        await pilot.press("ctrl+c")
        assert app.clipboard == expected_range
        await pilot.click(compiled, offset=offset_of(compiled, (5, 11)), shift=True, times=2)
        assert compiled.selection == Selection((0, 0), (5, 11))
        assert app.screen.selections == {}

        # Static text surface: AI chat transcript (#ai-transcript) supports click -> Shift+Click
        # forward, backward, drag, copy (even while editor still holds an older selection), and clear.
        editor.focus()
        assert await pilot.click(editor, offset=offset_of(editor, (1, 0)))
        assert await pilot.click(editor, offset=offset_of(editor, (1, 4)), shift=True)
        assert editor.selected_text == "test"

        app.action_conversations()
        await pilot.pause()
        transcript = app.query_one("#ai-transcript", Static)
        transcript.update(sample.lstrip("\n"))
        await pilot.pause()
        tr_origin = transcript.content_region.offset

        await pilot.click(offset=(tr_origin.x, tr_origin.y))
        assert app.screen.get_selected_text() is None
        await pilot.click(offset=(tr_origin.x + 10, tr_origin.y + 4), shift=True)
        assert app.screen.get_selected_text() == expected_range.lstrip("\n")

        # Ctrl+C copies the newly Shift+Clicked static selection instead of the stale editor selection.
        app.copy_to_clipboard("unchanged")
        await pilot.press("ctrl+c")
        assert app.clipboard == expected_range.lstrip("\n")

        # Subsequent Shift+Click keeps the anchor; backward Shift+Click and Shift+Drag work too.
        await pilot.click(offset=(tr_origin.x + 6, tr_origin.y + 1), shift=True)
        assert app.screen.get_selected_text() == "testestsets\ntestset"
        await pilot.click(offset=(tr_origin.x + 4, tr_origin.y + 2))
        await pilot.click(offset=(tr_origin.x, tr_origin.y), shift=True)
        assert app.screen.get_selected_text() == "testestsets\ntestset\nteste"
        await pilot.mouse_down(offset=(tr_origin.x + 2, tr_origin.y + 1), shift=True)
        await pilot.hover(offset=(tr_origin.x + 6, tr_origin.y + 3))
        await pilot.mouse_up(offset=(tr_origin.x + 6, tr_origin.y + 3), shift=True)
        assert app.screen.get_selected_text() == "est\ntestsdf"

        # Double Shift+Click on Static does not select the whole widget.
        await pilot.click(offset=(tr_origin.x + 6, tr_origin.y + 3), shift=True, times=2)
        assert app.screen.get_selected_text() == "est\ntestsdf"

        # Plain click clears static selection.
        await pilot.click(offset=(tr_origin.x, tr_origin.y))
        assert app.screen.get_selected_text() is None

        # Static text surface: UnifiedDiffRenderer (#unified-diff-content) supports Shift+Click.
        diff_popup = app.query_one("#lineage-diff-popup")
        diff_popup.display = True
        diff_content = diff_popup.query_one("#unified-diff-content", Static)
        diff_content.update("diff --git a/m.sql b/m.sql\n@@ -1,2 +1,2 @@\n-select 1\n+select 2")
        await pilot.pause()
        diff_origin = diff_content.content_region.offset
        await pilot.click(offset=(diff_origin.x, diff_origin.y + 1))
        await pilot.click(offset=(diff_origin.x + 8, diff_origin.y + 3), shift=True)
        assert app.screen.get_selected_text() == "@@ -1,2 +1,2 @@\n-select 1\n+select 2"
        diff_popup.display = False

        # Modal Input (#postgres-host) and modal Static (#postgres-setup-help) both support
        # click -> Shift+Click cleanly without Screen selection leaks.
        await pilot.press("ctrl+o")
        await pilot.pause()
        pg_host = app.screen.query_one("#postgres-host", Input)
        pg_host.value = "db.internal.example.com"
        await pilot.pause()
        in_off = lambda i: (pg_host.gutter.left + i - pg_host.scroll_offset.x, pg_host.gutter.top)
        assert await pilot.click(pg_host, offset=in_off(3))
        assert await pilot.click(pg_host, offset=in_off(11), shift=True)
        assert pg_host.selection == InputSelection(3, 11)
        assert pg_host.selected_text == "internal"
        await pilot.click(pg_host, offset=in_off(11), shift=True, times=2)
        assert pg_host.selection == InputSelection(3, 11)
        assert app.screen.selections == {}

        help_text = app.screen.query_one("#postgres-setup-help", Static)
        help_origin = help_text.content_region.offset
        await pilot.click(offset=(help_origin.x, help_origin.y))
        await pilot.click(offset=(help_origin.x + 10, help_origin.y), shift=True)
        assert app.screen.get_selected_text() == "Queries run"


@async_test
async def test_source_menu_does_not_swallow_editor_or_run_clicks(parquet_source, d1_source):
    session = Session({parquet_source.id: parquet_source, d1_source.id: d1_source})
    app = DataPugApp(session)
    async with app.run_test(size=(80, 24)) as pilot:
        picker = app.query_one("#source-select", Select)
        label = picker.query_one("SelectCurrent #label")
        editor = app.editor
        editor.load_text("SELECT 40 + 2 AS expected_answer")
        await pilot.pause()

        await _click_at(pilot, label.region.offset)
        assert picker.expanded
        menu = picker.query_one("SelectOverlay", OptionList)
        assert menu.region.x == picker.region.x
        assert menu.region.bottom <= picker.region.y  # The footer trigger stays clickable.
        # Click visible SQL outside the list.
        column = editor.text.index("answer")
        await _click_at(pilot, (editor.content_region.x + editor.gutter_width + column, editor.content_region.y))
        assert not picker.expanded
        assert app.focused is editor
        assert editor.cursor_location == (0, column)

        await _click_at(pilot, label.region.offset)
        assert picker.expanded
        run = app.query_one("#run-query", Button)
        await _click_at(pilot, run.region.offset)
        await app.workers.wait_for_complete()
        await pilot.pause()
        results = app.query_one("#results-table", ResultsTable)
        assert not picker.expanded
        assert session.active_id == parquet_source.id
        assert results.raw_rows == ((42,),)
        assert results.has_focus
        await pilot.press("alt+2")

        editor.load_text("SELECT 43")
        await _click_at(pilot, label.region.offset)
        assert picker.expanded
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not picker.expanded
        assert app.focused is results
        assert results.raw_rows == ((43,),)
        await pilot.press("alt+2")
        assert app.focused is editor

        await _click_at(pilot, label.region.offset)
        assert picker.expanded
        await _click_at(pilot, label.region.offset)
        assert not picker.expanded

        await pilot.press("alt+1")
        await _click_at(pilot, app.query_one("#explorer-close").region.center)
        assert not app.query_one("#explorer-slot").display
        await _click_at(pilot, label.region.offset)
        assert picker.expanded
        assert menu.region.x == picker.region.x
        option = next(i for i in range(menu.option_count) if menu.get_option_at_index(i).prompt.plain == d1_source.display)
        x = menu.content_region.x
        y = next(y for y in range(menu.content_region.y, menu.content_region.bottom)
                 if app.screen.get_style_at(x, y).meta.get("option") == option)
        await _click_at(pilot, (x, y))
        assert session.source is d1_source
        assert picker.value == d1_source.id
        assert not picker.expanded

        await _click_at(pilot, label.region.offset)
        await pilot.press("home", "enter")
        assert isinstance(app.screen, AddSourceModal)


@async_test
async def test_interrupted_drag_does_not_block_workspace_clicks(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(110, 35)) as pilot:
        editor = app.editor
        editor.load_text("SELECT 42")
        await pilot.pause()
        text_point = (editor.region.x + editor.gutter.left + editor.gutter_width, editor.region.y + editor.gutter.top)
        await _pointer_event(pilot, events.MouseDown, text_point)
        assert app.mouse_captured is editor

        # The previous drag's button-up never arrived. The next click still opens the picker.
        picker = app.query_one("#source-select", Select)
        await _click_at(pilot, picker.query_one("SelectCurrent #label").region.offset)
        assert picker.expanded
        explorer = app.query_one("#explorer-tabs", TabbedContent)
        await _click_at(pilot, explorer.get_tab("tab-pages").region.center)
        assert explorer.active == "tab-pages"
        assert not picker.expanded

        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        results = app.query_one("#results-table", ResultsTable)
        region = results.content_region
        cell = next((x, y) for y in range(region.y, region.bottom) for x in range(region.x, region.right)
                    if app.screen.get_style_at(x, y).meta.get("row") == 0)
        await _pointer_event(pilot, events.MouseDown, cell)
        assert app.mouse_captured is results

        # Clear the selection and hide the pane while the pointer is still captured.
        await pilot.press("escape", "escape")
        assert not app.query_one("#output-slot").display
        schema = explorer.get_tab("tab-schema")
        await _pointer_event(pilot, events.MouseMove, schema.region.center, button=0)
        assert schema.mouse_hover
        await _click_at(pilot, schema.region.center)
        assert explorer.active == "tab-schema"

        await _pointer_event(pilot, events.MouseDown, text_point)
        selection = editor.selection
        app.post_message(events.AppBlur())
        app.post_message(events.AppFocus())
        await _pointer_event(pilot, events.MouseMove, (text_point[0] + 5, text_point[1]), button=0)
        assert editor.selection == selection  # Refocusing doesn't continue the old drag.


@async_test
async def test_results_drag_bar_operates_on_current_tab_and_preserves_pins(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(120, 45)) as pilot:
        tabs = app.query_one("#result-tabs", TabbedContent)
        app.editor.load_text("SELECT 11 AS n; SELECT 22 AS n")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.click("#results-pin")  # Keep a snapshot of Results 1.
        pinned = tabs.active
        assert tabs.get_tab(pinned).label_text == "Results 3 ◆"
        assert app.query_one("#results-pin", Button).label.plain == "Unpin"
        # Even with both sidebars open, [x] and Close are separate hit targets.
        await pilot.resize_terminal(80, 45)
        app.action_ai()
        await pilot.pause()
        handle = app.query_one("#editor-splitter")
        for control in app.query("#output-controls Button"):
            assert handle.region.contains_region(control.region)
            assert app.screen.get_widget_at(*control.region.offset)[0] is control
        await pilot.press("escape")
        await pilot.resize_terminal(120, 45)
        second = next(tab for tab in tabs.query(Tab) if tab.label_text == "Results 2")
        await pilot.click(second)
        title = app.query_one("#output-controls .pane-title")
        for control in [title, *app.query("#output-controls Button")]:
            assert control.region.height == 1 and control.region.y == handle.region.y
        initial = app.session.pane_sizes["editor"]
        await pilot.click("#results-copy")
        assert app.clipboard == "22"
        await pilot.click("#results-export")
        assert isinstance(app.screen, ExportModal) and app.screen.snapshot.rows == ((22,),)
        await pilot.press("escape")
        assert app.session.pane_sizes["editor"] == initial
        x, y = title.region.x + 1, title.region.y + 2
        await pilot.mouse_down(title, offset=(1, 0))
        await pilot.mouse_up(offset=(x, y))
        assert app.session.pane_sizes["editor"] == initial + 2

        app.editor.load_text("SELECT 33 AS n; SELECT 44 AS n")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert tabs.active == "tab-results"
        assert [tab.label_text for tab in tabs.query(Tab)][:3] == ["Results 1", "Results 2 ◆", "Results 3"]
        await pilot.click(tabs.get_tab(pinned))
        assert tabs.get_pane(pinned).query_one(ResultsTable).raw_rows == ((11,),)
        await pilot.click("#results-pin")
        assert tabs.get_tab(pinned).label_text == "Results 2"
        await pilot.click("#results-close")
        assert [tab.label_text for tab in tabs.query(Tab) if tab.display] == ["Results 1", "Results 2", "SQL", "History", "Problems"]
        await pilot.click(tabs.get_tab("tab-sql"))
        assert not app.query_one("#results-actions").display
        await pilot.click("#output-close")
        assert not handle.display and not app.query_one("#output-slot").display


@async_test
async def test_close_first_result_then_remaining_tabs_and_run_again(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(panes={"sql": False, "history": False})
    app = DataPugApp(session)
    async with app.run_test(size=(100, 36)) as pilot:
        tabs = app.query_one("#result-tabs", TabbedContent)
        app.editor.load_text("SELECT 11 AS n; SELECT 22 AS n")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.click("#results-pin")
        pinned = tabs.active
        await pilot.click(tabs.get_tab("tab-results"))
        await pilot.click("#results-close")
        assert not tabs.get_tab("tab-results").display
        assert tabs.get_pane(tabs.active).query_one(ResultsTable).raw_rows == ((22,),)
        await pilot.press("ctrl+w")
        assert tabs.active == pinned
        assert tabs.get_pane(pinned).query_one(ResultsTable).raw_rows == ((11,),)
        await pilot.press("ctrl+w")
        assert not app.query_one("#output-slot").display and app.editor.has_focus

        app.editor.load_text("SELECT 33 AS n")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert tabs.display and tabs.active == "tab-results"
        assert app.query_one("#results-table", ResultsTable).raw_rows == ((33,),)


@async_test
async def test_escape_clears_result_selection_hides_window_and_next_run_reopens_results(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(100, 36)) as pilot:
        tabs = app.query_one("#result-tabs", TabbedContent)
        app.editor.load_text("SELECT 1 AS n; SELECT 2 AS n")
        app.editor.move_cursor((0, 6))
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        grid = app.query_one("#results-table", ResultsTable)
        grid.focus()
        await pilot.press("ctrl+a", "escape")
        assert not grid.selected_rows and grid.has_focus
        await pilot.press("escape")
        assert not app.query_one("#output-slot").display
        assert app.editor.has_focus and app.editor.cursor_location == (0, 6)

        # Executing a new query automatically pops up the query results.
        app.editor.load_text("SELECT 3 AS n; SELECT 4 AS n")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one("#output-slot").display and tabs.active == "tab-results"
        assert grid.raw_rows == ((3,),)

        # Closing via [x] or switching to SQL tab also pops Results back up on next run.
        await pilot.click("#output-close")
        assert not app.query_one("#output-slot").display
        app.editor.load_text("SELECT 5 AS n")
        await pilot.press("ctrl+enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one("#output-slot").display and tabs.active == "tab-results"
        assert grid.raw_rows == ((5,),)

        app.action_toggle_results()
        await pilot.pause()
        assert not app.pane_visible("results")
        app.editor.load_text("SELECT 6 AS n")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one("#output-slot").display and tabs.active == "tab-results"
        assert grid.raw_rows == ((6,),)


@async_test
async def test_paged_d1_read_navigates_grid_not_editor(d1_source, d1_harness, tmp_path):
    session = Session({d1_source.id: d1_source})
    session.update_settings(default_rows=1)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 45)) as pilot:
        sql = "SELECT id FROM records ORDER BY id LIMIT 2 OFFSET 1"
        app.editor.load_text(sql)
        await pilot.press("ctrl+enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.raw_rows == ((2,),) and app.query_one("#result-prev", Button).disabled
        assert str(app.query_one("#result-page-number", Static).content) == "Page 1"
        app.editor.load_text("DELETE FROM records")
        await pilot.click("#result-next")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert grid.raw_rows == ((3,),) and grid.page_offset == 1
        assert app.query_one("#result-next", Button).disabled
        assert str(app.query_one("#result-page-number", Static).content) == "Page 2"
        grid.action_export()
        assert isinstance(app.screen, ExportModal) and app.screen.snapshot.rows == ((3,),)
        await pilot.pause()
        destination = tmp_path / "full.csv"
        app.screen.query_one("#export-path", Input).value = str(destination)
        assert await pilot.click("#export-full")
        await pilot.pause()
        await pilot.click("#export-save")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert destination.read_text(encoding="utf-8").splitlines() == ["id", "2", "3"]
        assert grid.raw_rows == ((3,),) and grid.page_offset == 1
        grid.focus()
        await pilot.press("ctrl+left")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert grid.raw_rows == ((2,),) and grid.page_offset == 0
        assert [entry.doc for entry in session.history] == [sql]
        assert app.editor.text == "DELETE FROM records"
        assert d1_harness.connection.execute("SELECT count(*) FROM records").fetchone() == (3,)

        # A one-page read hides navigation. A stale Next must not fetch another page or script.
        app.editor.load_text("SELECT id FROM records WHERE id=1")
        await pilot.click("#run-query")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert grid.raw_rows == ((1,),) and not app.query_one("#result-pager").display
        assert app.query_one("#result-prev", Button).disabled and app.query_one("#result-next", Button).disabled
        requests = len(d1_harness.requests)
        grid.focus()
        await pilot.press("ctrl+left", "ctrl+right")
        assert len(d1_harness.requests) == requests and grid.raw_rows == ((1,),)
        assert grid.page_offset == 0 and str(app.query_one("#result-page-number", Static).content) == "Page 1"

        # The existing read-only shortcut stays read-only, even for a write.
        app.editor.load_text("DELETE FROM records")
        await pilot.press("shift+f5")
        await app.workers.wait_for_complete()
        assert app._main_outcome.error and not app.query_one("#result-pager").display
        assert d1_harness.connection.execute("SELECT count(*) FROM records").fetchone() == (3,)


@async_test
async def test_zero_row_summary_appears_only_in_results(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(140, 45)) as pilot:
        status = app.query_one("#results-status", Static)
        assert "Run SQL" in status.render_line(0).text and not app.session.history
        assert not app.query_one("#results-export").is_on_screen
        app.editor.load_text("SELECT id FROM data WHERE false")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        summary = str(status.content)
        assert "0 rows" in summary and " ms" in summary
        assert app.query_one("#results-table", ResultsTable).raw_columns == ("id",)
        assert app.query_one("#results-export").is_on_screen and not app.query_one("#results-copy").is_on_screen
        footer = str(app.query_one("#status", Static).content)
        assert "0 rows" not in footer and " ms" not in footer
        assert "running" not in footer.lower()


@async_test
async def test_sql_function_save_and_preview(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        app.action_query_to_fn()
        await pilot.pause()
        form = app.function_editor
        form.query_one("#fn-name", Input).value = "rows_above"
        form.query_one("#fn-params", Input).value = "min_id"
        form.query_one("#fn-args", Input).value = "1"
        form.query_one("#fn-body", TextArea).load_text("SELECT id, label FROM data WHERE id > @min_id ORDER BY id")
        form.query_one("#fn-body", TextArea).focus()
        await pilot.pause()
        await pilot.press("ctrl+r")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert session.functions_for(parquet_source.id)["rows_above"].params == ("min_id",)
        assert form.preview_grid.row_count == 2
        assert [[str(cell) for cell in form.preview_grid.get_row_at(row)] for row in range(2)] == [
            ["2", "beta"], ["3", "NULL"],
        ]
        assert not session.history


@async_test
async def test_function_draft_survives_partial_header_teardown(parquet_source, monkeypatch):
    sources = {parquet_source.id: parquet_source}
    app = DataPugApp(Session(sources))
    close_all = app._close_all

    async def close_header_first():
        # Force a late draft flush after the title disappears but before the explorer does.
        try:
            await app.query_one("#page-title").remove()
            app.function_editor.flush_draft()
        finally:
            await close_all()

    async with app.run_test(size=(140, 45)) as pilot:
        app.action_query_to_fn()
        await pilot.pause()
        app.function_editor.query_one("#fn-name", Input).value = "unfinished"
        app.function_editor.query_one("#fn-body", TextArea).load_text("SELECT id FROM data")
        monkeypatch.setattr(app, "_close_all", close_header_first)

    restored = Session(sources)
    draft = restored.workspace["function_draft"]
    assert draft["name"] == "unfinished" and draft["body"] == "SELECT id FROM data"
    assert "unfinished" not in restored.fns and not restored.history


@async_test
async def test_postgres_form_remember_and_cancel_are_local(credential_backend):
    from textual.widgets import Checkbox

    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(130, 42)) as pilot:
        app.action_add_source()
        await pilot.pause()
        modal = app.screen
        assert modal.query_one("#source-backend", Select).value == "postgres"
        assert not modal.query_one("#d1-fields").display
        assert not list(modal.query("#backend-fields"))
        password = modal.query_one("#postgres-password", Input)
        assert password.password
        password.value = "session-only-secret"
        remember = modal.query_one("#remember-credentials", Checkbox)
        assert remember.value
        remember.value = False
        await pilot.pause()
        assert modal._fields()[-1] == "session"
        await pilot.press("escape")
        await pilot.pause()
        assert not credential_backend.values
        assert not session.postgres_profiles
        assert not session.source_connected()


@async_test
async def test_parquet_test_cancel_saves_nothing(parquet_source):
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(130, 42)) as pilot:
        await pilot.press("ctrl+o")
        modal = app.screen
        assert isinstance(modal, AddSourceModal)
        modal.query_one("#source-backend", Select).value = "parquet"
        modal.query_one("#parquet-path", Input).value = parquet_source.connection_key
        await pilot.pause()
        assert await pilot.click("#test")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert modal._built is not None
        assert str(modal.query_one("#add-source-message", Static).content).endswith(" · data")
        assert not session.postgres_profiles
        assert list(session.sources) == ["postgres"]
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is not modal
        assert list(session.sources) == ["postgres"]
        assert not session.source_connected()


@async_test
async def test_parquet_test_then_add_transfers_connection(parquet_source):
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(130, 42)) as pilot:
        await pilot.press("ctrl+o")
        modal = app.screen
        modal.query_one("#source-backend", Select).value = "parquet"
        modal.query_one("#parquet-path", Input).value = parquet_source.connection_key
        await pilot.pause()
        assert await pilot.click("#test")
        await app.workers.wait_for_complete()
        await pilot.pause()
        tested = modal._built[1]
        assert await pilot.click("#add")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert session.source is tested
        assert session.source_connected()
        assert session.source.dialect == "duckdb"
        assert app.editor.text == ""
        assert not session.history
        assert session.saved_source_profile(tested.id)["kind"] == "parquet"
        app.editor.load_text("SELECT label FROM data WHERE id = 2")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one("#results-table", ResultsTable).raw_rows == (("beta",),)


@async_test
async def test_saved_parquet_startup_reconnect_preserves_draft(parquet_source):
    previous = Session({parquet_source.id: parquet_source})
    draft = "SELECT id, label FROM data WHERE id > 1 ORDER BY id;"
    previous.update_settings(source=parquet_source.id)
    previous.save_workspace(document=draft, source=previous.source_key(), dialect="duckdb", cursor=[0, 7])
    session = Session()
    assert not session.source_connected()
    assert session.saved_source_profile(session.active_id)["kind"] == "parquet"
    app = DataPugApp(session)
    async with app.run_test(size=(130, 42)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert session.source_connected()
        assert session.source.connection_key == parquet_source.connection_key
        assert app.editor.text == draft
        assert app.editor.cursor_location == (0, 7)
        assert not session.history
        assert app._main_outcome is None
        assert app.query_one("#results-table", DataTable).row_count == 0


@async_test
async def test_source_form_full_string_typing_and_control_focus(credential_backend):
    from textual.widgets import Checkbox

    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(140, 60)) as pilot:
        await pilot.press("ctrl+o")
        await pilot.pause()
        modal = app.screen
        for name, value in (("postgres-host", "db.example.test"),
                            ("postgres-database", "analytics"),
                            ("postgres-user", "readonly"),
                            ("postgres-password", "session-only-secret"),
                            ("display-name", "Primary database")):
            field = modal.query_one(f"#{name}", Input)
            field.value = ""
            field.focus()
            await pilot.pause()
            await pilot.press(*value)
            assert field.value == value
            assert modal.focused is field
        host = modal.query_one("#postgres-host", Input)
        host.focus()
        await pilot.press("tab")
        assert modal.focused is modal.query_one("#postgres-port", Input)
        sslmode = modal.query_one("#postgres-sslmode", Select)
        sslmode.focus()
        await pilot.press("enter", "down", "enter")
        await pilot.pause()
        assert sslmode.value == "require"
        assert modal.focused is sslmode
        remember = modal.query_one("#remember-credentials", Checkbox)
        remember.focus()
        await pilot.press("space")
        assert not remember.value
        assert modal.focused is remember
        backend = modal.query_one("#source-backend", Select)
        backend.focus()
        await pilot.press("enter", "end", "enter")
        await pilot.pause()
        assert backend.value == "d1"
        assert modal.focused is backend
        token = modal.query_one("#d1-token", Input)
        token.focus()
        await pilot.press(*"session-token-only")
        assert token.value == "session-token-only"
        assert modal.focused is token
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is not modal
        assert token.value == ""
        assert not credential_backend.values
        assert not session.source_connected()


@async_test
async def test_source_edit_cancels_inflight_builder_and_restores_field(parquet_source, monkeypatch):
    from threading import Event
    from datapug.tui import connection

    session = Session()
    app = DataPugApp(session)
    started, unblock, released = Event(), Event(), Event()
    build, release = session.build_parquet_source, connection.release_source
    built = []

    def delayed_build(*args):
        started.set()
        if not unblock.wait(10):
            raise RuntimeError("Test builder was not released")
        source = build(*args)
        built.append(source)
        return source

    def capture_release(source):
        release(source)
        released.set()

    monkeypatch.setattr(session, "build_parquet_source", delayed_build)
    monkeypatch.setattr(connection, "release_source", capture_release)
    async with app.run_test(size=(140, 48)) as pilot:
        app.action_add_source()
        await pilot.pause()
        modal = app.screen
        modal.query_one("#source-backend", Select).value = "parquet"
        field = modal.query_one("#parquet-path", Input)
        field.value = parquet_source.connection_key
        await pilot.pause()
        await pilot.click(field)
        original, selection = field.value, field.selection
        modal.action_test()
        try:
            assert await asyncio.to_thread(started.wait, 5)
            field.value += ".changed"
            await pilot.pause()
            assert not modal._busy
            assert modal.focused is field
            assert field.selection == selection
            await pilot.press(*"-still-editing")
            start, end = sorted(selection)
            assert field.value == original[:start] + "-still-editing" + original[end:] + ".changed"
        finally:
            unblock.set()
        assert await asyncio.to_thread(released.wait, 5)
        assert built[0].con is None
        assert modal._built is None
        assert not session.source_connected()
        await pilot.press("escape")


@async_test
async def test_new_query_shortcut_preserves_query_function_and_chat_drafts():
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(150, 55)) as pilot:
        app.editor.load_text("SELECT current_date")
        first_id = app._document_identity
        await pilot.press("ctrl+n")
        await pilot.pause()
        second_id = app._document_identity
        assert second_id != first_id
        assert app.editor.text == ""
        assert app.screen.focused is app.editor
        assert next(page for page in session.workspace["pages"] if page["id"] == first_id)["document"] == "SELECT current_date"
        app.action_add_source()
        await pilot.pause()
        modal = app.screen
        await pilot.press("ctrl+n")
        assert app.screen is modal
        assert app._document_identity == second_id
        await pilot.press("escape")
        await pilot.pause()
        app.editor.load_text("SELECT current_time")
        app.action_ai()
        await pilot.pause()
        composer = app.ai_panel.query_one("#ai-input", TextArea)
        composer.load_text("Keep this unsent question")
        composer.focus()
        chat = app.ai_panel.chat
        await pilot.press("ctrl+n")
        assert app.ai_panel.chat is not chat and app.editor.text == "SELECT current_time"
        assert app._document_identity == second_id
        await pilot.press("escape", "ctrl+n")
        await pilot.pause()
        assert app.editor.text == ""
        assert any(chat.input == "Keep this unsent question" for chat in app.ai_chats.chats.values())
        app.action_query_to_fn()
        await pilot.pause()
        app.function_editor.query_one("#fn-name", Input).value = "unsaved_function"
        app.function_editor.query_one("#fn-body", TextArea).load_text("SELECT 42")
        app.function_editor.query_one("#fn-name", Input).focus()
        await pilot.press("ctrl+n")
        await pilot.pause()
        assert not app.function_mode
        assert app.editor.text == ""
        assert session.workspace["function_draft"]["name"] == "unsaved_function"
        assert session.workspace["function_draft"]["body"] == "SELECT 42"
        assert not session.history


@async_test
async def test_bound_button_hover_displays_real_shortcuts():
    from textual.widgets import Button, Tooltip

    app = DataPugApp(Session())
    app.TOOLTIP_DELAY = 0.01
    async with app.run_test(size=(160, 60), tooltips=True) as pilot:
        await pilot.pause()
        await pilot.hover("#open-find")
        await pilot.pause(0.1)
        tooltip = app.screen.query_one(Tooltip)
        assert tooltip.display
        assert "Ctrl+F" in str(tooltip.content)
        app.action_query_to_fn()
        await pilot.pause()
        await pilot.hover("#fn-preview")
        await pilot.pause(0.1)
        assert tooltip.display
        assert "Ctrl+R" in str(tooltip.content)
        assert "F5" in str(tooltip.content)
        app.action_ai()
        await pilot.pause()
        await pilot.hover("#ai-send")
        await pilot.pause(0.1)
        assert tooltip.display
        assert "Ctrl+Enter" in str(tooltip.content)
        assert app.query_one("#ai-cancel", Button).tooltip is None
        app.action_add_source()
        await pilot.pause()
        cancel = app.screen.query_one("#cancel", Button)
        cancel.scroll_visible(immediate=True)
        await pilot.pause()
        await pilot.hover(cancel)
        await pilot.pause(0.1)
        tooltip = app.screen.query_one(Tooltip)
        assert tooltip.display
        assert "Escape" in str(tooltip.content)
        await pilot.press("escape")
