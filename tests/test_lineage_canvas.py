"""Pilot coverage of native cached lineage navigation, provenance and viewport drawing."""
from __future__ import annotations

import asyncio
from functools import wraps

import pytest
from textual import events, on
from textual.app import App, ComposeResult
from textual.widgets import Button, Input, OptionList, Static

from datapug_dbt.dbt_lineage import LineageGraph
from datapug_dbt.tui.lineage_canvas import DagView, LineageCanvas
from tests.test_dbt_lineage import analyzed, indexed, key


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


def cached_graph(tmp_path):
    index = indexed(tmp_path, {
        'stg_orders': "select id, name from {{ source('raw', 'orders') }}",
        'int_orders': "select id, name from {{ ref('stg_orders') }}",
        'fct_orders': "select id as order_id, name from {{ ref('int_orders') }}",
        'peer_orders': "select id, name from {{ ref('stg_orders') }}",
        'unrelated': 'select 9 as other',
    }, properties='''version: 2
sources:
  - name: raw
    tables:
      - name: orders
        columns:
          - {name: id, data_type: integer}
          - {name: name, data_type: varchar}
models:
  - name: stg_orders
    columns:
      - {name: id, data_type: integer}
      - {name: name, data_type: varchar}
  - name: int_orders
    columns:
      - {name: id, data_type: integer, data_tests: [not_null, unique]}
      - {name: name, data_type: varchar}
exposures:
  - name: dashboard
    type: dashboard
    owner: {name: analyst}
    depends_on: ["ref('fct_orders')"]
''')
    return LineageGraph(index, analyzed(index), (key(index, 'stg_orders'),))


class CanvasApp(App):
    def __init__(self, graph):
        super().__init__()
        self.graph = graph
        self.canvas = LineageCanvas()
        self.focus_events = []
        self.trace_events = []
        self.open_events = []
        self.action_events = []

    def compose(self) -> ComposeResult:
        yield self.canvas

    def on_mount(self):
        self.canvas.set_graph(self.graph)
        self.canvas.focus_view()

    @on(LineageCanvas.Focused)
    def record_focus(self, event):
        self.focus_events.append(event.key)

    @on(LineageCanvas.TraceChanged)
    def traced(self, event):
        self.trace_events.append((event.key, event.column))

    @on(LineageCanvas.OpenNode)
    def opened(self, event):
        self.open_events.append((event.key, event.split))

    @on(LineageCanvas.ActionRequested)
    def requested(self, event):
        self.action_events.append((event.key, event.action))


async def choose_view(app, pilot, command):
    assert await pilot.click('#lineage-view')
    menu = app.screen.query_one('#lineage-view-options', OptionList)
    assert not menu.get_option(command).disabled
    menu.highlighted = menu.get_option_index(command)
    await pilot.press('enter')
    await pilot.pause()


@async_test
async def test_keyboard_connected_navigation_siblings_and_open(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(140, 35)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        root = key(graph.index, 'stg_orders')
        assert canvas.focused_key == root
        assert not app.focus_events and not app.trace_events
        await pilot.press('right')
        assert canvas.focused_key in graph.downstream[root]
        assert app.focus_events == [canvas.focused_key]
        before = canvas.focused_key
        rank = canvas.graph_layout.boxes[before].rank
        siblings = canvas.graph_layout.ranks[rank]
        await pilot.press('j')
        assert canvas.focused_key == siblings[(siblings.index(before) + 1) % len(siblings)]
        await pilot.press('h')
        assert canvas.focused_key == root
        await pilot.press('enter', 'shift+enter')
        assert app.open_events == [(root, False), (root, True)]
        await pilot.press('shift+f10')
        assert app.action_events == [(root, 'menu')]
        await pilot.press('ctrl+w')
        assert app.action_events[-1] == (root, 'close')


@async_test
async def test_column_selection_trace_and_escape_restore_cards(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(140, 35)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        root = canvas.focused_key
        collapsed_height = canvas.graph_layout.boxes[root].height
        await pilot.press('c')
        assert canvas.graph_layout.boxes[root].height > collapsed_height
        assert canvas.selected_column == 'id'
        await pilot.press('j')
        assert canvas.selected_column == 'name'
        await pilot.press('k', 't')
        expected = graph.trace(root, 'id')
        assert canvas.trace == expected
        assert canvas.effective_expanded.issuperset(key for key, _ in expected.columns)
        assert app.trace_events[-1] == (root, 'id')
        assert canvas.query_one('#lineage-hop-controls').display
        await pilot.press('t')
        assert canvas.trace is None and canvas.selected_column == ''
        assert root in canvas.effective_expanded
        assert app.trace_events[-1] == (root, '')
        await pilot.press('j', 't', 'escape')
        assert canvas.trace is None and canvas.selected_column == ''
        assert not canvas.query_one('#lineage-hop-controls').display
        await pilot.press('c')
        assert canvas.graph_layout.boxes[root].height == collapsed_height


@async_test
async def test_trace_hop_bar_keeps_real_branch_edges_and_focuses_both_ports(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(145, 35)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        root = canvas.focused_key
        canvas.show_trace(root, 'id')
        await pilot.pause()
        trace = canvas.trace
        assert trace is not None
        pairs = {(edge.source_model, edge.target_model) for edge in trace.edges}
        assert (root, key(graph.index, 'int_orders')) in pairs
        assert (root, key(graph.index, 'peer_orders')) in pairs
        for position, edge in enumerate(trace.edges):
            canvas.hops.position = position
            canvas.hops.refresh()
            await pilot.pause()
            text = canvas.hops.render().plain
            assert graph.node(edge.source_model).display_name in text
            assert graph.node(edge.target_model).display_name in text
            canvas.hops.focus()
            await pilot.press('shift+enter')
            assert (canvas.focused_key, canvas.selected_column) == (edge.source_model, edge.source_col)
            canvas.hops.focus()
            await pilot.press('enter')
            assert (canvas.focused_key, canvas.selected_column) == (edge.target_model, edge.target_col)
            assert canvas.trace is trace
        assert not any(a == key(graph.index, 'peer_orders') and b == key(graph.index, 'int_orders') for a, b in pairs)


@async_test
async def test_search_centers_all_node_match_outside_selector(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(120, 32)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        assert canvas.apply_selector('stg_orders')
        target = key(graph.index, 'fct_orders')
        assert target not in canvas.visible_keys
        await pilot.press('slash', 'f', 'c', 't')
        options = canvas.query_one('#lineage-search-results', OptionList)
        assert 0 < options.option_count <= 12
        await pilot.press('enter')
        assert canvas.focused_key == target and target in canvas.visible_keys
        assert canvas.selector == 'stg_orders'
        assert canvas.view.has_focus
        assert not canvas.query_one('#lineage-search').display
        box = canvas.graph_layout.boxes[target]
        x, y = canvas.view.world_to_screen(box.x + box.width / 2, box.y + box.height / 2)
        assert x == pytest.approx(canvas.view.scrollable_content_region.width / 2)
        assert y == pytest.approx(canvas.view.scrollable_content_region.height / 2)
        await pilot.press('slash', 'escape')
        assert canvas.view.has_focus


@pytest.mark.parametrize('selector', ['+int_orders', 'int_orders+', '+int_orders+', '2+int_orders+1', 'All'])
@async_test
async def test_selector_depths_and_invalid_input_preserve_good_scope(tmp_path, selector):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(140, 30)) as pilot:
        canvas = app.canvas
        field = canvas.query_one('#lineage-selector', Input)
        field.value = selector
        field.focus()
        await pilot.press('enter')
        assert canvas.visible_keys == graph.select(selector)
        previous = canvas.graph_layout
        selected = canvas.visible_keys
        field.value = '++not-a-selector'
        field.focus()
        await pilot.press('enter')
        assert canvas.graph_layout is previous and canvas.visible_keys == selected
        assert canvas.query_one('#lineage-status').has_class('error')
        assert 'Invalid selector' in str(canvas.query_one('#lineage-status', Static).content)


@async_test
async def test_resource_toggles_and_expand_all(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(160, 32)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        assert graph.test_nodes and not canvas.visible_keys.intersection(graph.test_nodes)
        assert any(graph.node(key).kind == 'source' for key in canvas.visible_keys)
        assert any(graph.node(key).kind == 'exposure' for key in canvas.visible_keys)
        await choose_view(app, pilot, 'tests')
        assert canvas.visible_keys.issuperset(graph.test_nodes)
        for source, target in canvas.graph_layout.edges:
            if target in graph.test_nodes:
                assert (source, target) in graph.test_edges
        await choose_view(app, pilot, 'sources')
        assert all(graph.node(key).kind != 'source' for key in canvas.visible_keys)
        await choose_view(app, pilot, 'exposures')
        assert all(graph.node(key).kind != 'exposure' for key in canvas.visible_keys)
        await choose_view(app, pilot, 'columns')
        assert canvas.effective_expanded == canvas.visible_keys
        assert all(canvas.graph_layout.boxes[key].height == max(3, len(graph.node(key).columns) + 2) for key in canvas.visible_keys)
        await choose_view(app, pilot, 'columns')
        assert not canvas.effective_expanded
        assert all(box.height == 3 for box in canvas.graph_layout.boxes.values())
        await choose_view(app, pilot, 'tests')
        assert not canvas.visible_keys.intersection(graph.test_nodes)


@async_test
async def test_cached_refresh_preserves_camera_scope_and_never_notifies(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(140, 32)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        canvas.apply_selector('+int_orders+')
        canvas.show_trace(key(graph.index, 'int_orders'), 'id')
        moved_key = key(graph.index, 'int_orders')
        canvas.move_node(moved_key, 7.5, -3.25)
        moved_box = canvas.graph_layout.boxes[moved_key]
        await pilot.press('shift+right', 'minus')
        await pilot.pause()
        camera = canvas.view.camera_x, canvas.view.camera_y, canvas.view.zoom
        focused, traced = list(app.focus_events), list(app.trace_events)
        canvas.set_graph(graph)
        assert canvas.graph_layout.boxes[moved_key] == moved_box
        fresh = LineageGraph(graph.index, analyzed(graph.index), graph.roots, limited=True)
        canvas.set_graph(fresh)
        await pilot.pause()
        assert (canvas.view.camera_x, canvas.view.camera_y, canvas.view.zoom) == camera
        assert canvas.graph_layout.boxes[moved_key] == moved_box
        assert canvas.selector == '+int_orders+'
        assert canvas.trace == fresh.trace(key(graph.index, 'int_orders'), 'id')
        assert app.focus_events == focused and app.trace_events == traced
        assert 'partial evidence' in str(canvas.query_one('#lineage-trace-label', Static).content)


@async_test
async def test_clear_revokes_search_trace_and_stale_actions(tmp_path):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(140, 32)) as pilot:
        canvas = app.canvas
        await pilot.press('c', 't', 'slash')
        assert canvas.trace is not None
        canvas.clear()
        await pilot.pause()
        assert canvas.graph is None and canvas.graph_layout is None and canvas.trace is None
        assert not canvas.visible_keys and not canvas.focused_key and not canvas.selected_column
        assert not canvas.query_one('#lineage-search').display
        assert canvas.query_one('#lineage-search-results', OptionList).option_count == 0
        assert canvas.query_one('#lineage-actions', Button).disabled
        before = len(app.open_events), len(app.action_events)
        canvas.focus_view()
        await pilot.press('enter', 'shift+enter', 'shift+f10', 't', 'c', 'slash')
        assert (len(app.open_events), len(app.action_events)) == before
        assert all(not canvas.view.render_line(y).text.strip() for y in range(canvas.view.size.height))
        assert canvas.view.max_scroll_x == canvas.view.max_scroll_y == 0
        assert canvas.view.scroll_x == canvas.view.scroll_y == 0


@async_test
async def test_pan_zoom_fit_and_mouse_anchor(tmp_path):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(140, 34)) as pilot:
        canvas = app.canvas
        view = canvas.view
        await pilot.pause()
        original = view.camera_x, view.camera_y
        await pilot.press('shift+right', 'shift+down')
        assert view.camera_x > original[0] and view.camera_y > original[1]
        size = view.scrollable_content_region.size
        center = view.screen_to_world(size.width / 2, size.height / 2)
        await pilot.press('plus')
        assert view.zoom > 1
        assert view.screen_to_world(size.width / 2, size.height / 2) == pytest.approx(center)
        anchor = view.screen_to_world(17, 6)
        view.post_message(events.MouseScrollUp(view, 17, 6, 0, 0, 0, False, False, True))
        await pilot.pause()
        assert view.screen_to_world(17, 6) == pytest.approx(anchor)
        before = view.camera_x
        view.post_message(events.MouseScrollDown(view, 17, 6, 0, 0, 0, True, False, False))
        await pilot.pause()
        assert view.camera_x > before
        before = view.camera_x
        view.post_message(events.MouseScrollLeft(view, 17, 6, 0, 0, 0, False, False, False))
        await pilot.pause()
        assert view.camera_x < before
        await pilot.press('0')
        assert view.zoom == 1
        await pilot.press('f')
        assert 0.15 <= view.zoom <= 1
        assert canvas.graph_layout.width * view.zoom <= size.width
        assert canvas.graph_layout.height * view.zoom <= size.height


@async_test
async def test_mouse_columns_menu_drag_and_native_curve_cells(tmp_path):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(160, 36)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        canvas.apply_selector('stg_orders+1')
        canvas.view.action_fit()
        await pilot.pause()
        strips = [canvas.view.render_line(y).text for y in range(canvas.view.size.height)]
        assert any('\u2800' < character <= '\u28ff' for row in strips for character in row)
        canvas.view.action_reset()
        await pilot.press('c')
        root = canvas.focused_key
        box = canvas.graph_layout.boxes[root]
        x, y = canvas.view.world_to_screen(box.x + 3, box.y + 1.5)
        await pilot.click('#lineage-dag', offset=(int(x), int(y)))
        assert canvas.trace == canvas.graph.trace(root, 'id')
        assert app.trace_events[-1] == (root, 'id')
        box = canvas.graph_layout.boxes[root]
        x, y = canvas.view.world_to_screen(box.x + 3, box.y + 0.5)
        canvas.view.post_message(events.Click(canvas.view, x, y, 0, 0, 3, False, False, False))
        await pilot.pause()
        assert app.action_events[-1] == (root, 'menu')
        before = canvas.view.camera_x, canvas.view.camera_y
        canvas.view.post_message(events.MouseDown(canvas.view, 1, 1, 0, 0, 1, False, False, False, 10, 10))
        canvas.view.post_message(events.MouseMove(canvas.view, 5, 3, 4, 2, 1, False, False, False, 14, 12))
        canvas.view.post_message(events.MouseUp(canvas.view, 5, 3, 0, 0, 1, False, False, False, 14, 12))
        await pilot.pause()
        assert canvas.view.camera_x < before[0] and canvas.view.camera_y < before[1]
        assert app.mouse_captured is None


@async_test
async def test_large_graph_culls_offscreen_cards_and_keeps_search_usable(tmp_path):
    models = {'root': 'select 1 as id'}
    models.update({f'leaf_{i:03}': "select id from {{ ref('root') }}" for i in range(180)})
    index = indexed(tmp_path, models)
    graph = LineageGraph(index, {}, (key(index, 'leaf_090'),))
    app = CanvasApp(graph)
    async with app.run_test(size=(100, 25)) as pilot:
        canvas, view = app.canvas, app.canvas.view
        await pilot.pause()
        assert len(canvas.visible_keys) == 181
        size = view.scrollable_content_region.size
        strips = [view.render_line(y) for y in range(size.height)]
        assert canvas.focused_key in view.rendered_nodes
        assert len(view.rendered_nodes) < 15
        assert all(strip.cell_length == size.width for strip in strips)
        assert len(view._frame) == size.height
        assert len(list(canvas.query(DagView))) == 1
        await pilot.press('f')
        assert view.zoom >= 0.15
        await pilot.press('slash')
        search = canvas.query_one('#lineage-search', Input)
        search.value = 'leaf179'
        await pilot.pause()
        assert canvas.query_one('#lineage-search-results', OptionList).option_count <= 12
        await pilot.press('enter', '0')
        assert canvas.focused_key == key(index, 'leaf_179')
        assert canvas.focused_key in view.rendered_nodes
        assert any('leaf_179' in view.render_line(y).text for y in range(view.size.height))


@async_test
async def test_tall_expanded_card_keeps_keyboard_column_selection_visible(tmp_path):
    index = indexed(tmp_path, {'wide': 'select ' + ', '.join(f'{i} as c{i:03}' for i in range(60))})
    graph = LineageGraph(index, analyzed(index), (key(index, 'wide'),))
    app = CanvasApp(graph)
    async with app.run_test(size=(100, 22)) as pilot:
        canvas = app.canvas
        await pilot.press('c')
        assert canvas.selected_column == 'c000'
        assert any('c000' in canvas.view.render_line(y).text for y in range(canvas.view.size.height))
        await pilot.press('k')
        assert canvas.selected_column == 'c059'
        assert any('c059' in canvas.view.render_line(y).text for y in range(canvas.view.size.height))
        await pilot.press('t')
        assert canvas.trace.columns == frozenset({(key(index, 'wide'), 'c059')})
        assert any('c059' in canvas.view.render_line(y).text for y in range(canvas.view.size.height))


@pytest.mark.parametrize('zoom', [0.8, 1.0, 1.25, 1.75])
@async_test
async def test_fractional_camera_column_center_click_matches_displayed_port(tmp_path, zoom):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(140, 32)) as pilot:
        canvas = app.canvas
        await pilot.press('c')
        root = canvas.focused_key
        box = canvas.graph_layout.boxes[root]
        view = canvas.view
        view.zoom = zoom
        view.camera_x = box.x - 4.25
        view.camera_y = box.y - 5.6
        view.invalidate()
        await pilot.pause()
        x, y = view.world_to_screen(box.x + 3, box.y + 1.5)
        assert 'id' in view.render_line(int(y)).text
        await pilot.click('#lineage-dag', offset=(int(x), int(y)))
        assert (canvas.focused_key, canvas.selected_column) == (root, 'id')
        assert canvas.trace == canvas.graph.trace(root, 'id')
        assert app.trace_events[-1] == (root, 'id')


@async_test
async def test_linear_hop_bar_shows_ordered_chain_and_clicks_middle_column(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(145, 35)) as pilot:
        canvas = app.canvas
        canvas.show_trace(key(graph.index, 'fct_orders'), 'order_id')
        await pilot.pause()
        trace = canvas.trace
        line = canvas.hops.render().plain.splitlines()[0]
        assert line == 'raw.orders.id → stg_orders.id → int_orders.id → fct_orders.order_id'
        await pilot.click('#lineage-hops', offset=(line.index('stg_orders.id') + 2, 0))
        assert (canvas.focused_key, canvas.selected_column) == (key(graph.index, 'stg_orders'), 'id')
        assert canvas.trace is trace
        assert app.trace_events == [(key(graph.index, 'fct_orders'), 'order_id')]


@async_test
async def test_long_linear_hop_bar_windows_every_real_edge(tmp_path):
    models = {'model_000': 'select 1 as id'}
    models.update({f'model_{i:03}': "select id from {{ ref('model_%03d') }}" % (i - 1) for i in range(1, 10)})
    index = indexed(tmp_path, models)
    graph = LineageGraph(index, analyzed(index), (key(index, 'model_009'),))
    app = CanvasApp(graph)
    async with app.run_test(size=(65, 25)) as pilot:
        canvas = app.canvas
        canvas.show_trace(key(index, 'model_009'), 'id')
        canvas.hops.focus()
        await pilot.pause()
        for position in range(9):
            line = canvas.hops.render().plain.splitlines()[0]
            assert f'model_{position:03}.id → model_{position + 1:03}.id' in line
            if position < 8:
                await pilot.press('right')
        await pilot.press('enter')
        assert (canvas.focused_key, canvas.selected_column) == (key(index, 'model_009'), 'id')


@async_test
async def test_columns_on_draws_table_labeled_border_around_columns_and_off_shows_table_only(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(150, 35)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        root = canvas.focused_key
        # Columns OFF: table name sits inside a compact 3-row box without column rows.
        box = canvas.graph_layout.boxes[root]
        assert box.height == 3
        off_lines = [canvas.view.render_line(y).text for y in range(canvas.view.size.height)]
        assert any('│ stg_orders' in line for line in off_lines)
        assert not any('╭─ stg_orders' in line for line in off_lines)

        # Columns ON: top border is labeled with the table name and encloses the columns.
        await choose_view(app, pilot, 'columns')
        await pilot.pause()
        assert canvas.columns is True and canvas.view.zoom >= 1.0
        on_lines = [canvas.view.render_line(y).text for y in range(canvas.view.size.height)]
        assert any('╭› stg_orders' in line for line in on_lines)
        assert any('│ id' in line for line in on_lines)
        assert any('│ name' in line for line in on_lines)


@async_test
async def test_lineage_search_and_selector_suggest_sources_models_tests_and_columns(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(150, 35)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        # Top selector bar intellisense suggests models, sources, tests (even with Tests Off), and columns.
        selector = canvas.query_one('#lineage-selector', Input)
        selector.focus()
        selector.value = 'order_id'
        await pilot.pause()
        sel_opts = canvas.query_one('#lineage-selector-results', OptionList)
        assert sel_opts.display and sel_opts.option_count > 0
        assert any('[COL]' in str(sel_opts.get_option_at_index(i).prompt) and 'order_id' in str(sel_opts.get_option_at_index(i).prompt)
                   for i in range(sel_opts.option_count))
        await pilot.press('tab')
        await pilot.pause()
        assert canvas.trace is not None and canvas.selected_column == 'order_id'

        # `/` overlay search includes sources, models, tests (even when Tests Off), and columns.
        assert not canvas.tests
        await pilot.press('slash')
        search = canvas.query_one('#lineage-search', Input)
        search.value = 'not_null'
        await pilot.pause()
        results = canvas.query_one('#lineage-search-results', OptionList)
        assert results.option_count > 0
        assert any('[TST]' in str(results.get_option_at_index(i).prompt) for i in range(results.option_count))
        await pilot.press('enter')
        await pilot.pause()
        assert canvas.focused_key in graph.test_nodes
        assert canvas.trace == graph.trace(key(graph.index, 'fct_orders'), 'order_id')

        # First Escape clears an active trace; second Escape with no trace active requests close.
        await pilot.pause()
        assert canvas.trace is not None
        await pilot.press('escape')
        assert canvas.trace is None
        await pilot.press('escape')
        assert app.action_events[-1][1] == 'close'
        before = len(app.action_events)
        await pilot.click('#lineage-close')
        assert len(app.action_events) == before + 1 and app.action_events[-1][1] == 'close'
        canvas.clear()
        await pilot.pause()
        assert not canvas.query_one('#lineage-close', Button).disabled
        await pilot.click('#lineage-close')
        assert len(app.action_events) == before + 2 and app.action_events[-1][1] == 'close'


@async_test
async def test_clicking_node_card_highlights_predecessor_and_successor_edges(tmp_path):
    from math import floor

    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(180, 40)) as pilot:
        canvas = app.canvas
        view = canvas.view
        await pilot.pause()
        view.action_fit()
        await pilot.pause()

        raw_orders = next(k for k, node in graph.nodes.items() if node.kind == 'source')
        stg_orders = key(graph.index, 'stg_orders')
        int_orders = key(graph.index, 'int_orders')
        fct_orders = key(graph.index, 'fct_orders')
        peer_orders = key(graph.index, 'peer_orders')

        pred_style = view.get_component_rich_style('dag-pred-edge')
        succ_style = view.get_component_rich_style('dag-succ-edge')
        muted_style = view.get_component_rich_style('dag-muted')
        assert len({pred_style, succ_style, muted_style}) == 3

        def edge_midpoint_cell(source: str, target: str):
            cubics = next(c for s, t, c, traced in canvas._routes if (s, t, traced) == (source, target, False))
            cubic = cubics[len(cubics) // 2]
            wx = (cubic.x0 + 3 * cubic.x1 + 3 * cubic.x2 + cubic.x3) / 8
            wy = (cubic.y0 + 3 * cubic.y1 + 3 * cubic.y2 + cubic.y3) / 8
            sx, sy = view.world_to_screen(wx, wy)
            cx, cy = floor(sx), floor(sy)
            strip = view.render_line(cy)
            col = 0
            for segment in strip:
                for ch in segment.text:
                    if col == cx:
                        return ch, segment.style
                    col += 1
            raise AssertionError(f'cell ({cx}, {cy}) out of bounds')

        def click_card_coords(node_key: str, *, row_offset: float = 0.5):
            box = canvas.graph_layout.boxes[node_key]
            sx, sy = view.world_to_screen(box.x + 3, box.y + row_offset)
            return int(sx), int(sy)

        # Click int_orders: full upstream chain (raw->stg, stg->int) highlighted as pred,
        # full downstream chain (int->fct) highlighted as succ, unrelated sibling branch (stg->peer) muted.
        await pilot.click('#lineage-dag', offset=click_card_coords(int_orders))
        await pilot.pause()
        assert canvas.focused_key == int_orders

        ch_pred, st_pred = edge_midpoint_cell(stg_orders, int_orders)
        ch_pred_up, st_pred_up = edge_midpoint_cell(raw_orders, stg_orders)
        ch_succ, st_succ = edge_midpoint_cell(int_orders, fct_orders)
        ch_other_sib, st_other_sib = edge_midpoint_cell(stg_orders, peer_orders)
        assert '\u2800' < ch_pred <= '\u28ff' and st_pred == pred_style
        assert '\u2800' < ch_pred_up <= '\u28ff' and st_pred_up == pred_style
        assert '\u2800' < ch_succ <= '\u28ff' and st_succ == succ_style
        assert '\u2800' < ch_other_sib <= '\u28ff' and st_other_sib == muted_style

        # Click stg_orders: raw->stg is pred; entire downstream tree (stg->int, int->fct, stg->peer) is succ.
        await pilot.click('#lineage-dag', offset=click_card_coords(stg_orders))
        await pilot.pause()
        assert canvas.focused_key == stg_orders

        assert edge_midpoint_cell(raw_orders, stg_orders)[1] == pred_style
        assert edge_midpoint_cell(stg_orders, int_orders)[1] == succ_style
        assert edge_midpoint_cell(int_orders, fct_orders)[1] == succ_style
        assert edge_midpoint_cell(stg_orders, peer_orders)[1] == succ_style

        # Click peer_orders: raw->stg and stg->peer are pred; unrelated int->fct and stg->int are muted.
        await pilot.click('#lineage-dag', offset=click_card_coords(peer_orders))
        await pilot.pause()
        assert canvas.focused_key == peer_orders

        assert edge_midpoint_cell(raw_orders, stg_orders)[1] == pred_style
        assert edge_midpoint_cell(stg_orders, peer_orders)[1] == pred_style
        assert edge_midpoint_cell(stg_orders, int_orders)[1] == muted_style
        assert edge_midpoint_cell(int_orders, fct_orders)[1] == muted_style

        # Card borders move the cursor without replacing the value path with model ancestry.
        canvas.show_trace(stg_orders, 'id')
        await pilot.pause()
        assert canvas.trace is not None
        view.action_fit()
        await pilot.pause()
        camera_before = (view.camera_x, view.camera_y)
        await pilot.click('#lineage-dag', offset=click_card_coords(int_orders, row_offset=0.5))
        await pilot.pause()
        assert canvas.focused_key == int_orders
        assert canvas.trace == graph.trace(stg_orders, 'id') and canvas.selected_column == 'id'
        assert (view.camera_x, view.camera_y) == camera_before
        await pilot.press('t')
        assert canvas.trace is None
        assert edge_midpoint_cell(raw_orders, stg_orders)[1] == pred_style
        assert edge_midpoint_cell(stg_orders, int_orders)[1] == pred_style
        assert edge_midpoint_cell(int_orders, fct_orders)[1] == succ_style
        assert edge_midpoint_cell(stg_orders, peer_orders)[1] == muted_style

        # Keyboard navigation also keeps the value path until the user ends it.
        canvas.show_trace(stg_orders, 'id')
        await pilot.pause()
        assert canvas.trace is not None
        view.action_fit()
        await pilot.pause()
        await pilot.press('left')
        await pilot.pause()
        assert canvas.focused_key == raw_orders
        assert canvas.trace == graph.trace(stg_orders, 'id')
        assert await pilot.click('#lineage-end-trace')
        assert canvas.trace is None
        assert edge_midpoint_cell(raw_orders, stg_orders)[1] == succ_style
        assert edge_midpoint_cell(stg_orders, int_orders)[1] == succ_style
        assert edge_midpoint_cell(int_orders, fct_orders)[1] == succ_style


@async_test
async def test_zero_hop_column_click_keeps_node_predecessor_and_successor_highlights(tmp_path):
    from math import floor

    index = indexed(tmp_path, {
        'stg_a': 'select 1 as id',
        'int_b': "select id, 42 as computed_flag from {{ ref('stg_a') }}",
        'fct_c': "select id from {{ ref('int_b') }}",
    })
    graph = LineageGraph(index, analyzed(index), (key(index, 'int_b'),))
    app = CanvasApp(graph)
    async with app.run_test(size=(160, 36)) as pilot:
        canvas, view = app.canvas, app.canvas.view
        await pilot.pause()
        await choose_view(app, pilot, 'columns')
        await pilot.pause()
        view.action_fit()
        await pilot.pause()

        stg_a, int_b, fct_c = key(index, 'stg_a'), key(index, 'int_b'), key(index, 'fct_c')
        pred_style = view.get_component_rich_style('dag-pred-edge')
        succ_style = view.get_component_rich_style('dag-succ-edge')

        # Click the computed_flag column row (0 column hops): pred/succ edges must still highlight.
        box = canvas.graph_layout.boxes[int_b]
        sx, sy = view.world_to_screen(box.x + 3, box.y + 2.5)
        await pilot.click('#lineage-dag', offset=(int(sx), int(sy)))
        await pilot.pause()
        assert canvas.focused_key == int_b
        assert canvas.selected_column == 'computed_flag'
        assert canvas.trace is not None and not canvas.trace.edges

        def midpoint_style(source: str, target: str):
            cubics = next(c for s, t, c, traced in canvas._routes if (s, t, traced) == (source, target, False))
            cubic = cubics[len(cubics) // 2]
            wx = (cubic.x0 + 3 * cubic.x1 + 3 * cubic.x2 + cubic.x3) / 8
            wy = (cubic.y0 + 3 * cubic.y1 + 3 * cubic.y2 + cubic.y3) / 8
            px, py = view.world_to_screen(wx, wy)
            cx, cy = floor(px), floor(py)
            col = 0
            for segment in view.render_line(cy):
                for ch in segment.text:
                    if col == cx:
                        return ch, segment.style
                    col += 1
            raise AssertionError(f'cell ({cx}, {cy}) out of bounds')

        ch_up, st_up = midpoint_style(stg_a, int_b)
        ch_down, st_down = midpoint_style(int_b, fct_c)
        assert '\u2800' < ch_up <= '\u28ff' and st_up == pred_style
        assert '\u2800' < ch_down <= '\u28ff' and st_down == succ_style


@async_test
async def test_ctrl_click_opens_node_and_menu_trigger_opens_node_menu(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(180, 40)) as pilot:
        canvas, view = app.canvas, app.canvas.view
        await pilot.pause()
        view.action_fit()
        await pilot.pause()

        raw_orders = next(k for k, node in graph.nodes.items() if node.kind == 'source')
        int_orders = key(graph.index, 'int_orders')

        # Ctrl+click on a model card emits OpenNode without dragging or tracing.
        box = canvas.graph_layout.boxes[int_orders]
        sx, sy = view.world_to_screen(box.x + 3, box.y + 1.5)
        await pilot.click('#lineage-dag', offset=(int(sx), int(sy)), control=True)
        await pilot.pause()
        assert app.open_events[-1] == (int_orders, False)
        assert canvas.trace is None

        # Ctrl+click on a source card emits OpenNode for the source too.
        src_box = canvas.graph_layout.boxes[raw_orders]
        sx, sy = view.world_to_screen(src_box.x + 3, src_box.y + 1.5)
        await pilot.click('#lineage-dag', offset=(int(sx), int(sy)), control=True)
        await pilot.pause()
        assert app.open_events[-1] == (raw_orders, False)

        # Clicking the ⋮ menu icon on any card (collapsed and expanded) focuses it and opens its menu.
        off_lines = [view.render_line(y).text for y in range(view.size.height)]
        assert any('⋮' in line for line in off_lines)
        menu_pos = view.menu_screen_offset(int_orders)
        assert menu_pos is not None
        await pilot.click('#lineage-dag', offset=menu_pos)
        await pilot.pause()
        assert canvas.focused_key == int_orders
        assert app.action_events[-1] == (int_orders, 'menu')

        # Keyboard shortcut 'm' also opens the focused node menu.
        before = len(app.action_events)
        await pilot.press('m')
        await pilot.pause()
        assert len(app.action_events) == before + 1 and app.action_events[-1] == (int_orders, 'menu')

        # With Columns ON, ⋮ moves to the top border and remains clickable.
        await choose_view(app, pilot, 'columns')
        await pilot.pause()
        view.action_fit()
        await pilot.pause()
        expanded_pos = view.menu_screen_offset(int_orders)
        assert expanded_pos is not None
        before = len(app.action_events)
        await pilot.click('#lineage-dag', offset=expanded_pos)
        await pilot.pause()
        assert len(app.action_events) == before + 1 and app.action_events[-1] == (int_orders, 'menu')


@async_test
async def test_dragging_node_box_survives_refresh_and_filtering_until_reset(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(180, 40)) as pilot:
        canvas, view = app.canvas, app.canvas.view
        await pilot.pause()
        view.action_fit()
        await pilot.pause()

        stg_orders = key(graph.index, 'stg_orders')
        int_orders = key(graph.index, 'int_orders')
        fct_orders = key(graph.index, 'fct_orders')
        original_box = canvas.graph_layout.boxes[int_orders]
        other_box = canvas.graph_layout.boxes[stg_orders]
        camera_before = (view.camera_x, view.camera_y)

        # Drag int_orders box by (+10, +5) screen cells.
        sx, sy = view.world_to_screen(original_box.x + 4, original_box.y + 1.5)
        start_x, start_y = int(sx), int(sy)
        screen_x = view.region.x + start_x
        screen_y = view.region.y + start_y
        view.post_message(events.MouseDown(view, start_x, start_y, 0, 0, 1, False, False, False, screen_x, screen_y))
        view.post_message(events.MouseMove(view, start_x + 10, start_y + 5, 10, 5, 1, False, False, False, screen_x + 10, screen_y + 5))
        view.post_message(events.MouseUp(view, start_x + 10, start_y + 5, 0, 0, 1, False, False, False, screen_x + 10, screen_y + 5))
        await pilot.pause()

        moved_box = canvas.graph_layout.boxes[int_orders]
        assert moved_box.x == pytest.approx(original_box.x + 10 / view.zoom)
        assert moved_box.y == pytest.approx(original_box.y + 5 / view.zoom)
        assert canvas.graph_layout.boxes[stg_orders] == other_box
        assert (view.camera_x, view.camera_y) == camera_before
        assert app.mouse_captured is None

        # Incident routes now attach to the moved box's ports.
        in_cubics = next(c for s, t, c, tr in canvas._routes if (s, t, tr) == (stg_orders, int_orders, False))
        out_cubics = next(c for s, t, c, tr in canvas._routes if (s, t, tr) == (int_orders, fct_orders, False))
        assert (in_cubics[-1].x3, in_cubics[-1].y3) == pytest.approx((moved_box.x, moved_box.y + 1.5))
        assert (out_cubics[0].x0, out_cubics[0].y0) == pytest.approx((moved_box.x + moved_box.width, moved_box.y + 1.5))

        # Filtering nodes in or out must preserve the card's world position.
        assert canvas.apply_selector('int_orders')
        filtered = canvas.graph_layout.boxes[int_orders]
        assert (filtered.x, filtered.y) == (moved_box.x, moved_box.y)
        await choose_view(app, pilot, 'tests')
        await choose_view(app, pilot, 'tests')
        assert canvas.apply_selector('All')
        await pilot.pause()
        assert canvas.graph_layout.boxes[int_orders] == moved_box
        await choose_view(app, pilot, 'reset-layout')
        assert canvas.graph_layout.boxes[int_orders] == original_box
        assert not canvas._box_offsets

        # Publishing fresh metadata preserves a manually positioned card.
        canvas.move_node(int_orders, 12.0, -4.0)
        moved_box = canvas.graph_layout.boxes[int_orders]
        assert moved_box.x == pytest.approx(original_box.x + 12.0)
        fresh = LineageGraph(graph.index, analyzed(graph.index), graph.roots)
        canvas.set_graph(fresh)
        await pilot.pause()
        assert canvas.graph_layout.boxes[int_orders] == moved_box
        in_cubics = next(c for s, t, c, tr in canvas._routes if (s, t, tr) == (stg_orders, int_orders, False))
        assert (in_cubics[-1].x3, in_cubics[-1].y3) == pytest.approx((moved_box.x, moved_box.y + 1.5))

        # A real workspace reset must not leak offsets into a new graph with the same keys.
        canvas.clear()
        canvas.set_graph(fresh)
        await pilot.pause()
        assert canvas.graph_layout.boxes[int_orders] == original_box
        assert not canvas._box_offsets


@async_test
async def test_scrollbars_drag_and_page_without_losing_the_graph(tmp_path):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(100, 26)) as pilot:
        canvas, view = app.canvas, app.canvas.view
        await pilot.pause()
        horizontal, vertical = view.horizontal_scrollbar, view.vertical_scrollbar
        assert horizontal.is_on_screen and vertical.is_on_screen
        view.scroll_to(0, 0, animate=False)
        await pilot.pause()
        start = view.camera_x, view.camera_y
        for bar, end in ((horizontal, (horizontal.size.width - 1, 0)),
                         (vertical, (0, vertical.size.height - 1))):
            await pilot.mouse_down(bar, offset=(0, 0))
            assert app.mouse_captured is bar
            await pilot.hover(bar, offset=end)
            await pilot.mouse_up(bar, offset=end)
            await pilot.wait_for_scheduled_animations()
        assert view.camera_x > start[0] and view.camera_y > start[1]
        assert view.scroll_x == view.max_scroll_x and view.scroll_y == view.max_scroll_y
        assert view.has_focus and not app.open_events and not app.action_events

        # Neither keyboard/wheel pan nor a background drag can escape the scroll range.
        edge = view.camera_x, view.camera_y
        view.action_pan(1_000_000, 1_000_000)
        assert (view.camera_x, view.camera_y) == edge
        await pilot.click(horizontal, offset=(0, 0))
        await pilot.wait_for_scheduled_animations()
        await pilot.click(vertical, offset=(0, 0))
        await pilot.wait_for_scheduled_animations()
        assert view.camera_x < edge[0] and view.camera_y < edge[1]
        view.action_pan(-1_000_000, -1_000_000)
        assert view.scroll_x == view.scroll_y == 0
        edge = view.camera_x, view.camera_y
        view.action_pan(-1_000_000, -1_000_000)
        assert (view.camera_x, view.camera_y) == edge
        await pilot.press('f')
        assert set(view.rendered_nodes) == canvas.visible_keys


@async_test
async def test_scroll_range_tracks_moved_nodes_zoom_resize_and_filtered_graph(tmp_path):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(120, 30)) as pilot:
        canvas, view = app.canvas, app.canvas.view
        await pilot.pause()
        key = canvas.focused_key
        original_range = view.max_scroll_x, view.max_scroll_y
        canvas.move_node(key, -400, -200)
        view.center_node(key)
        await pilot.pause()
        assert view.max_scroll_x > original_range[0] and view.max_scroll_y > original_range[1]
        assert key in view.rendered_nodes
        before_zoom = view.max_scroll_x, view.max_scroll_y
        await pilot.press('plus')
        assert view.max_scroll_x > before_zoom[0] and view.max_scroll_y > before_zoom[1]
        await pilot.resize_terminal(80, 22)
        await pilot.press('0')
        assert key in view.rendered_nodes
        size = view.scrollable_content_region.size
        assert view.horizontal_scrollbar.window_size == size.width
        assert view.vertical_scrollbar.window_size == size.height
        assert len(view._frame) == size.height
        assert all(strip.cell_length == size.width for strip in view._frame)
        assert canvas.apply_selector('stg_orders')
        await pilot.pause()
        assert key in view.rendered_nodes
        assert view.max_scroll_x < original_range[0] and view.max_scroll_y < original_range[1]


@async_test
async def test_exclude_shortcut_view_clear_and_multi_token_selector_autocomplete(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(150, 35)) as pilot:
        canvas = app.canvas
        await pilot.pause()
        field = canvas.query_one('#lineage-selector', Input)
        raw_orders = next(k for k, n in graph.nodes.items() if n.kind == 'source')
        stg_orders = key(graph.index, 'stg_orders')
        int_orders = key(graph.index, 'int_orders')
        fct_orders = key(graph.index, 'fct_orders')

        # Start with +int_orders+ in the top selector bar and press `x` on fct_orders.
        assert canvas.apply_selector('+int_orders+')
        assert field.value == '+int_orders+'
        assert {raw_orders, stg_orders, int_orders, fct_orders} <= canvas.visible_keys

        canvas.focus_node(fct_orders)
        canvas.focus_view()
        await pilot.press('x')
        await pilot.pause()
        assert canvas.selector == '+int_orders+ --exclude fct_orders'
        assert field.value == '+int_orders+ --exclude fct_orders'
        assert fct_orders not in canvas.visible_keys
        assert {raw_orders, stg_orders, int_orders} <= canvas.visible_keys
        active_view = canvas.query_one('#lineage-active-view', Static)
        assert active_view.display and 'Excluding 1: fct_orders' in str(active_view.content)

        # Excluding a source appends its qualified raw.orders token without duplicating --exclude.
        canvas.focus_node(raw_orders)
        canvas.focus_view()
        await pilot.press('x')
        await pilot.pause()
        assert canvas.selector == '+int_orders+ --exclude fct_orders raw.orders'
        assert field.value == '+int_orders+ --exclude fct_orders raw.orders'
        assert raw_orders not in canvas.visible_keys and fct_orders not in canvas.visible_keys
        assert 'Excluding 2: fct_orders, raw.orders' in str(active_view.content)

        # Autocomplete works on the active token after `--exclude` without clobbering earlier tokens
        # and filters out columns in multi-term mode.
        field.focus()
        field.value = '+int_orders+ --exclude stg_ord'
        field.cursor_position = len(field.value)
        await pilot.pause()
        sel_opts = canvas.query_one('#lineage-selector-results', OptionList)
        assert sel_opts.display and sel_opts.option_count > 0
        prompts = [str(sel_opts.get_option_at_index(i).prompt) for i in range(sel_opts.option_count)]
        assert any('[MDL]' in p and 'stg_orders' in p for p in prompts)
        assert all('[COL]' not in p for p in prompts)
        await pilot.press('tab')
        await pilot.pause()
        assert field.value == '+int_orders+ --exclude stg_orders'
        await pilot.press('enter')
        await pilot.pause()
        assert canvas.selector == '+int_orders+ --exclude stg_orders'
        assert stg_orders not in canvas.visible_keys and fct_orders in canvas.visible_keys

        # Typing an option flag prefix like `--ex` hides node suggestions cleanly.
        field.focus()
        field.value = '+int_orders+ --ex'
        field.cursor_position = len(field.value)
        await pilot.pause()
        assert not sel_opts.display

        # View -> Clear exclusions drops `--exclude ...` while preserving `+int_orders+`.
        canvas.focus_view()
        await choose_view(app, pilot, 'exclude-clear')
        await pilot.pause()
        assert canvas.selector == '+int_orders+'
        assert field.value == '+int_orders+'
        assert {raw_orders, stg_orders, int_orders, fct_orders} <= canvas.visible_keys
        assert not active_view.display
