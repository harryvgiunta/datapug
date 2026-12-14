"""User gestures crossing the boundaries between saved drafts, tools and live SQL."""
import asyncio
from threading import Event

import pytest
from textual.widgets import Button, DataTable, Input, OptionList, Select, Static, TabbedContent, TextArea

from datapug.engine import close_source
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import CompletionKeyScreen, SettingsScreen
from tests.test_native_tui import async_test


async def command(app, pilot, name):
    """Accept the named action from the editor, preserving the surrounding draft."""
    app.editor.focus()
    await pilot.press("backslash", *name.split()[0], "ctrl+space")
    menu = app.palette
    assert menu.suggestions_visible
    menu.highlighted = next(i for i, option in enumerate(menu.options)
                            if option.prompt.plain.split("  ", 1)[0].casefold() == name.casefold())
    await pilot.press(app.session.completion_keys["completion_accept"])


@async_test
async def test_history_recall_opens_a_draft_without_replaying_write(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    parquet_source.con.execute("CREATE TEMP TABLE recalled (value INTEGER)")
    statement = "INSERT INTO recalled VALUES (17)"
    app = DataPugApp(session)
    async with app.run_test(size=(150, 46)) as pilot:
        app.editor.load_text(statement)
        await pilot.press("ctrl+shift+f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert [entry.doc for entry in session.history] == [statement]
        assert parquet_source.con.execute("SELECT * FROM recalled").fetchall() == [(17,)]

        await pilot.press("ctrl+n")
        app.editor.load_text("SELECT 'unfinished'")
        await pilot.pause()
        tabs = app.query_one("#result-tabs", TabbedContent)
        if not tabs.get_tab("tab-history").display:
            await command(app, pilot, "History")
        assert await pilot.click(tabs.get_tab("tab-history"))
        history = app.query_one("#history-table", DataTable)
        assert history.row_count == 1 and statement in str(history.get_row_at(0)[-1])
        history.focus()
        await pilot.press("enter")
        assert app.editor.has_focus and app.editor.text == statement
        assert [p["document"] for p in session.workspace["pages"]].count("SELECT 'unfinished'") == 1
        assert [entry.doc for entry in session.history] == [statement]
        assert parquet_source.con.execute("SELECT * FROM recalled").fetchall() == [(17,)]


@async_test
async def test_duplicate_then_delete_filtered_background_page_preserves_original(tmp_path):
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(150, 46)) as pilot:
        original = "SELECT 'original'"
        copy = "SELECT 'copy'"
        app.editor.load_text(original)
        await pilot.press("ctrl+end", "end", "enter")
        await command(app, pilot, "Pages")
        assert app.query_one("#pages-list").has_focus
        assert await pilot.click("#page-more")
        await pilot.press(*"duplicate", "enter")
        assert app.editor.text == original + "\n" and app.editor.has_focus
        app.editor.load_text(copy)
        await pilot.press("ctrl+n")
        survivor = "SELECT 'keep active'"
        app.editor.load_text(survivor)
        await pilot.pause()
        search = app.query_one("#page-search", Input)
        pages = app.query_one("#pages-list", OptionList)
        search.focus()
        await pilot.press(*"copy", "down")
        assert pages.has_focus and pages.option_count == 1
        await pilot.press("delete")
        assert pages.option_count == 0
        assert await pilot.click("#page-more")
        assert app.screen.query_one(OptionList).get_option("remove").disabled
        await pilot.press("escape")
        pages.focus()
        await pilot.press("delete", "ctrl+pagedown")
        # Deleted page is skipped; remaining open horizontal tabs cycle between original and survivor.
        assert app.editor.text == original + "\n"
        await pilot.press("ctrl+pagedown")
        assert app.editor.text == survivor and not session.history
    saved = Session(data_dir=tmp_path).workspace
    assert [p["document"] for p in saved["pages"]] == [original + "\n", survivor]
    assert saved["document"] == survivor


@async_test
async def test_invalid_source_modal_preserves_live_handle_draft_and_workspace(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source})
    profiles = session.connection_templates()
    app = DataPugApp(session)
    sql = "SELECT label FROM data WHERE id = 2"
    async with app.run_test(size=(150, 48)) as pilot:
        app.editor.load_text(sql)
        await pilot.press("ctrl+o")
        modal = app.screen
        assert isinstance(modal, AddSourceModal)
        modal.query_one("#postgres-database", Input).value = "validation_only"
        modal.query_one("#postgres-user", Input).value = "validation_only"
        modal.query_one("#postgres-port", Input).value = "65536"
        await pilot.pause()
        assert await pilot.click("#test")
        await app.workers.wait_for_complete()
        await pilot.pause()
        message = modal.query_one("#add-source-message", Static)
        assert message.has_class("error") and "65535" in str(message.content)
        modal.query_one("#source-backend", Select).value = "parquet"
        missing = tmp_path / "missing.parquet"
        modal.query_one("#parquet-path", Input).value = str(missing)
        await pilot.pause()
        assert await pilot.click("#add")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen is modal and message.has_class("error") and not missing.exists()
        await pilot.press("ctrl+n", "alt+1", "alt+2", "ctrl+comma", "ctrl+enter", "escape")
        assert app.editor.text == sql and app.editor.has_focus
        assert session.source is parquet_source and session.connection_templates() == profiles
        assert len(session.workspace["pages"]) == 1 and not session.history
        assert parquet_source.con.execute(sql).fetchall() == [("beta",)]


@async_test
async def test_function_invalid_save_then_delete_only_selected_function(parquet_source, tmp_path):
    sources = {parquet_source.id: parquet_source}
    session = Session(sources, data_dir=tmp_path)
    session.save_fn("kept", "", "SELECT 8", "")
    app = DataPugApp(session)
    sql = "SELECT label FROM data WHERE id = 1"
    async with app.run_test(size=(150, 48)) as pilot:
        app.editor.load_text(sql + "\n")
        app.editor.move_cursor((1, 0))
        await command(app, pilot, "Query to function")
        form = app.function_editor
        body = form.query_one("#fn-body", TextArea)
        assert body.text == sql + "\n" and form.is_on_screen
        name = form.query_one("#fn-name", Input)
        name.value = "not a name"
        assert await pilot.click("#fn-save")
        status = form.query_one("#fn-status", Static)
        assert status.has_class("error") and set(session.functions_for(parquet_source.id)) == {"kept"}
        assert body.text == sql + "\n"
        name.focus()
        await pilot.press("ctrl+shift+a", *"remove_me")
        assert await pilot.click("#fn-save")
        assert '"remove_me" saved' in str(status.content)
        assert session.functions_for(parquet_source.id)["remove_me"].body == sql + "\n"
        await pilot.press("ctrl+comma", "ctrl+d", "escape")
        assert set(session.functions_for(parquet_source.id)) == {"kept", "remove_me"}
        body.focus()
        name.value = "kept"
        await pilot.press("ctrl+d")
        assert set(session.functions_for(parquet_source.id)) == {"kept", "remove_me"}
        assert body.text == sql + "\n" and status.has_class("error")
        name.value = "remove_me"
        await pilot.press("ctrl+d")
        assert '"remove_me" deleted' in str(status.content)
        assert body.text == "" and name.value == "" and form.query_one("#fn-delete", Button).disabled
        await pilot.press("ctrl+d")
        assert "nothing to delete" in str(status.content)
        await pilot.press("ctrl+q")
        assert app.editor.text == sql + "\n" and app.editor.has_focus
        app.editor.move_cursor((0, 0))
        await pilot.press("ctrl+d")
        assert app.editor.text == sql[1:] + "\n"
        await pilot.press("ctrl+z")
        assert app.editor.text == sql + "\n"
        assert not session.history
    restored = Session(sources, data_dir=tmp_path)
    assert {k: f.body for k, f in restored.functions_for(parquet_source.id).items()} == {"kept": "SELECT 8"}


@pytest.mark.parametrize("leave", ["#fn-back", "#fn-close", None])
@async_test
async def test_function_target_reconnect_preserves_current_view(parquet_source, tmp_path, monkeypatch, leave):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    sql = "SELECT id FROM data WHERE id = 2\n"
    target = session.source_key()
    session.save_workspace(document=sql, source=target, dialect="duckdb", cursor=[1, 0])
    started, release = Event(), Event()
    build = session.build_parquet_source

    def delayed_build(*args):
        started.set()
        if not release.wait(10):
            raise RuntimeError("Test connection was not released")
        return build(*args)

    monkeypatch.setattr(session, "build_parquet_source", delayed_build)
    app = DataPugApp(session)
    try:
        async with app.run_test(size=(150, 48)) as pilot:
            await pilot.pause()
            close_source(parquet_source)  # Lose the saved target after startup.
            await command(app, pilot, "Query to function")
            form = app.function_editor
            form.query_one("#fn-name", Input).value = "one_row"
            assert await pilot.click("#fn-reconnect")
            assert await asyncio.to_thread(started.wait, 5)
            if leave:
                assert await pilot.click(leave)
                assert not app.function_mode and app.editor.has_focus
            else:
                form.query_one("#fn-body", TextArea).focus()
            release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert session.source_connected() and session.source_key() == target
            assert form.source_id == session.active_id and not form.query_one("#fn-reconnect").display
            assert app.editor.text == sql and form.query_one("#fn-body", TextArea).text == sql
            assert not session.history and not session.functions_for()
            if leave:
                assert not app.function_mode and app.editor.has_focus and not form.is_on_screen
                assert session.workspace["active_view"] == "workspace"
            else:
                assert app.function_mode and form.query_one("#fn-body", TextArea).has_focus
                assert await pilot.click("#fn-preview")
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert [str(cell) for cell in form.preview_grid.get_row_at(0)] == ["2"]
    finally:
        release.set()
        close_source(session.source)

    restored = Session(data_dir=tmp_path).workspace
    assert restored["active_view"] == ("workspace" if leave else "function")
    assert restored["function_draft"]["name"] == "one_row"
    assert restored["function_draft"]["body"] == sql


@async_test
async def test_key_capture_conflict_and_cancel_then_save_changes_live_editor(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 48)) as pilot:
        app.editor.load_text("SELECT * FROM da")
        app.editor.move_cursor((0, len(app.editor.text)))
        await pilot.press("ctrl+comma")
        settings = app.screen
        sidebar = settings.query_one("#settings-sidebar", OptionList)
        sidebar.highlighted = sidebar.get_option_index("keys")
        await pilot.press("enter")
        rows = settings.query_one("#settings-menu", OptionList)
        rows.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == "completion_accept")
        await pilot.press("enter", "ctrl+n")
        capture = app.screen
        assert isinstance(capture, CompletionKeyScreen)
        assert capture.query_one("#completion-key-save", Button).disabled
        assert "New query" in str(capture.query_one("#completion-key-error", Static).content)
        await pilot.press("escape")
        assert app.screen is settings and rows.has_focus
        assert session.completion_keys["completion_accept"] == "tab"
        await pilot.press("enter", "ctrl+g")
        assert await pilot.click("#completion-key-save")
        assert app.screen is settings and rows.has_focus
        await pilot.press("escape", "escape")
        assert not isinstance(app.screen, SettingsScreen) and app.editor.has_focus
        await pilot.press("ctrl+space")
        menu = app.palette
        labels = [entry.label for entry in menu.view.entries if entry.kind == "table"]
        assert "data" in labels, labels
        menu.highlighted = next(i for i, entry in enumerate(menu.view.entries) if entry.kind == "table" and entry.label == "data")
        await pilot.press("ctrl+g")
        assert app.editor.text.startswith("SELECT * FROM data AS ")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one("#results-table").raw_rows == ((1, "alpha"), (2, "beta"), (3, None))
        assert len(session.workspace["pages"]) == 1
    assert Session(data_dir=tmp_path).completion_keys["completion_accept"] == "ctrl+g"


@async_test
async def test_pane_commands_toggle_visible_targets_without_replacing_sql(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    document = "SELECT label FROM data ORDER BY id;\n"
    async with app.run_test(size=(160, 48)) as pilot:
        app.editor.load_text(document)
        app.editor.move_cursor((1, 0))
        tabs = app.query_one("#result-tabs", TabbedContent)
        for name in ("SQL", "History", "Results", "Schema"):
            tab = "tab-" + name.lower()
            def visible():
                return (app.query_one("#explorer-slot").is_on_screen if name == "Schema"
                        else tabs.get_tab(tab).is_on_screen)

            starting = visible()
            for expected in (not starting, starting):
                await command(app, pilot, name)
                assert visible() == expected, name
                if expected and name != "Schema":
                    assert tabs.active == tab
                assert app.editor.text == document and app.editor.cursor_location == (1, 0)
        await command(app, pilot, "Queries")
        assert app.query_one("#pages-list").has_focus
        await command(app, pilot, "Pages")
        assert not app.query_one("#explorer-slot").is_on_screen
        assert app.editor.text == document and not session.history


async def choose_setting(settings, pilot, category, label):
    sidebar = settings.query_one("#settings-sidebar", OptionList)
    sidebar.focus()
    sidebar.highlighted = sidebar.get_option_index(category)
    await pilot.press("right")
    menu = settings.query_one("#settings-menu", OptionList)
    menu.highlighted = next(i for i, option in enumerate(menu.options)
                            if option.prompt.plain.split("  ", 1)[0] == label)
    await pilot.press("enter")


@async_test
async def test_page_size_invalid_cancel_then_commit_changes_paging(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    previous = session.default_rows
    app = DataPugApp(session)
    async with app.run_test(size=(140, 42)) as pilot:
        await command(app, pilot, "Settings")
        settings = app.screen
        await choose_setting(settings, pilot, "general", "Default rows returned")
        field = app.screen.query_one("#default-rows", Input)
        await pilot.press("ctrl+shift+a", *"1000001")
        await pilot.press("ctrl+shift+a", "ctrl+c")
        assert app.clipboard == "1000001" and field.has_focus
        assert await pilot.click("#rows-settings-save")
        assert "1,000,000" in str(app.screen.query_one("#rows-settings-error", Static).content)
        assert field.has_focus and session.default_rows == previous
        await pilot.press("ctrl+shift+a", "1", "escape")
        assert app.screen is settings and session.default_rows == previous
        await choose_setting(settings, pilot, "general", "Default rows returned")
        await pilot.press("ctrl+shift+a", "1")
        assert await pilot.click("#rows-settings-save")
        await pilot.press("escape", "escape")
        app.editor.load_text("SELECT id FROM data ORDER BY id DESC")
        await pilot.press("ctrl+enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one("#results-table").raw_rows == ((3,),)
        assert await pilot.click("#result-next")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one("#results-table").raw_rows == ((2,),)
    assert Session(data_dir=tmp_path).default_rows == 1


@async_test
async def test_schema_values_follow_settings_limit_and_clear_without_editing(parquet_source):
    from textual.widgets import Tree

    session = Session({parquet_source.id: parquet_source})
    session.update_settings(value_cache_enabled=True)
    assert session.distinct_values(parquet_source, "data", "id") == ([1, 2, 3], False)
    app = DataPugApp(session)
    sql = "SELECT 'untouched'"
    async with app.run_test(size=(145, 48)) as pilot:
        app.editor.load_text(sql)
        await pilot.press("ctrl+comma")
        settings = app.screen
        await choose_setting(settings, pilot, "values", "Values per column")
        await pilot.press("ctrl+shift+a", "0")
        assert await pilot.click("#value-cache-settings-save")
        assert "1 to 10,000" in str(app.screen.query_one("#value-cache-settings-error", Static).content)
        assert session.cached_values(parquet_source, "data", "id") == ([1, 2, 3], False)
        await pilot.press("escape")
        await choose_setting(settings, pilot, "values", "Values per column")
        await pilot.press("ctrl+shift+a", "1")
        assert await pilot.click("#value-cache-settings-save")
        assert session.cached_values(parquet_source, "data", "id") is None
        await pilot.press("escape", "escape")
        tree = app.query_one("#schema-tree", Tree)
        tree.focus()
        dataset = next(node for node in tree.root.children if node.label.plain.startswith("data"))
        tree.move_cursor(dataset)
        await pilot.press("enter")
        column = next(node for node in dataset.children if node.label.plain.startswith("id"))
        tree.move_cursor(column)
        await pilot.press("space")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert [node.label.plain for node in column.children] == ["1", "1 distinct values shown · more available"]
        tree.move_cursor(column.children[0])
        await pilot.press("enter")
        assert tree.has_focus and app.editor.text == sql and not session.history
        await pilot.press("ctrl+comma")
        await choose_setting(app.screen, pilot, "values", "Clear cache")
        assert session.cached_values(parquet_source, "data", "id") is None
        await pilot.press("escape", "escape")
        assert app.editor.text == sql and not session.history
