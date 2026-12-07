"""Local Find and Replace operates only on the currently open Page draft."""
from textual.widgets import Input, Static

from datapug.tui.app import DataPugApp
from datapug.tui.editor_tools import FindBar
from datapug.tui.session import Session
from tests.test_completion_tui import async_test, load_editor
from tests.test_dbt_exchange import project, put


@async_test
async def test_replace_current_advances_past_inserted_literal_and_undoes_individually(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    sql = "select 'a.a', 'aXa', 'A.A';\r\nselect 'a.a';"
    first = "select 'a.aa.a', 'aXa', 'A.A';\r\nselect 'a.a';"
    both = "select 'a.aa.a', 'aXa', 'A.A';\r\nselect 'a.aa.a';"
    async with app.run_test(size=(80, 25)) as pilot:
        await load_editor(app, pilot, sql, (0, 0))
        await pilot.press('ctrl+f', *'a.a', 'tab')
        replacement = app.query_one('#find-replacement', Input)
        assert replacement.has_focus
        await pilot.press(*'a.aa.a', 'enter')
        assert app.editor.text == first and app.editor.selection.start == (1, 8)
        assert await pilot.click('#find-replace')
        await pilot.press('enter')  # Do not walk back into the newly inserted matches.
        assert app.editor.text == both and app.editor.selection.is_empty
        assert str(app.query_one('#find-status', Static).content) == 'No next match'
        await pilot.press('f3')  # Explicit Find navigation still wraps.
        assert app.editor.selection.start == (0, 8) and app.editor.selected_text == 'a.a'
        await pilot.press('escape', 'ctrl+z')
        assert app.editor.text == first and app.editor.has_focus
        await pilot.press('ctrl+z')
        assert app.editor.text == sql


@async_test
async def test_replace_all_scopes_form_to_linked_page_and_undoes_whole_document(tmp_path):
    root = project(tmp_path)
    model = "select 'aaa aa', 'AA' from {{ ref('base') }}\r\n-- aa"
    put(root, 'models/base.sql', 'select 1')
    put(root, 'models/report.sql', model)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(110, 38)) as pilot:
        raw = "select 'aa'"
        app.action_new_query()
        await load_editor(app, pilot, raw, (0, 0))
        raw_id = app._document_identity
        await pilot.press('ctrl+f', *'aa', 'tab', *'discard')
        app.open_dbt_file(str(root), 'models/report.sql')
        await pilot.pause()
        bar = app.query_one(FindBar)
        query = bar.query_one('#find-query', Input)
        replacement = bar.query_one('#find-replacement', Input)
        assert not bar.display and not query.value and not replacement.value
        assert app.editor.text == model
        app.editor.move_cursor((1, 0))
        assert await pilot.click('#open-find')
        await pilot.press(*'aa')
        assert app.editor.selection.start == (1, 3)
        # Keyboard access to Replace All; an empty replacement deletes, even before the caret.
        await pilot.press('shift+tab')
        assert app.focused is bar.query_one('#find-replace-all')
        await pilot.press('enter')
        assert app.editor.text == "select 'a ', 'AA' from {{ ref('base') }}\r\n-- "
        assert str(bar.query_one('#find-status', Static).content) == 'Replaced 3'
        await pilot.press('escape', 'ctrl+z')
        assert app.editor.text == model
        await pilot.press('ctrl+f')
        query.value = 'aa'
        replacement.value = 'aaaa'
        await pilot.pause()
        assert await pilot.click('#find-replace-all')
        assert app.editor.text == "select 'aaaaa aaaa', 'AA' from {{ ref('base') }}\r\n-- aaaa"
        app.open_page(raw_id)
        await pilot.pause()
        assert app.editor.text == raw and not bar.display and not query.value and not replacement.value
        assert not app.session.history


@async_test
async def test_replace_rejects_missing_empty_and_read_only_targets(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    sql = "select 'cat'"
    async with app.run_test(size=(95, 26)) as pilot:
        await load_editor(app, pilot, sql, (0, 0))
        await pilot.press('ctrl+f', *'cat')
        assert app.editor.selected_text == 'cat'
        bar = app.query_one(FindBar)
        field = bar.query_one('#find-query', Input)
        bar.query_one('#find-replacement', Input).value = 'dog'
        for needle in ('absent', ''):
            field.value = needle
            await pilot.pause()
            assert await pilot.click('#find-replace')
            assert await pilot.click('#find-replace-all')
            assert app.editor.text == sql and app.editor.selected_text == 'cat'
        field.value = 'cat'
        await pilot.pause()
        app.editor.read_only = True
        assert await pilot.click('#find-replace')
        assert await pilot.click('#find-replace-all')
        await pilot.press('escape', 'ctrl+f')
        assert not bar.query_one('#find-replacement').display and not bar.query_one('#find-replace-actions').display
        assert app.editor.text == sql and field.has_focus and field.value == 'cat'
