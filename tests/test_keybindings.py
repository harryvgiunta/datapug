"""Scoped keybindings, Restore Defaults, and non-clobbering IntelliSense key remaps."""
from __future__ import annotations

from textual.widgets import Button, OptionList

from datapug.keybindings import DEFAULT_COMPLETION_KEYS, KEYBINDING_SCOPES
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import CompletionKeyScreen, SettingsScreen, binding_rows
from tests.test_native_tui import async_test


def test_binding_rows_organize_scopes_and_restore_defaults():
    rows = binding_rows(DEFAULT_COMPLETION_KEYS, {})
    assert rows[0].action == "restore-default-keys"
    scopes = [row.value for row in rows if row.action == "section"]
    assert scopes == [scope for scope, _ in KEYBINDING_SCOPES]
    values = {row.value for row in rows if row.action == "edit-key"}
    assert {"completion_accept", "complete_local", "lineage_fit", "page_details_close", "app_new_query"} <= values


@async_test
async def test_right_arrow_accept_keeps_right_arrow_navigation_when_popup_closed(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 48)) as pilot:
        # Remap completion_accept to right arrow via Settings → Keybindings.
        await pilot.press("ctrl+comma")
        settings = app.screen
        assert isinstance(settings, SettingsScreen)
        sidebar = settings.query_one("#settings-sidebar", OptionList)
        sidebar.highlighted = sidebar.get_option_index("keys")
        await pilot.press("right")
        menu = settings.query_one("#settings-menu", OptionList)
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == "completion_accept")
        await pilot.press("enter", "right")
        capture = app.screen
        assert isinstance(capture, CompletionKeyScreen)
        assert not capture.query_one("#completion-key-save", Button).disabled
        assert await pilot.click("#completion-key-save")
        await pilot.press("escape", "escape")
        assert session.completion_keys["completion_accept"] == "right"

        # With popup closed, Right Arrow still moves the editor cursor normally!
        app.editor.load_text("SELECT 123")
        app.palette.page_restored(app.editor)
        app.editor.move_cursor((0, 0))
        app.editor.focus()
        await pilot.pause(0.05)
        assert not app.palette.suggestions_visible
        await pilot.press("right", "right", "right")
        assert app.editor.cursor_location == (0, 3)
        assert app.editor.text == "SELECT 123"

        # With popup open, Right Arrow accepts the highlighted suggestion.
        app.editor.load_text("SELECT * FROM da")
        app.editor.move_cursor((0, len("SELECT * FROM da")))
        await pilot.press("ctrl+space")
        assert app.palette.suggestions_visible
        app.palette.highlighted = next(
            i for i, entry in enumerate(app.palette.view.entries) if entry.kind == "table" and entry.label == "data"
        )
        await pilot.press("right")
        assert app.editor.text.startswith("SELECT * FROM data AS ")
        # And right after accepting (popup closed), Right Arrow navigates again!
        before_col = app.editor.cursor_location[1]
        app.editor.move_cursor((0, 0))
        await pilot.press("right")
        assert app.editor.cursor_location == (0, 1) and before_col > 1


@async_test
async def test_scoped_keybinding_customization_and_restore_defaults(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 48)) as pilot:
        await pilot.press("ctrl+comma")
        settings = app.screen
        assert isinstance(settings, SettingsScreen)
        sidebar = settings.query_one("#settings-sidebar", OptionList)
        sidebar.highlighted = sidebar.get_option_index("keys")
        await pilot.press("right")
        menu = settings.query_one("#settings-menu", OptionList)

        # Customize an IntelliSense-open key and a Lineage key.
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == "completion_accept")
        await pilot.press("enter", "right", "enter")
        assert app.screen is settings
        assert session.completion_keys["completion_accept"] == "right"

        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == "lineage_fit")
        await pilot.press("enter", "z", "enter")
        assert app.screen is settings
        assert session.keybindings["lineage_fit"] == "z"

        # Restore Defaults resets both completion_keys and scoped keybindings.
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.action == "restore-default-keys")
        await pilot.press("enter")
        await pilot.pause()
        assert session.completion_keys == DEFAULT_COMPLETION_KEYS
        assert session.keybindings == {}

    restored = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    assert restored.completion_keys == DEFAULT_COMPLETION_KEYS
    assert restored.keybindings == {}
