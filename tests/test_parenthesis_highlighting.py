"""Parenthesis pairs follow SQL tokens and survive real editor selection and reflow."""
import asyncio

import pytest
from textual.widgets.text_area import Selection

from datapug.tui.app import DataPugApp
from datapug.tui.query_editor import QueryTextArea
from datapug.tui.session import Session


def _location(editor, offset):
    return editor._doc().get_location_from_index(offset)


def _pair(editor, offset, anchor=None):
    end = _location(editor, offset)
    editor.selection = Selection.cursor(end) if anchor is None else Selection(_location(editor, anchor), end)
    return editor._selected_parentheses()


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite"])
def test_nested_pairs_from_either_side_and_single_character_selections(dialect):
    sql = "SELECT (\r\n\t注文 + (2 * 3)\r\n)"
    editor = QueryTextArea(sql, dialect=dialect)
    outer = (sql.index("("), sql.rindex(")"))
    inner = (sql.index("(2"), sql.index(")"))
    for opening, closing in (outer, inner):
        expected = (_location(editor, opening), _location(editor, closing))
        for offset in (opening, opening + 1, closing, closing + 1):
            assert _pair(editor, offset) == expected
        for offset in (opening, closing):
            assert _pair(editor, offset + 1, offset) == expected
            assert _pair(editor, offset, offset + 1) == expected
    assert _pair(editor, 0) is None
    assert _pair(editor, inner[0] + 2) is None
    assert _pair(editor, inner[0] + 2, inner[0]) is None
    assert _pair(editor, outer[1] + 1, outer[0]) is None


def test_caret_on_adjacent_parenthesis_takes_precedence_and_unmatched_stays_unmarked():
    editor = QueryTextArea("SELECT ((1))")
    assert _pair(editor, 8) == ((0, 8), (0, 10))
    assert _pair(editor, 11) == ((0, 7), (0, 11))
    # A one-character selection is unambiguous even next to another parenthesis.
    assert _pair(editor, 8, 7) == ((0, 7), (0, 11))
    assert _pair(editor, 11, 10) == ((0, 8), (0, 10))
    editor.load_text("SELECT ((1)")
    assert _pair(editor, 7) is None
    assert _pair(editor, 8) == ((0, 8), (0, 10))
    editor.load_text("SELECT (1)(")
    assert _pair(editor, 10) is None
    editor.load_text("SELECT )")
    assert _pair(editor, 7) is None
    editor.load_text("")
    assert _pair(editor, 0) is None


@pytest.mark.parametrize("dialect, opaque", [
    ("postgres", "'it''s ) ('"),
    ("postgres", r"E'escaped \' ) ('"),
    ("postgres", '"quoted ) ("'),
    ("postgres", "$body$ ) ( $body$"),
    ("postgres", "/* ( /* ) */ ) */"),
    ("postgres", "-- ) (\r\n"),
    ("duckdb", "'it''s ) ('"),
    ("duckdb", r"E'escaped \' ) ('"),
    ("duckdb", "$$ ) ( $$"),
    ("duckdb", "/* ( /* ) */ ) */"),
    ("sqlite", "'it''s ) ('"),
    ("sqlite", '"quoted ) ("'),
    ("sqlite", "`quoted ) (`"),
    ("sqlite", "[quoted ) (]"),
    ("sqlite", "/* ) ( */"),
    ("sqlite", "-- ) (\n"),
])
def test_strings_identifiers_and_comments_do_not_contribute_pairs(dialect, opaque):
    prefix = "SELECT (1 + "
    sql = prefix + opaque + ")"
    editor = QueryTextArea(sql, dialect=dialect)
    expected = ((0, 7), _location(editor, len(sql) - 1))
    assert _pair(editor, 7) == expected
    assert _pair(editor, len(sql)) == expected
    for offset, char in enumerate(opaque, len(prefix)):
        if char in "()":
            assert _pair(editor, offset) is None
            assert _pair(editor, offset + 1, offset) is None


@pytest.mark.parametrize("dialect, unfinished", [
    ("postgres", "'unterminated ( )"),
    ("postgres", r"E'escaped \' ( )"),
    ("postgres", '"unterminated ( )'),
    ("postgres", "$body$ unterminated ( )"),
    ("postgres", "/* outer /* inner */ ( )"),
    ("duckdb", "$$ unterminated ( )"),
    ("duckdb", "/* outer /* inner */ ( )"),
    ("sqlite", "'unterminated ( )"),
    ("sqlite", "`unterminated ( )"),
    ("sqlite", "[unterminated ( )"),
])
def test_unfinished_opaque_regions_preserve_earlier_pairs(dialect, unfinished):
    prefix = "SELECT (1); SELECT ("
    editor = QueryTextArea(prefix + unfinished, dialect=dialect)
    assert _pair(editor, 7) == ((0, 7), (0, 9))
    assert _pair(editor, len(prefix) - 1) is None
    for offset, char in enumerate(unfinished, len(prefix)):
        if char in "()":
            assert _pair(editor, offset) is None


def test_dialect_and_document_format_changes_revoke_old_pairs():
    editor = QueryTextArea("SELECT [()]")
    assert _pair(editor, 8) == ((0, 8), (0, 9))
    editor.dialect = "sqlite"
    assert _pair(editor, 8) is None
    editor.dialect = "duckdb"
    assert _pair(editor, 8) == ((0, 8), (0, 9))
    editor.file_format = "yaml"
    assert _pair(editor, 8) is None
    editor.file_format = "sql"
    editor.match_cursor_bracket = False
    assert _pair(editor, 8) is None
    editor.match_cursor_bracket = True
    assert _pair(editor, 8) == ((0, 8), (0, 9))


def _rendered_style(editor, location):
    point = editor.wrapped_document.location_to_offset(location) - editor.scroll_offset
    column = editor.gutter_width + point.x
    strip = editor.render_line(point.y).crop(column, column + 1)
    assert strip.text == editor.document[location[0]][location[1]]
    return next(iter(strip)).style


@pytest.mark.parametrize("soft_wrap", [False, True])
@pytest.mark.parametrize("theme", ["datapug-dark", "textual-light"])
def test_mouse_and_keyboard_highlight_only_selected_pair_through_folds(parquet_source, soft_wrap, theme):
    async def run():
        session = Session({parquet_source.id: parquet_source})
        session.update_settings(intellisense=False)
        app = DataPugApp(session)
        async with app.run_test(size=(120, 42)) as pilot:
            app.theme = theme
            editor = app.editor
            editor.soft_wrap = soft_wrap
            editor.load_text("WITH q AS (\r\n\tSELECT 注文, (1 + 2) AS id\r\n) -- q\r\nSELECT * FROM q;")
            editor.focus()
            await pilot.pause()
            outer = ((0, 10), (2, 0))
            inner = ((1, 12), (1, 18))

            def marked(pair, expected=True):
                for location in pair:
                    style = _rendered_style(editor, location)
                    assert bool(style.bold and style.underline) == expected

            point = editor.wrapped_document.location_to_offset(outer[0]) - editor.scroll_offset
            assert await pilot.click(editor, offset=(editor.gutter.left + editor.gutter_width + point.x,
                                                      editor.gutter.top + point.y))
            assert editor.cursor_location == outer[0]
            marked((outer[1],))
            marked(inner, False)
            await pilot.press("right")
            marked(outer)
            await pilot.press("shift+f7")
            assert editor.virtual_size.height == 3
            marked(outer)
            await pilot.press("shift+f7")
            editor.move_cursor(inner[0])
            await pilot.press("shift+right")
            assert editor.selected_text == "("
            marked(inner)
            marked(outer, False)
            await pilot.press("shift+right")
            assert editor.selected_text == "(1"
            marked(inner, False)
            # Reverse selection of a closing parenthesis must choose the same pair.
            editor.move_cursor((1, inner[1][1] + 1))
            await pilot.press("shift+left")
            assert editor.selected_text == ")"
            marked((inner[0],))
            assert editor.text.startswith("WITH q AS (\r\n")
            assert not session.history

    asyncio.run(run())


def test_highlight_reflows_and_updates_after_edit_undo_redo_and_load(parquet_source):
    async def run():
        session = Session({parquet_source.id: parquet_source})
        session.update_settings(intellisense=False)
        app = DataPugApp(session)
        async with app.run_test(size=(100, 38)) as pilot:
            editor = app.editor
            sql = "SELECT (" + "1 + " * 24 + "2)"
            editor.load_text(sql)
            editor.focus()
            editor.move_cursor((0, 8))
            await pilot.pause()
            closing = (0, len(sql) - 1)
            assert editor.wrapped_document.location_to_offset(closing).y > 0
            assert _rendered_style(editor, closing).underline
            await pilot.resize_terminal(90, 38)
            assert _rendered_style(editor, closing).underline
            editor.history.checkpoint()
            editor.replace(" ", closing, (0, len(sql)))
            editor.history.checkpoint()
            await pilot.pause()
            assert not _rendered_style(editor, (0, 7)).underline
            editor.undo()
            await pilot.pause()
            assert editor.text == sql and _rendered_style(editor, closing).underline
            editor.redo()
            await pilot.pause()
            assert not _rendered_style(editor, (0, 7)).underline
            editor.load_text("SELECT (3)")
            editor.move_cursor((0, 8))
            await pilot.pause()
            assert _rendered_style(editor, (0, 9)).underline
            editor.load_text("SELECT '()'")
            editor.move_cursor((0, 8))
            await pilot.pause()
            assert not _rendered_style(editor, (0, 9)).underline

    asyncio.run(run())
