"""Readability of diagnostic spans after Textual applies cursor, selection and theme styles."""
import asyncio

from textual.app import App, ComposeResult
from textual.widgets import OptionList
from textual.widgets.text_area import Selection

from datapug_dbt.dbt_analysis import Diagnostic
from datapug.themes import CUSTOM_THEMES, DATAPUG_DARK
from datapug.tui.app import DataPugApp
from datapug.tui.query_editor import QueryTextArea
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen


class Editor(App):
    def compose(self) -> ComposeResult:
        yield QueryTextArea("select 1;\r\nselect missing as id\r\nfrom data;\r\n", show_line_numbers=True)


def cell(editor, row, column):
    x, y = editor.wrapped_document.location_to_offset((row, column)) - editor.scroll_offset
    strip = editor.render_line(y)
    return next(iter(strip.crop(editor.gutter_width + x, editor.gutter_width + x + 1)))


def contrast(style):
    def luminance(color):
        components = (channel / 255 for channel in color.get_truecolor())
        linear = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in components)
        return sum(weight * value for weight, value in zip((0.2126, 0.7152, 0.0722), linear))

    dark, light = sorted((luminance(style.color), luminance(style.bgcolor)))
    return (light + 0.05) / (dark + 0.05)


def test_exact_and_statement_highlights_follow_the_theme_and_remain_legible():
    async def scenario():
        app = Editor()
        for custom in CUSTOM_THEMES:
            app.register_theme(custom)
        async with app.run_test(size=(76, 14)) as pilot:
            editor = app.query_one(QueryTextArea)
            editor.focus()
            start = editor.text.index("missing")
            backgrounds = set()
            palettes = ("nord", "textual-light", "cozy-pastel", DATAPUG_DARK.name)
            for theme in palettes:
                app.theme = theme
                editor.move_cursor((0, 0))
                editor.mark_run_error(start, start + 7, exact=True)
                await pilot.pause()
                marked = cell(editor, 1, 8)
                assert marked.text == "i" and marked.style.underline
                assert contrast(marked.style) >= 4.5
                assert marked.style.bgcolor != cell(editor, 1, 6).style.bgcolor
                backgrounds.add(marked.style.bgcolor)
                for selection in (Selection.cursor((1, 0)), Selection((1, 7), (1, 14))):
                    editor.selection = selection
                    await pilot.pause()
                    marked = cell(editor, 1, 8)
                    assert marked.style.underline and contrast(marked.style) >= 4.5
                editor.move_cursor((0, 0))
                editor.mark_run_error(start, start + 7, exact=False)
                await pilot.pause()
                region = cell(editor, 1, 8)
                assert region.text == "i" and not region.style.underline
                assert region.style.bgcolor != cell(editor, 1, 6).style.bgcolor
                assert contrast(region.style) >= 4.5
            assert len(backgrounds) == len(palettes)  # An existing diagnostic must repaint.

    asyncio.run(scenario())


def test_workbench_theme_repaints_an_open_draft_and_keeps_the_saved_choice(tmp_path):
    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path))
        async with app.run_test(size=(120, 40)) as pilot:
            assert app.theme == DATAPUG_DARK.name
            editor = app.editor
            draft = "SELECT 'web' AS channel;\n"
            editor.load_text(draft)
            editor.move_cursor((1, 0))
            await pilot.pause()
            def ink(column):
                return tuple(cell(editor, 0, column).style.color.get_truecolor())
            # Compare the painted cells, including any TextArea cursor-line override.
            desktop_ink = (ink(2), ink(9))
            assert desktop_ink == ((181, 220, 229), (230, 196, 156))

            await app.push_screen(SettingsScreen(app, menu="theme"))
            await pilot.pause()
            picker = app.screen
            choices = picker.query_one("#settings-menu", OptionList)
            choices.highlighted = next(i for i, row in enumerate(picker.rows) if row.value == "cozy-pastel")
            choices.focus()
            await pilot.press("enter", "escape", "escape")
            await pilot.pause()
            assert app.theme == "cozy-pastel" and editor.text == draft
            assert (ink(2), ink(9)) != desktop_ink
            assert app.update_settings(theme=DATAPUG_DARK.name)
            await pilot.pause()
            assert (ink(2), ink(9)) == desktop_ink
            assert app.update_settings(theme="nord")
        reopened = DataPugApp(Session(data_dir=tmp_path))
        assert reopened.theme == "nord"

    asyncio.run(scenario())


def test_offline_diagnostic_can_mark_end_of_a_blank_line_without_blame_on_previous_text():
    async def scenario():
        app = Editor()
        async with app.run_test(size=(76, 14)) as pilot:
            editor = app.query_one(QueryTextArea)
            end = len(editor.text)
            editor.set_dbt_feedback((Diagnostic(end, end, "Incomplete YAML", "YAML"),))
            await pilot.pause()
            assert cell(editor, 3, 0).text == "▏" and cell(editor, 3, 0).style.underline
            assert not cell(editor, 2, 9).style.underline
            assert editor.text.endswith("data;\r\n")

    asyncio.run(scenario())
