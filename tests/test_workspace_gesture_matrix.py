"""Direct keyboard routes that differ from clicking a button or choosing a SQL command."""
import asyncio

import pytest
from textual.widgets import Input, OptionList, Static, TabbedContent, TextArea

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test


@async_test
async def test_f10_owns_global_chords_until_escape_and_f6_previews_without_execution(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    parquet_source.con.execute('CREATE TEMP TABLE command_guard AS SELECT 47 AS value')
    sql = 'DELETE FROM command_guard'
    async with app.run_test(size=(145, 48)) as pilot:
        app.editor.load_text(sql)
        app.editor.move_cursor((0, 7))
        await pilot.press('f10')
        modal = app.screen
        menu = modal.query_one('#query-action-list', OptionList)
        assert menu.has_focus and not menu.get_option('query-new').disabled
        pages = [(p['id'], p.get('pinned', False)) for p in session.workspace['pages']]
        panes = dict(session.pane_visibility)
        chords = ('ctrl+q', 'ctrl+j', 'alt+1', 'alt+2', 'alt+3', 'ctrl+enter', 'f5', 'shift+enter',
                  'ctrl+shift+enter', 'shift+f5', 'ctrl+shift+f5', 'f8', 'f10', 'shift+f8', 'ctrl+f',
                  'ctrl+shift+f', 'f7', 'ctrl+k', 'f6', 'ctrl+w', 'ctrl+r', 'ctrl+d', 'ctrl+o', 'ctrl+n',
                  'alt+p', 'ctrl+pageup', 'ctrl+pagedown', 'alt+y', 'alt+g', 'alt+shift+g', 'f12', 'alt+f12',
                  'shift+f12', 'f2', 'shift+f2', 'f9', 'shift+f9', 'ctrl+comma', 'alt+w')
        for chord in chords:
            await pilot.press(chord)
            assert app.screen is modal and menu.has_focus, chord
            assert app.editor.text == sql and app.editor.cursor_location == (0, 7), chord
        assert app.is_running and session.pane_visibility == panes
        assert [(p['id'], p.get('pinned', False)) for p in session.workspace['pages']] == pages
        assert not session.history and not app.ai_chats.chats
        assert parquet_source.con.execute('SELECT value FROM command_guard').fetchall() == [(47,)]
        await pilot.press('escape')
        assert app.query_one('#query-actions').has_focus
        app.editor.focus()
        await pilot.press('f6')
        assert app.query_one('#sql-text', TextArea).text == sql
        assert app.query_one('#result-tabs', TabbedContent).active == 'tab-sql'
        assert not session.history and parquet_source.con.execute('SELECT value FROM command_guard').fetchall() == [(47,)]
        await pilot.press('ctrl+q')
        assert not app.is_running


@async_test
async def test_editor_word_copy_and_find_aliases_never_edit_sql(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    sql = 'SELECT label FROM data\nSELECT label FROM data'
    async with app.run_test(size=(145, 48)) as pilot:
        ed = app.editor
        ed.load_text(sql)
        ed.move_cursor((0, 12))
        await pilot.press('alt+b')
        assert ed.cursor_location == (0, 7)
        await pilot.press('alt+f')
        assert ed.cursor_location == (0, 12)
        for copy in ('ctrl+c', 'super+c'):
            ed.move_cursor((0, 7))
            await pilot.press('shift+right', 'shift+right', 'shift+right', 'shift+right', 'shift+right')
            app.copy_to_clipboard('previous clipboard')
            await pilot.press(copy)
            assert app.clipboard == 'label' and ed.selected_text == 'label'
        ed.move_cursor((0, 0))
        await pilot.press('ctrl+f', *'label')
        assert ed.selection.start == (0, 7) and ed.selected_text == 'label'
        await pilot.press('f3')
        assert ed.selection.start == (1, 7) and ed.selected_text == 'label'
        await pilot.press('shift+f3')
        assert ed.selection.start == (0, 7) and ed.selected_text == 'label'
        await pilot.press('escape')
        assert ed.has_focus and not app.query_one('#sql-find').display
        await pilot.press('f3', 'shift+f3')
        assert ed.text == sql and ed.selection.start == (0, 7) and not app.session.history


@async_test
async def test_linked_model_gestures_find_consumer_review_rename_and_expand_star(tmp_path):
    root = project(tmp_path)
    declaration = 'select 1 as stable_key, 2 as extra'
    consumer = "select src.* from {{ ref('base') }} src"
    base = put(root, 'models/base.sql', declaration)
    downstream = put(root, 'models/downstream.sql', consumer)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 46)) as pilot:
        app.open_dbt_file(str(root), 'models/base.sql')
        ed = app.editor
        ed.focus()
        ed.move_cursor((0, declaration.index('stable_key') + 2))
        await pilot.press('shift+f2')
        rename = app.screen
        field = rename.query_one('#dbt-rename-name', Input)
        field.value = 'reviewed_key'
        field.focus()
        await pilot.press('enter')
        await app.workers.wait_for_complete()
        assert 'reviewed_key' in rename.query_one('#dbt-rename-diff', TextArea).text
        await pilot.press('escape')
        assert base.read_text() == ed.text == declaration
        ed.focus()
        ed.move_cursor((0, 0))
        await pilot.press('shift+f12')
        async with asyncio.timeout(5):
            while not app.screen.query('#dbt-usage-list'):
                await pilot.pause()
        uses = app.screen.query_one('#dbt-usage-list', OptionList)
        assert [str(option.prompt).split(':')[0] for option in uses.options] == ['models/downstream.sql']
        uses.focus()
        await pilot.press('enter')
        assert ed.text == consumer and ed.has_focus
        async with asyncio.timeout(5):
            while not app.dbt_authoring.current:
                await pilot.pause()
        ed.move_cursor((0, 0))
        await pilot.press('shift+f9')
        assert ed.text == consumer and 'No fully known SELECT *' in str(app.query_one('#status', Static).content)
        ed.move_cursor((0, consumer.index('*')))
        await pilot.press('shift+f9')
        assert ed.text.replace('"', '') == consumer.replace('src.*', 'src.stable_key, src.extra')
        await pilot.press('ctrl+z')
        app._flush_workspace()
        assert downstream.read_text() == ed.text == consumer and not app.session.history


@pytest.mark.parametrize('selector,axis,smaller,larger', [
    ('#explorer-splitter', 'width', 'left', 'right'), ('#editor-splitter', 'height', 'up', 'down'),
    ('#ai-splitter', 'width', 'right', 'left'),
])
@async_test
async def test_splitter_direction_step_and_focus_bounds(parquet_source, selector, axis, smaller, larger):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(190, 58)) as pilot:
        if selector == '#ai-splitter':
            await pilot.press('ctrl+j')
        handle = app.query_one(selector)
        handle.focus()
        await pilot.pause()
        assert handle.has_focus
        start = getattr(handle.pane.region, axis)
        for key, change in ((larger, 1), ('shift+' + larger, 6), (smaller, 5), ('shift+' + smaller, 0)):
            await pilot.press(key)
            assert getattr(handle.pane.region, axis) == start + change
        app.editor.focus()
        await pilot.press(smaller, larger)
        assert getattr(handle.pane.region, axis) == start and not app.session.history


@async_test
async def test_copy_page_escape_and_header_tab_return_to_original_control(parquet_source, d1_source):
    from tests.toolbar_support import choose_action

    session = Session({s.id: s for s in (parquet_source, d1_source)})
    app = DataPugApp(session)
    async with app.run_test(size=(145, 48)) as pilot:
        app.editor.load_text('SELECT 7 AS original_page')
        app.query_one('#open-find').focus()
        await pilot.press('tab')
        assert app.query_one('#format-query').has_focus
        await pilot.press('shift+tab')
        assert app.query_one('#open-find').has_focus
        before = {p['id'] for p in session.workspace['pages']}
        await choose_action(app, pilot, 'copy-page-to-ws')
        choices = app.screen.query_one('#copy-page-targets', OptionList)
        assert choices.get_option(session.source_key(d1_source.id))
        await pilot.press('escape')
        assert app.editor.text == 'SELECT 7 AS original_page' and session.source is parquet_source
        assert {p['id'] for p in session.workspace['pages']} == before and not session.history


@async_test
async def test_pointer_escape_rolls_back_unsaved_explorer_resize(parquet_source):
    from textual import events
    from tests.test_native_tui import _pointer_event

    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(155, 46)) as pilot:
        handle = app.query_one('#explorer-splitter')
        prior = handle.pane.region.width
        saved = dict(app.session.pane_sizes)
        x, y = handle.region.center
        await _pointer_event(pilot, events.MouseDown, (x, y))
        await _pointer_event(pilot, events.MouseMove, (x + 3, y))
        assert handle.pane.region.width == prior + 3 and app.session.pane_sizes == saved
        await pilot.press('escape')
        await _pointer_event(pilot, events.MouseUp, (x + 3, y))
        assert handle.pane.region.width == prior and app.session.pane_sizes == saved
        assert app.mouse_captured is None


@async_test
async def test_function_tab_accepts_or_advances_only_inside_function_body(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(155, 46)) as pilot:
        app.editor.load_text('SELECT 1 AS kept')
        app.action_query_to_fn()
        await pilot.pause()
        form = app.function_editor
        body = form.query_one('#fn-body', TextArea)
        body.focus()
        body.load_text('SELECT * FROM da')
        body.move_cursor(body.document.end)
        await pilot.press('ctrl+space')
        menu = form.query_one('#fn-palette')
        menu.highlighted = next(i for i, e in enumerate(menu.view.entries) if e.label == 'data')
        await pilot.press('tab')
        assert body.has_focus and body.text == 'SELECT * FROM data AS d' and app.editor.text == 'SELECT 1 AS kept'
        body.load_text(' ')
        form.query_one('#fn-palette').close()
        await pilot.press('tab')
        assert form.query_one('#fn-save').has_focus and body.text == ' '
        await pilot.press('escape')
        assert app.editor.has_focus and app.editor.text == 'SELECT 1 AS kept' and not app.session.history


@async_test
async def test_screen_copy_chords_copy_highlighted_static_text_only(parquet_source):
    from textual import events
    from tests.test_native_tui import _pointer_event

    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(140, 46)) as pilot:
        title = app.query_one('#page-title', Static)
        text = title.content.plain
        assert len(text) >= 5
        x, y = title.content_region.offset
        await _pointer_event(pilot, events.MouseDown, (x, y))
        await _pointer_event(pilot, events.MouseMove, (x + 3, y))
        await _pointer_event(pilot, events.MouseUp, (x + 3, y))
        assert app.screen.get_selected_text() == text[:4]
        for chord in ('super+c', 'ctrl+c'):
            app.copy_to_clipboard('unchanged')
            await pilot.press(chord)
            assert app.clipboard == text[:4]
        await pilot.click(title)
        assert app.screen.get_selected_text() is None
        await pilot.press('ctrl+c', 'super+c')
        assert app.clipboard == text[:4] and app.is_running and not app.session.history


@async_test
async def test_document_view_arrows_move_focus_without_changing_file(tmp_path):
    root = project(tmp_path)
    doc = 'version: 2\nmodels:\n  - name: warehouse\n'
    model = put(root, 'models/schema.yml', doc)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 46)) as pilot:
        app.open_dbt_file(str(root), 'models/schema.yml')
        raw = app.query_one('#view-raw')
        form = app.query_one('#view-form')
        raw.focus()
        await pilot.press('right')
        assert form.has_focus and raw.has_class('selected') and not app.query_one('#yaml-form').display
        await pilot.press('left')
        assert raw.has_focus and raw.has_class('selected') and app.editor.text == doc
        await pilot.press('right', 'enter')
        assert app.query_one('#yaml-tree').is_on_screen and form.has_class('selected')
        assert model.read_text() == doc and not app.session.history


@async_test
async def test_history_recall_refuses_running_query_and_f8_cancels_source_form(d1_source, d1_harness):
    from tests.test_query_grid_contracts import SqlGate, finish

    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    gate = SqlGate(d1_harness)
    async with app.run_test(size=(140, 46)) as pilot:
        app.editor.load_text('SELECT id FROM records ORDER BY id DESC LIMIT 1')
        await pilot.press('shift+f5')
        await finish(app, pilot)
        assert app.query_one('#results-table').raw_rows == ((3,),)
        entry, = session.history
        await pilot.press('ctrl+n')
        sql = "SELECT query_gate('in flight') AS pending"
        app.editor.load_text(sql)
        with gate:
            await pilot.press('f5')
            await gate.wait()
            tabs = app.query_one('#result-tabs', TabbedContent)
            assert await pilot.click(tabs.get_tab('tab-history'))
            history = app.query_one('#history-table')
            history.focus()
            await pilot.press('enter')
            assert 'Load history unavailable' in str(app.query_one('#status', Static).content)
            assert app.editor.text == sql and session.history == [entry]
        await finish(app, pilot)
        assert app.query_one('#results-table').raw_rows == (('in flight',),)
        await pilot.press('ctrl+o')
        assert app.screen.query_one('#add-source-title').is_on_screen
        await pilot.press('f8')
        assert not app.screen.query('#add-source-title') and session.source is d1_source
        assert [e.doc for e in session.history] == [sql, entry.doc] and app.editor.text == sql
