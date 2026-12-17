"""Native workbench routes whose meaning depends on the surface under the pointer or focus."""
from __future__ import annotations

import csv
import io

from textual.widgets import Button, Input, Log, RadioButton, Static, TabbedContent

from datapug.tui.app import DataPugApp
from datapug.tui.results import MIN_COLUMN_WIDTH, PlanTree, ResultsTable
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test
from tests.test_results import cell_offset, read_csv
from tests.toolbar_support import choose_run_mode


async def run(app, pilot, sql):
    app.editor.load_text(sql)
    await pilot.press('f5')
    await app.workers.wait_for_complete()
    await pilot.pause()
    return app.query_one('#results-table', ResultsTable)


async def copied(app, pilot, key='ctrl+c'):
    await pilot.press(key)
    return list(csv.reader(io.StringIO(app.clipboard, newline=''), delimiter='\t'))


@async_test
async def test_double_click_large_json_scrolls_inside_result_and_preserves_grid(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    sql = """SELECT id, ('{"key":"' || repeat('abcdefghij', 12000) || 'end-marker"}')::JSON AS payload
             FROM data WHERE id = 1"""
    async with app.run_test(size=(114, 36)) as pilot:
        grid = await run(app, pilot, sql)
        raw = grid.raw_rows[0][1]
        assert len(raw) > 100_000
        width = grid.ordered_columns[1].get_render_width(grid)
        screen = app.screen
        await pilot.click(grid, offset=cell_offset(grid, 0, 1), times=2)
        view = app.query_one('.cell-view')
        body = view.query_one(Log)
        assert app.screen is screen and grid.region.contains_region(view.region)
        assert body.has_focus and body.max_scroll_y > 0
        assert body.render_line(0).text.startswith('{"key":"')
        await pilot.press('end')
        await pilot.wait_for_animation()
        assert body.scroll_y == body.max_scroll_y
        assert 'end-marker' in ''.join(body.render_line(i).text.rstrip() for i in range(body.size.height))
        await pilot.press('ctrl+c', 'escape')
        assert app.clipboard == raw and not app.query('.cell-view')
        assert grid.has_focus and grid.selection_size == (1, 1) and grid.cursor_coordinate == (0, 1)
        assert grid.ordered_columns[1].get_render_width(grid) == width
        await pilot.click('#results-pin')
        pinned = app.query_one('#result-tabs', TabbedContent).active_pane.query_one(ResultsTable)
        await pilot.click(pinned, offset=cell_offset(pinned, 0, 0), times=2)
        assert app.query_one('.cell-view Log', Log).render_line(0).text.strip() == '1'
        await pilot.click(pinned, offset=cell_offset(pinned, 0, 1))
        assert not app.query('.cell-view') and pinned.has_focus
        assert [entry.doc for entry in session.history] == [sql]


@async_test
async def test_grid_pointer_corner_nonprimary_click_and_row_header_toggles(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(135, 44)) as pilot:
        grid = await run(app, pilot, 'SELECT id, label FROM data ORDER BY id')
        header = ['id', 'label']
        rows = [['1', 'alpha'], ['2', 'beta'], ['3', '']]
        await pilot.click(grid, offset=cell_offset(grid, -1, -1))
        assert await copied(app, pilot, 'super+c') == [header, *rows]
        # A context click over a real cell and a primary click below the buffer
        # must not silently turn the marked set into a one-cell payload.
        await pilot.click(grid, offset=cell_offset(grid, 1, 1), button=3)
        await pilot.click(grid, offset=(2, grid.content_size.height - 1))
        assert await copied(app, pilot) == [header, *rows]
        await pilot.click(grid, offset=cell_offset(grid, 1, -1), meta=True)
        assert await copied(app, pilot) == [header, rows[0], rows[2]]
        await pilot.click(grid, offset=cell_offset(grid, 1, -1), control=True)
        assert await copied(app, pilot) == [header, *rows]
        # Dragging across column headers copies whole fields, not just row zero.
        await pilot.mouse_down(grid, offset=cell_offset(grid, -1, 1))
        await pilot.hover(grid, offset=cell_offset(grid, -1, 0))
        await pilot.mouse_up(grid, offset=cell_offset(grid, -1, 0))
        assert await copied(app, pilot) == [header, *rows] and app.mouse_captured is None
        assert [entry.doc for entry in session.history] == ['SELECT id, label FROM data ORDER BY id']


@async_test
async def test_drag_header_divider_preserves_selection_and_tracks_original_column(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(145, 42)) as pilot:
        grid = await run(app, pilot, 'SELECT id AS "識別番号", label FROM data ORDER BY id')
        grid.focus()
        await pilot.press('right', 'shift+down')
        selection = await copied(app, pilot)
        assert selection == [['label'], ['alpha'], ['beta']]
        first, second = grid.ordered_columns
        original = first.get_render_width(grid)
        other = second.get_render_width(grid)
        x, y = cell_offset(grid, -1, 1)
        grip = (x - 1, y)
        assert grid.render_line(0).crop(x - 1, x).text == '│'
        await pilot.mouse_down(grid, offset=grip)
        await pilot.hover(grid, offset=(x + 6, y + 1))
        assert first.get_render_width(grid) == original + 7
        assert cell_offset(grid, 0, 1)[0] == x + 7
        await pilot.hover(grid, offset=(0, y))
        assert first.get_render_width(grid) == MIN_COLUMN_WIDTH + 2 * grid.cell_padding
        await pilot.mouse_up(grid, offset=(x + 2, y + 1))
        assert first.get_render_width(grid) == original + 3
        assert second.get_render_width(grid) == other and app.mouse_captured is None
        assert grid.cursor_coordinate == (1, 1) and await copied(app, pilot) == selection
        await pilot.click(grid, offset=cell_offset(grid, -1, 0))
        assert await copied(app, pilot) == [['識別番号'], ['1'], ['2'], ['3']]


@async_test
async def test_drag_scrolled_pinned_column_and_empty_header(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(110, 36)) as pilot:
        fields = ', '.join(f'id AS field_{i}' for i in range(18))
        original = await run(app, pilot, f'SELECT {fields} FROM data')
        await pilot.click('#results-pin')
        grid = app.query_one('#result-tabs', TabbedContent).active_pane.query_one(ResultsTable)
        grid.focus()
        await pilot.press('end')
        await pilot.wait_for_animation()
        assert grid.scroll_x > 0
        x, y = cell_offset(grid, -1, 17)
        before = grid.ordered_columns[16].get_render_width(grid)
        await pilot.mouse_down(grid, offset=(x - 1, y))
        await pilot.mouse_up(grid, offset=(x - 5, y))
        assert grid.ordered_columns[16].get_render_width(grid) == before - 4
        assert original.ordered_columns[16].get_render_width(original) == before
        assert grid.cursor_column == 17 and app.mouse_captured is None
        await pilot.click('#results-close')
        grid = await run(app, pilot, 'SELECT label FROM data WHERE false')
        assert grid.row_count == 0
        width = grid.ordered_columns[0].get_render_width(grid)
        x, y = cell_offset(grid, -1, 0)
        await pilot.mouse_down(grid, offset=(x + width - 1, y))
        await pilot.mouse_up(grid, offset=(x + width + 4, y))
        assert grid.ordered_columns[0].get_render_width(grid) == width + 5
        assert grid.selection_size == (0, 0) and app.mouse_captured is None


@async_test
async def test_grid_keyboard_navigation_stays_inside_native_buffer_through_layout_changes(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(default_rows=64)
    app = DataPugApp(session)
    sql = 'SELECT n, n+100 AS middle, n+200 AS last FROM range(100) t(n) ORDER BY n'
    async with app.run_test(size=(150, 42)) as pilot:
        grid = await run(app, pilot, sql)
        grid.focus()
        await pilot.press('end', 'ctrl+end', 'right', 'down', 'ctrl+c')
        assert grid.cursor_coordinate == (63, 2) and app.clipboard == '263'
        await pilot.press('home', 'left', 'ctrl+c')
        assert grid.cursor_coordinate == (63, 0) and app.clipboard == '63'
        await pilot.press('ctrl+home', 'up', 'pageup', 'ctrl+c')
        assert grid.cursor_coordinate == (0, 0) and app.clipboard == '0'
        for size in ((120, 36), (80, 24), (40, 10), (160, 50)):
            await pilot.resize_terminal(*size)
            await pilot.pause()
            assert grid.has_focus and grid.is_on_screen
            await pilot.press('pagedown', 'ctrl+c')
            assert 0 < grid.cursor_row < 64 and app.clipboard == str(grid.cursor_row)
            assert any(seg.style and seg.style.meta.get('row') == grid.cursor_row
                       and seg.style.meta.get('column') == 0 and seg.text.strip() == app.clipboard
                       for y in range(grid.content_size.height) for seg in grid.render_line(y))
            await pilot.press('pageup')
            assert grid.cursor_coordinate == (0, 0)
            assert grid.page_offset == 0 and 'Page 1' == str(app.query_one('#result-page-number', Static).content)
            if size == (40, 10):
                await pilot.press('ctrl+right')
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert grid.raw_rows[0][0] == 64 and grid.page_offset == 64
                assert any('64' in grid.render_line(y).text for y in range(grid.content_size.height))
                await pilot.press('ctrl+left')
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert grid.raw_rows[0][0] == 0 and grid.page_offset == 0
        await pilot.press('end', 'ctrl+space', 'shift+left', 'super+c')
        expected = [['middle', 'last'], *[[str(n + 100), str(n + 200)] for n in range(64)]]
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter='\t')) == expected
        await pilot.press('escape', 'home')
        for _ in range(6):
            await pilot.press('alt+left')
        minimum = grid.ordered_columns[0].get_render_width(grid)
        assert minimum == MIN_COLUMN_WIDTH + 2 * grid.cell_padding
        await pilot.press('alt+left')
        assert grid.ordered_columns[0].get_render_width(grid) == minimum
        await pilot.press('alt+right', 'ctrl+c')
        assert grid.ordered_columns[0].get_render_width(grid) == minimum + 2 and app.clipboard == '0'
        assert [entry.doc for entry in session.history] == [sql]


@async_test
async def test_find_cancel_and_absent_match_keep_exact_range_and_never_query(d1_source, d1_harness):
    app = DataPugApp(Session({d1_source.id: d1_source}))
    async with app.run_test(size=(123, 40)) as pilot:
        grid = await run(app, pilot, 'SELECT id,label FROM records ORDER BY id')
        requests = len(d1_harness.requests)
        grid.focus()
        await pilot.press('right', 'shift+down', 'f3')
        modal = app.screen
        modal.query_one('#buffer-query', Input).value = 'alpha'
        await pilot.press('escape')
        assert app.screen is not modal and grid.cursor_coordinate == (1, 1)
        await pilot.press('shift+f3')
        field = app.screen.query_one('#buffer-query', Input)
        assert field.value == ''
        field.value = 'absent from every cell'
        await pilot.press('enter', 'f3', 'shift+f3')
        assert grid.cursor_coordinate == (1, 1)
        assert await copied(app, pilot) == [['label'], ['alpha'], ['beta']]
        await pilot.press('ctrl+f')
        field = app.screen.query_one('#buffer-query', Input)
        assert field.value == 'absent from every cell'
        field.value = 'NULL'
        await pilot.press('enter')
        assert grid.cursor_coordinate == (2, 1)
        assert await copied(app, pilot) == [['label'], ['alpha'], ['beta']]
        assert len(d1_harness.requests) == requests


@async_test
async def test_export_full_with_rectangle_and_scope_change_revokes_overwrite(tmp_path, parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(132, 36)) as pilot:
        grid = await run(app, pilot, 'SELECT id, label FROM data ORDER BY id')
        grid.focus()
        await pilot.press('right', 'shift+down')
        assert await copied(app, pilot) == [['label'], ['alpha'], ['beta']]
        target = tmp_path / 'scope.csv'
        target.write_bytes(b'original\n')
        await pilot.click('#results-export')
        modal = app.screen
        destination = modal.query_one('#export-path', Input)
        cells = modal.query_one('#export-cells', RadioButton)
        rows = modal.query_one('#export-selected', RadioButton)
        overwrite = modal.query_one('#export-overwrite', Button)
        modal.query_one('#export-save', Button).active_effect_duration = 0
        full = modal.query_one('#export-full', RadioButton)
        assert full.value and destination.has_focus
        assert not modal.query_one('#export-summary').display
        for size in ((132, 36), (80, 24), (52, 18)):
            if size != (132, 36):
                await pilot.resize_terminal(*size)
                await pilot.pause()
            choices = list(modal.query(RadioButton))
            assert [choice.id for choice in choices if choice.is_on_screen] == [
                'export-full', 'export-cells', 'export-selected', 'export-all',
            ]
            assert all(choice.region.height == 1 for choice in choices)
            dialog = modal.query_one('#export-dialog')
            assert destination.content_size.width >= 25
            for control in ('path', 'browse', 'format', 'headings', 'headings-state', 'save', 'cancel'):
                widget = modal.query_one('#export-' + control)
                assert widget.is_on_screen and dialog.region.contains_region(widget.region)
            label = modal.query_one('#export-format #label')
            assert modal.get_widget_at(*label.region.center)[0] is label
            assert 'CSV' in label.render_line(0).text
            painted = [choice.render_line(0).text.strip() for choice in choices]
            assert [line[0] for line in painted] == ['●', '○', '○', '○']
            assert len({line.index('·') for line in painted}) == 1
            assert 'reruns query' in painted[0]
            assert 'Selected cells · label' in painted[1]
            assert 'Selected rows · all 2 fields' in ' '.join(painted[2].split())
        # Moving the keyboard cursor alone must not broaden the file.
        await pilot.press('tab', 'tab', 'down', 'space')
        assert cells.value and 'label' in str(modal.query_one('#export-summary', Static).content)
        await pilot.press('down')
        assert cells.render_line(0).text.startswith('●') and rows.render_line(0).text.startswith('○')
        await pilot.press('space')
        assert cells.render_line(0).text.startswith('○') and rows.render_line(0).text.startswith('●')
        await pilot.press('up', 'space')
        assert cells.value
        destination.value = str(target)
        await pilot.click('#export-save')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert overwrite.is_on_screen and target.read_bytes() == b'original\n'
        await pilot.click('#export-all')
        await pilot.pause()
        assert not overwrite.is_on_screen and target.read_bytes() == b'original\n'
        await pilot.click(rows)
        await pilot.pause()
        assert rows.value and not overwrite.is_on_screen
        assert '2 rows × all 2 fields' in str(modal.query_one('#export-summary', Static).content)
        await pilot.click('#export-save')
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.click('#export-overwrite')
        await app.workers.wait_for_complete()
        assert read_csv(target) == [['id', 'label'], ['1', 'alpha'], ['2', 'beta']]


@async_test
async def test_non_row_output_tabs_hide_grid_controls_and_keep_pinned_rows(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(135, 43)) as pilot:
        await run(app, pilot, 'SELECT 73 AS keep')
        tabs = app.query_one('#result-tabs', TabbedContent)
        controls = [app.query_one('#results-' + name, Button) for name in ('copy', 'export', 'pin', 'close')]
        assert all(button.is_on_screen for button in controls)
        assert not app.query_one('#result-pager').is_on_screen
        await pilot.click('#results-pin')
        pinned = tabs.active
        grid = tabs.get_pane(pinned).query_one(ResultsTable)
        assert not app.query_one('#result-pager').is_on_screen
        await pilot.click('#results-export')
        assert app.screen.query_one('#export-all', RadioButton).value
        assert not list(app.screen.query('#export-full'))
        await pilot.press('escape')
        for name in ('tab-sql', 'tab-history', 'tab-problems'):
            await pilot.click(tabs.get_tab(name))
            assert tabs.active == name and not any(button.is_on_screen for button in controls)
            assert not app.query_one('#result-pager').is_on_screen
            await pilot.press('ctrl+w')
            assert tabs.active == name and tabs.get_tab(pinned).is_on_screen
        await pilot.click(tabs.get_tab(pinned))
        grid.focus()
        await pilot.press('ctrl+right', 'ctrl+left', 'ctrl+c')
        assert app.clipboard == '73' and grid.page_offset == 0
        await pilot.click('#results-close')
        assert app.query_one('#results-table', ResultsTable).raw_rows == ((73,),)


@async_test
async def test_native_plan_output_scroll_keys_and_plan_only_controls(postgres_source):
    source = postgres_source
    source.con.execute('CREATE TEMP TABLE gesture_plan (payload text)')
    app = DataPugApp(Session({source.id: source}))
    sql = ' UNION ALL '.join(f"SELECT payload FROM gesture_plan WHERE payload = '{i:03d}{'x' * 180}'" for i in range(18))
    async with app.run_test(size=(120, 34)) as pilot:
        app.editor.load_text(sql)
        await choose_run_mode(app, pilot, 'explain')
        await app.workers.wait_for_complete()
        await pilot.pause()
        tree = app.query_one(PlanTree)
        assert tree.has_focus and 'ANALYZE off' in tree.root.label.plain
        assert not any(app.query_one('#results-' + key).is_on_screen for key in ('pin', 'copy', 'export'))
        assert app.query_one('#results-close').is_on_screen and not app.query_one('#result-pager').is_on_screen
        await pilot.press('home', 'left', 'pageup')
        await pilot.wait_for_scheduled_animations()
        assert tree.scroll_x == tree.scroll_y == 0
        await pilot.press('pagedown', 'pagedown', 'right')
        await pilot.wait_for_scheduled_animations()
        assert 0 < tree.scroll_y < tree.max_scroll_y and tree.scroll_x > 0
        await pilot.press('left')
        await pilot.wait_for_scheduled_animations()
        assert tree.scroll_x == 0
        await pilot.press('end')
        await pilot.wait_for_scheduled_animations()
        assert tree.scroll_y == tree.max_scroll_y
        await pilot.press('pageup', 'pageup')
        await pilot.wait_for_scheduled_animations()
        assert tree.scroll_y < tree.max_scroll_y
        await pilot.press('home')
        await pilot.wait_for_scheduled_animations()
        assert tree.scroll_y == tree.scroll_x == 0 and app.editor.text == sql and not app.session.history
        await pilot.press('ctrl+w')
        assert not list(app.query(PlanTree))


@async_test
async def test_native_actions_outside_click_and_busy_run_cannot_replay_draft(d1_source, d1_harness):
    from textual.widgets import OptionList
    from tests.test_query_grid_contracts import SqlGate

    gate = SqlGate(d1_harness)
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    async with app.run_test(size=(130, 38)) as pilot:
        shell = app.screen
        sql = 'SELECT query_gate(73)'
        app.editor.load_text(sql)
        run_button = app.query_one('#run-query', Button)
        assert not app.query_one('#run-arrow').is_on_screen
        await pilot.press('f10')
        menu = app.screen.query_one('#query-action-list', OptionList)
        menu.highlighted = menu.get_option_index('query-new')
        assert not menu.region.contains(0, 0)
        await pilot.click(offset=(0, 0))
        assert app.screen is shell and app.editor.text == sql and not session.history
        with gate:
            await pilot.click(run_button)
            await gate.wait()
            app.editor.load_text('DELETE FROM records')
            assert run_button.disabled
            await pilot.click(run_button)
            await pilot.press('f10')
            menu = app.screen.query_one('#query-action-list', OptionList)
            assert menu.get_option('query-new').disabled and menu.get_option('run-statement').disabled
            assert not menu.get_option('cancel-query').disabled
            await pilot.press('escape')
            assert app.editor.text == 'DELETE FROM records'
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one('#results-table', ResultsTable).raw_rows == ((73,),) and not run_button.disabled
        assert d1_harness.connection.execute('SELECT count(*) FROM records').fetchone() == (3,)
        assert [entry.doc for entry in session.history] == [sql]
