"""Graph exploration never changes execution selection or the underlying project."""
from __future__ import annotations

import pytest
from textual.widgets import Static

from datapug.dbt_lineage import LineageGraph
from datapug.line_patch import LinePatch
from datapug.lineage_positions import LineagePositions
from datapug.tui.app import DataPugApp
from datapug.tui.lineage_explore import Neighborhood
from datapug.tui.model_badges import WorkspaceModelBadges
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_lineage import indexed, key
from tests.test_lineage_canvas import CanvasApp, cached_graph
from tests.test_lineage_workspace import lineage_project
from tests.test_native_tui import async_test


@async_test
async def test_branch_buttons_keep_only_reachable_nodes_and_restore_selector(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(154, 38)) as pilot:
        canvas = app.canvas
        root = key(graph.index, 'stg_orders')
        child = key(graph.index, 'int_orders')
        grandchild = key(graph.index, 'fct_orders')
        canvas.apply_selector('stg_orders+1')
        before = canvas.visible_keys
        await pilot.press('z')
        assert canvas.visible_keys == {root}
        view = canvas.view
        assert canvas.graph_layout is not None
        x, y, w, h = view._screen_box(canvas.graph_layout.boxes[root])
        row = y + h - 1
        col = view.render_line(row).text.index('[+2]', x, x + w)
        assert await pilot.click(view, offset=(col + 1, row))
        assert canvas.visible_keys == {root, *graph.downstream[root]}
        canvas.focus_node(child)
        await pilot.press('d')
        assert grandchild in canvas.visible_keys
        canvas.focus_node(root)
        await pilot.press('d', 'u')
        assert canvas.visible_keys == {root, *graph.upstream[root]}
        await pilot.press('d')
        assert child in canvas.visible_keys and grandchild not in canvas.visible_keys
        await pilot.press('escape')
        assert canvas.visible_keys == before and canvas.focused_key == root
        assert not app.action_events and not app.open_events


def test_collapse_keeps_children_reached_through_another_branch(tmp_path):
    index = indexed(tmp_path, {
        'root': 'select 1 as id',
        'a': "select * from {{ ref('root') }}",
        'b': "select * from {{ ref('root') }}",
        'both': "select * from {{ ref('a') }} union all select * from {{ ref('b') }}",
    })
    graph = LineageGraph(index, {})
    root, a, b, both = (key(index, name) for name in ('root', 'a', 'b', 'both'))
    view = Neighborhood(root, {(k, 'downstream') for k in (root, a, b)})
    view.branches.remove((a, 'downstream'))
    assert both in view.visible(graph, sources=True, exposures=True, tests=False)
    view.branches.remove((b, 'downstream'))
    assert both not in view.visible(graph, sources=True, exposures=True, tests=False)


@async_test
async def test_visual_filters_follow_live_badges_without_changing_execution_selection(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(175, 40)) as pilot:
        canvas = app.canvas
        failed, stale, changed, impacted, proposed = (key(graph.index, name) for name in (
            'stg_orders', 'int_orders', 'fct_orders', 'peer_orders', 'unrelated'))
        canvas.toggle_multi_select(changed)
        canvas.set_model_badges(WorkspaceModelBadges(
            enabled=True, index=graph.index,
            failed_model_paths={graph.node(failed).path: 'failed'},
            run_context_paths={graph.node(stale).path: ('stale_pass', 'dev', 'build', True)},
            git_node_status={changed: 'modified', impacted: 'impacted'},
        ))
        canvas.set_pending_files({graph.node(proposed).path: LinePatch.between('select 1', 'select 2')})
        await pilot.pause()
        for name, expected in [('failed', failed), ('stale', stale), ('modified', changed),
                               ('impacted', impacted), ('ai', proposed)]:
            assert await pilot.click('#lineage-filter-' + name)
            assert canvas.visible_keys == {expected} and canvas.focused_key == expected
            if name != 'ai':
                assert await pilot.click('#lineage-filter-clear')
        assert await pilot.click('#lineage-filter-failed')
        assert canvas.visible_keys == {proposed, failed}
        canvas.set_pending_files({})
        assert canvas.visible_keys == {failed}
        canvas.set_model_badges(WorkspaceModelBadges.empty())
        assert not canvas.visible_keys and not canvas.focused_key
        assert '1 hidden' in str(canvas.query_one('#lineage-status', Static).content)
        await pilot.press('escape')
        assert canvas.visible_keys == graph.select('All')
        assert canvas.multi_selected == {changed} and canvas.execution_scope is None
        assert not app.action_events


@async_test
async def test_drag_survives_restart_and_explicit_layout_reset(tmp_path):
    home, _ = lineage_project(tmp_path)
    directory = tmp_path / 'state'
    original = moved = None
    for step in ('drag', 'reset', 'reopen'):
        app = DataPugApp(Session(dbt_root=home, data_dir=directory))
        async with app.run_test(size=(165, 54)) as pilot:
            app.open_dbt_file(str(home), 'models/staging/stg_orders.sql')
            await pilot.press('alt+l')
            await feedback_ready(app, pilot)
            canvas = app.lineage.canvas
            assert canvas.graph is not None and canvas.graph_layout is not None
            item = next(k for k, n in canvas.graph.nodes.items() if n.display_name == 'stg_orders')
            box = canvas.graph_layout.boxes[item]
            if step == 'drag':
                original = box
                view = canvas.view
                canvas.focus_node(item)
                view.action_reset()
                await pilot.pause()
                x, y, _, _ = view._screen_box(box)
                await pilot.mouse_down(view, offset=(x + 2, y + 1))
                await pilot.hover(view, offset=(x + 6, y + 3))
                await pilot.mouse_up(view, offset=(x + 6, y + 3))
                moved = canvas.graph_layout.boxes[item]
                assert moved != original
            elif step == 'reset':
                assert box == moved
                reset = canvas.query_one('#lineage-reset-layout')
                reset.scroll_visible(animate=False)
                await pilot.pause()
                assert await pilot.click(reset)
                assert canvas.graph_layout.boxes[item] == original
            else:
                assert box == original
            assert not app.session.history


def test_layout_source_isolation_and_corrupt_file_protection(tmp_path):
    first = LineagePositions(tmp_path, 'one', 'project')
    first.save({'orders': (9.5, -2)})
    assert not LineagePositions(tmp_path, 'two', 'project').load()
    assert not LineagePositions(tmp_path, 'one', 'other').load()
    first.path.write_text('{"orders":[1e999,0]}')
    damaged = LineagePositions(tmp_path, 'one', 'project')
    assert damaged.error and not damaged.load()
    with pytest.raises(ValueError):
        damaged.save({})
    assert first.path.read_text() == '{"orders":[1e999,0]}'
