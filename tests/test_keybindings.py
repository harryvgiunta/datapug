"""Scoped keybindings, Restore Defaults, and non-clobbering IntelliSense key remaps."""
from __future__ import annotations

from textual.widgets import Button, OptionList, Static

from datapug.keybindings import DEFAULT_COMPLETION_KEYS, KEYBINDING_SCOPES
from datapug.tui.app import DataPugApp
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from datapug.tui.settings import CompletionKeyScreen, SettingsScreen, binding_rows
from tests.test_native_tui import async_test


async def open_keybindings(app, pilot):
    await pilot.press("ctrl+comma")
    settings = app.screen
    assert isinstance(settings, SettingsScreen)
    sidebar = settings.query_one("#settings-sidebar", OptionList)
    sidebar.highlighted = sidebar.get_option_index("keys")
    await pilot.press("right")
    return settings, settings.query_one("#settings-menu", OptionList)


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
        settings, menu = await open_keybindings(app, pilot)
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
async def test_results_shortcuts_respect_app_priority_and_live_remaps(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    session.update_settings(default_rows=1)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 48)) as pilot:
        settings, menu = await open_keybindings(app, pilot)

        async def record(action, key, *, conflict=None):
            menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == action)
            await pilot.press("enter", key)
            capture = app.screen
            assert isinstance(capture, CompletionKeyScreen)
            save = capture.query_one("#completion-key-save", Button)
            if conflict:
                assert save.disabled
                assert conflict in str(capture.query_one("#completion-key-error", Static).content)
                await pilot.press("escape")
            else:
                assert not save.disabled
                await pilot.press("enter")
            assert app.screen is settings and menu.has_focus

        for key, command in (("f5", "Run"), ("ctrl+enter", "Run SQL"), ("f8", "Cancel query"),
                             ("ctrl+f", "Find / Replace"), ("f6", "SQL preview"), ("ctrl+n", "New query")):
            await record("results_next_page", key, conflict=command)
        assert not session.keybindings

        # Shared defaults delegate to the same action in the focused widget.
        await record("results_find_buffer", "ctrl+f")
        await record("editor_find_sql", "ctrl+f")
        await record("ai_send", "ctrl+enter")
        await record("results_next_page", "ctrl+g")
        for action in ("editor_run_default", "editor_cancel_operation", "editor_find_sql", "app_new_query"):
            await record(action, "ctrl+g", conflict="Next page")
        await record("editor_run_default", "f11")
        await record("results_next_page", "f11", conflict="Run")
        await record("results_next_page", "f5")  # Run has released F5.
        await record("results_prev_page", "alt+j")  # Priority, but only on QueryTextArea.
        await pilot.press("escape", "escape")

        sql = "SELECT id FROM data ORDER BY id"
        app.editor.load_text(sql)
        await pilot.press("f11")
        await app.workers.wait_for_complete()
        await pilot.pause()
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.raw_rows == ((1,),)
        app.editor.load_text("SELECT 99")
        grid.focus()
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert grid.raw_rows == ((2,),) and grid.page_offset == 1
        assert [entry.doc for entry in session.history] == [sql]
        grid.focus()
        await pilot.press("alt+j")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert grid.raw_rows == ((1,),) and grid.page_offset == 0
        grid.focus()
        await pilot.press("ctrl+f")
        assert app.screen.query_one("#buffer-query").has_focus
        await pilot.press("escape", "f11")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert grid.raw_rows == ((99,),)

    assert Session(data_dir=tmp_path).keybindings == {
        "editor_run_default": "f11", "results_next_page": "f5", "results_prev_page": "alt+j",
    }


@async_test
async def test_scoped_keybinding_customization_and_restore_defaults(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 48)) as pilot:
        settings, menu = await open_keybindings(app, pilot)

        # Customize an IntelliSense-open key and a Lineage key.
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == "completion_accept")
        await pilot.press("enter", "right", "enter")
        assert app.screen is settings
        assert session.completion_keys["completion_accept"] == "right"

        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == "lineage_fit")
        await pilot.press("enter", "v", "enter")  # Z belongs to Focus node / back.
        assert app.screen is settings
        assert session.keybindings["lineage_fit"] == "v"

        # Restore Defaults resets both completion_keys and scoped keybindings.
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.action == "restore-default-keys")
        await pilot.press("enter")
        await pilot.pause()
        assert session.completion_keys == DEFAULT_COMPLETION_KEYS
        assert session.keybindings == {}

    restored = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    assert restored.completion_keys == DEFAULT_COMPLETION_KEYS
    assert restored.keybindings == {}
