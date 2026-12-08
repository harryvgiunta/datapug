"""Focused SQL editor gestures, including their meaning when a surface cannot act."""
import pytest
from textual.widgets import Input, Static
from textual.widgets.text_area import Selection

from datapug.ai import sql_completion
from datapug.ai.sql_completion import AICompletion
from datapug.tui.app import DataPugApp
from datapug.tui.palette import CommandPalette
from datapug.tui.session import Session
from tests.test_completion_live_popup import until
from tests.test_completion_tui import async_test, configured, load_editor

pytestmark = pytest.mark.intellisense


@pytest.mark.parametrize('left,right', [('alt+b', 'alt+f'), ('alt+left', 'alt+right'), ('ctrl+left', 'ctrl+right')])
@async_test
async def test_word_chords_move_to_sql_words_and_stop_at_document_edges(parquet_source, left, right):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    sql = 'SELECT label FROM data'
    async with app.run_test(size=(130, 43)) as pilot:
        await load_editor(app, pilot, sql, (0, 12))
        await pilot.press(left)
        assert app.editor.cursor_location == (0, 7)
        await pilot.press(right)
        assert app.editor.cursor_location == (0, 12)
        app.editor.move_cursor((0, 0))
        await pilot.press(left)
        assert app.editor.cursor_location == (0, 0)
        app.editor.move_cursor(app.editor.document.end)
        await pilot.press(right)
        assert app.editor.cursor_location == (0, len(sql))
        assert app.editor.selection.is_empty and app.editor.text == sql and app.editor.has_focus


@pytest.mark.parametrize('next_,prev,close,launch', [
    ('f3', 'shift+f3', 'escape', 'ctrl+f'),
    ('enter', 'shift+enter', 'escape', 'ctrl+f'),
    ('#find-next', '#find-prev', '#find-close', '#open-find'),
])
@async_test
async def test_sql_find_gestures_wrap_in_both_directions_and_preserve_missing_match(parquet_source, next_, prev, close, launch):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    sql = "SELECT 'needle';\nSELECT 'needle';"
    async with app.run_test(size=(155, 48)) as pilot:
        async def gesture(key):
            if key.startswith('#'):
                assert await pilot.click(key)
            else:
                await pilot.press(key)

        await load_editor(app, pilot, sql, (0, 8))
        await gesture(launch)
        field = app.query_one('#find-query', Input)
        status = app.query_one('#find-status', Static)
        assert field.has_focus
        await pilot.press(*'needle')
        assert app.editor.selection == Selection((0, 8), (0, 14))
        await gesture(prev)
        assert app.editor.selection == Selection((1, 8), (1, 14)) and str(status.content) == 'Wrapped'
        await gesture(next_)
        assert app.editor.selection == Selection((0, 8), (0, 14)) and str(status.content) == 'Wrapped'
        await pilot.press('x')
        await gesture(next_)
        await gesture(prev)
        assert str(status.content) == 'No match' and app.editor.selection == Selection((0, 8), (0, 14))
        await gesture(close)
        assert not app.query_one('#sql-find').display and app.editor.has_focus and app.editor.text == sql
        await pilot.press('ctrl+comma', 'ctrl+f')
        assert not app.query_one('#sql-find').display and not app.session.history


@async_test
async def test_form_tab_accepts_visible_column_or_advances_without_saving(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(145, 55)) as pilot:
        await load_editor(app, pilot, 'SELECT 41', (0, 9))
        app.action_query_to_fn()
        body = app.active_sql_editor()
        doc = 'SELECT d.la FROM data d'
        body.load_text(doc)
        body.move_cursor((0, len('SELECT d.la')))
        body.focus()
        await pilot.press('ctrl+space')
        palette = app.function_editor.query_one(CommandPalette)
        assert palette.suggestions_visible and palette.view.labels == ['d.label']
        await pilot.press('tab')
        assert body.text == 'SELECT d.label FROM data d' and body.has_focus
        assert body.cursor_location == (0, len('SELECT d.label'))
        body.load_text('-- form notes')
        body.move_cursor(body.document.end)
        await pilot.press('ctrl+space')
        assert not palette.suggestions_visible
        await pilot.press('tab')
        assert app.query_one('#fn-save').has_focus and body.text == '-- form notes'
        assert app.editor.text == 'SELECT 41' and not app.session.history and not app.session.fns


@async_test
async def test_scrollable_preview_owns_alt_arrows_only_while_visible(parquet_source, monkeypatch):
    replacement = '\n'.join(['label'] + ['-- full context ' + str(i) for i in range(20)])

    async def provider(*args, **kwargs):
        return (AICompletion(replacement),)

    monkeypatch.setattr(sql_completion, 'complete_sql', provider)
    app = DataPugApp(configured(parquet_source))
    sql = 'SELECT d.la FROM data d\n' + '-- draft\n' * 90
    async with app.run_test(size=(140, 45)) as pilot:
        caret = (0, len('SELECT d.la'))
        await load_editor(app, pilot, sql, caret)
        await pilot.press('f4')
        details = app.palette.details
        await until(pilot, lambda: details.display and details.max_scroll_y > 3 and app.palette.view.phase == 'ai')
        await pilot.press('alt+up')
        assert details.scroll_y == 0 and app.editor.cursor_location == caret
        await pilot.press('alt+down')
        assert details.scroll_y == 3 and app.editor.cursor_location == caret
        await pilot.press('alt+up')
        assert details.scroll_y == 0 and app.editor.cursor_location == caret
        await pilot.press('escape', 'alt+down')
        assert app.editor.cursor_location == (app.editor.content_size.height, len('-- draft'))
        await pilot.press('alt+up')
        assert app.editor.cursor_location[0] == 0 and app.editor.text == sql and app.editor.has_focus


@async_test
async def test_configured_toggle_and_navigation_reject_muted_or_read_only_sql(parquet_source):
    session = configured(parquet_source, completion_keys={'completion_toggle': 'ctrl+g',
                         'completion_previous': 'ctrl+u', 'completion_next': 'ctrl+y', 'completion_accept': 'ctrl+t'})
    app = DataPugApp(session)
    doc = 'SELECT d. FROM data d'
    async with app.run_test(size=(145, 45)) as pilot:
        await load_editor(app, pilot, doc, (0, 9))
        await pilot.press('ctrl+space')
        p = app.palette
        assert p.suggestions_visible and p.view.labels[p.highlighted] == 'd.id'
        await pilot.press('ctrl+u')
        assert p.view.labels[p.highlighted] == 'd.label'
        await pilot.press('ctrl+y')
        assert p.view.labels[p.highlighted] == 'd.id'
        await pilot.press('ctrl+g', 'ctrl+space', 'ctrl+t')
        assert not p.suggestions_visible and app.editor.text == doc
        await pilot.press('ctrl+g', 'ctrl+y', 'ctrl+t')
        assert app.editor.text == 'SELECT d.label FROM data d'
        await load_editor(app, pilot, doc, (0, 9))
        app.editor.read_only = True
        await pilot.press('ctrl+space', 'ctrl+y', 'ctrl+u', 'ctrl+t')
        assert not p.suggestions_visible and app.editor.text == doc and app.editor.has_focus


@pytest.mark.parametrize('key', ['f7', 'shift+f7'])
@async_test
async def test_fold_keys_cannot_capture_single_line_or_modal_draft(parquet_source, key):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(145, 45)) as pilot:
        await load_editor(app, pilot, 'SELECT 23', (0, 7))
        await pilot.press(key)
        assert 'SELECT 23' in app.editor.render_line(0).text and app.editor.cursor_location == (0, 7)
        sql = 'SELECT\n  23;\nSELECT 42;'
        await load_editor(app, pilot, sql, (0, 0))
        await pilot.press('ctrl+comma', key)
        assert app.editor.virtual_size.height == 3
        await pilot.press('escape', key)
        assert app.editor.virtual_size.height == 2 and 'SELECT 42;' in app.editor.render_line(1).text
        await pilot.press(key)
        assert '23;' in app.editor.render_line(1).text and app.editor.text == sql
        assert not app.session.history


@pytest.mark.parametrize('extend', [False, True], ids=['move', 'select'])
@async_test
async def test_cursor_and_selection_chords_have_document_boundaries(parquet_source, extend):
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(intellisense=False)
    app = DataPugApp(session)
    text = 'first line\nalpha beta gamma\nlast line'
    async with app.run_test(size=(120, 36)) as pilot:
        editor = app.editor
        origin = (1, 8)
        await load_editor(app, pilot, text, origin)
        for key, target, boundary in [
            ('left', (1, 7), (0, 0)), ('right', (1, 9), editor.document.end),
            ('up', (0, 8), (0, 0)), ('down', (2, 8), editor.document.end),
            ('home', (1, 0), (0, 0)), ('end', (1, 16), editor.document.end),
            ('ctrl+left', (1, 6), (0, 0)), ('ctrl+right', (1, 10), editor.document.end),
        ]:
            if extend:
                key = 'ctrl+shift+' + key[5:] if key.startswith('ctrl+') else 'shift+' + key
            editor.move_cursor(origin)
            await pilot.press(key)
            assert editor.selection == Selection(origin if extend else target, target), key
            editor.move_cursor(boundary)
            await pilot.press(key)
            assert editor.selection == Selection.cursor(boundary), key
        if not extend:
            editor.move_cursor(origin)
            await pilot.press('ctrl+e')
            assert editor.cursor_location == (1, 16)
            await pilot.press('pagedown')
            assert editor.cursor_location[0] == 2
            await pilot.press('pageup')
            assert editor.cursor_location[0] == 0
        assert editor.text == text and not session.history


@pytest.mark.parametrize('modifier', ['ctrl', 'super'])
@async_test
async def test_draft_clipboard_and_undo_aliases_never_edit_a_read_only_selection(parquet_source, modifier):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    sql = "SELECT 'source';\nSELECT 2;"
    async with app.run_test(size=(120, 36)) as pilot:
        editor = app.editor
        await load_editor(app, pilot, sql, (1, 0))
        await pilot.press('ctrl+a', modifier + '+c')
        assert editor.selected_text == sql and app.clipboard == sql
        await pilot.press(modifier + '+x')
        assert editor.text == '' and app.clipboard == sql
        await pilot.press(modifier + '+z')
        assert editor.text == sql
        await pilot.press(modifier + '+y')
        assert editor.text == ''
        await pilot.press('ctrl+v')
        assert editor.text == sql
        editor.read_only = True
        editor.selection = Selection((0, 8), (0, 14))
        await pilot.press(modifier + '+c')
        assert app.clipboard == 'source'
        for key in (modifier + '+x', 'ctrl+v', modifier + '+z'):
            await pilot.press(key)
            assert editor.text == sql and editor.selected_text == 'source', key
        editor.read_only = False
        editor.move_cursor(editor.document.end)
        await pilot.press('x', modifier + '+z')
        assert editor.text == sql
        editor.read_only = True
        editor.selection = Selection((0, 8), (0, 14))
        await pilot.press(modifier + '+y')
        assert editor.text == sql and editor.selected_text == 'source'


@async_test
async def test_native_deletion_keys_change_only_the_target_and_respect_read_only(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(intellisense=False)
    app = DataPugApp(session)
    sql = 'alpha beta gamma\nlast'
    async with app.run_test(size=(120, 36)) as pilot:
        editor = app.editor
        for key, expected in [('backspace', 'alpha bta gamma\nlast'), ('delete', 'alpha bea gamma\nlast'),
                              ('ctrl+d', 'alpha bea gamma\nlast'), ('ctrl+w', 'alpha ta gamma\nlast'),
                              ('ctrl+backspace', 'alpha ta gamma\nlast'), ('alt+delete', 'alpha be gamma\nlast'),
                              ('ctrl+u', 'ta gamma\nlast'), ('ctrl+shift+k', 'last')]:
            await load_editor(app, pilot, sql, (0, 8))
            editor.read_only = True
            await pilot.press(key)
            assert editor.text == sql and editor.cursor_location == (0, 8), key
            editor.read_only = False
            await pilot.press(key)
            assert editor.text == expected, key
            await pilot.press('ctrl+z')
            assert editor.text == sql, key
        assert editor.has_focus and not session.history


@async_test
async def test_signature_survives_no_matches_then_disappears_outside_call(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    text = 'SELECT coalesce(1, qqqqqqq) -- not a call'
    async with app.run_test(size=(140, 45)) as pilot:
        caret = (0, text.index(')'))
        await load_editor(app, pilot, text, caret)
        await pilot.press('ctrl+space')
        assert not app.palette.suggestions_visible and app.palette.details.display
        assert 'coalesce' in app.palette.details.content.plain.casefold()
        assert app.palette.view.signature.active_parameter == 1
        app.editor.move_cursor(app.editor.document.end)
        await pilot.press('ctrl+space')
        assert not app.palette.suggestions_visible and not app.palette.details.display
        assert app.editor.has_focus and app.editor.text == text and not app.session.history


@pytest.mark.parametrize('request_key', ['f4', 'ctrl+shift+space'])
@async_test
async def test_ai_alias_needs_writable_unselected_sql_and_manual_accept(parquet_source, monkeypatch, request_key):
    requests = []

    async def provider(config, request, **kwargs):
        requests.append(request.document)
        return (AICompletion('label'),)

    monkeypatch.setattr(sql_completion, 'complete_sql', provider)
    app = DataPugApp(configured(parquet_source))
    draft = 'SELECT la FROM data'
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, draft, (0, 9))
        app.editor.selection = Selection((0, 7), (0, 9))
        await pilot.press(request_key)
        assert not requests and app.editor.selected_text == 'la'
        app.editor.move_cursor((0, 9))
        app.editor.read_only = True
        await pilot.press(request_key)
        assert not requests and app.editor.text == draft
        app.editor.read_only = False
        await pilot.press(request_key)
        await until(pilot, lambda: app.palette.suggestions_visible and app.palette.view.phase == 'ai')
        assert requests == [draft] and app.editor.text == draft
        await pilot.press(app.session.completion_keys['completion_accept'])
        assert app.editor.text == 'SELECT label FROM data' and not app.session.history


@async_test
async def test_dbt_form_escape_closes_only_popup_before_dismissing_form(parquet_source, tmp_path):
    from tests.test_dbt_exchange import project, put
    from tests.test_dbt_workspace import open_home, select

    root = project(tmp_path, extra={'test-paths': ['checks']})
    original = 'SELECT id AS measured_amount FROM data'
    model = put(root, 'models/orders.sql', original)
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(145, 52)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', 'models/orders.sql'))
        await select(tree, pilot, ('action', 'test'))
        form = app.screen
        body = form.query_one('#dbt-test-sql')
        body.focus()
        body.move_cursor(body.document.end)
        await pilot.press(*'meas', 'ctrl+space')
        p = form.query_one(CommandPalette)
        assert p.suggestions_visible and 'measured_amount' in p.view.labels
        draft = body.text
        await pilot.press('escape')
        assert app.screen is form and body.has_focus and not p.suggestions_visible and body.text == draft
        await pilot.press('escape')
        assert app.screen is not form and model.read_text() == original
        assert not list((root / 'checks').glob('*.sql')) and not app.session.history
