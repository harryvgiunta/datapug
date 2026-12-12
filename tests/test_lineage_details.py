"""Full-graph inspector interactions over real cached lineage snapshots."""
from __future__ import annotations

from textual.widgets import Button, OptionList, Static

from datapug.dbt_files import DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.dbt_lineage import LineageGraph
from datapug.diff_state import DiffMode
from datapug.lineage_diff import LineageImpactReport, NodeDiffStatus, NodeImpact
from datapug.sql import ColumnDef, SchemaContext, TableDef
from datapug.tui.lineage_details import GraphInspector
from datapug.tui.model_badges import WorkspaceModelBadges
from tests.test_dbt_exchange import manifest, node, project, put
from tests.test_dbt_lineage import analyzed, key
from tests.test_lineage_canvas import CanvasApp, async_test, cached_graph


def text(panel, field):
    return str(panel.query_one(f'#lineage-inspector-{field}', Static).content)


@async_test
async def test_inspector_tracks_focus_and_navigates_beyond_selector(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(180, 42)) as pilot:
        canvas = app.canvas
        panel = canvas.query_one('#lineage-graph-inspector', GraphInspector)
        assert not panel.display
        await pilot.click('#lineage-inspect-node')
        assert panel.display and text(panel, 'title') == 'stg_orders'
        await pilot.press('right')
        assert text(panel, 'title') == graph.node(canvas.focused_key).display_name != 'stg_orders'
        assert canvas.apply_selector('int_orders')
        current = key(graph.index, 'int_orders')
        root = key(graph.index, 'stg_orders')
        assert canvas.visible_keys == {current}
        assert graph.node(current).path in text(panel, 'identity')
        assert '[model]' in text(panel, 'identity')
        assert 'Upstream (1)' in text(panel, 'upstream-title')
        assert 'Downstream (1)' in text(panel, 'downstream-title')
        assert 'Tests (2)' in text(panel, 'tests-title') and '2 unknown' in text(panel, 'tests-title')
        tests = panel.query_one('#lineage-inspector-tests', OptionList)
        assert {row.id for row in tests.options} == {test.key for test in graph.node(current).tests}
        assert any('not_null' in str(row.prompt) for row in tests.options)
        await pilot.pause()
        await pilot.click('#lineage-inspector-upstream')
        assert canvas.view.has_focus and app.focus_events[-1] == root
        assert root in canvas.visible_keys and text(panel, 'title') == 'stg_orders'
        downstream = panel.query_one('#lineage-inspector-downstream', OptionList)
        assert {row.id for row in downstream.options} == {current, key(graph.index, 'peer_orders')}
        downstream.highlighted = downstream.get_option_index(current)
        downstream.focus()
        await pilot.press('enter')
        assert canvas.focused_key == current and canvas.view.has_focus
        tests.focus()
        await pilot.press('enter')
        assert canvas.focused_key == graph.node(current).tests[0].key
        assert 'Test status: unknown' in text(panel, 'identity')
        assert panel.query_one('#lineage-inspector-upstream', OptionList).get_option_at_index(0).id == current
        await pilot.click('#lineage-inspector-close')
        assert not panel.display and canvas.view.has_focus and not app.action_events


@async_test
async def test_column_cursor_trace_and_queued_activation_cannot_cross_nodes(tmp_path):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(140, 36)) as pilot:
        canvas = app.canvas
        root = canvas.focused_key
        await pilot.press('i', 'c', 'j')
        panel = canvas.query_one(GraphInspector)
        columns = panel.query_one('#lineage-inspector-columns', OptionList)
        assert 'Selected: name' in text(panel, 'selection')
        assert columns.highlighted_option is not None and columns.highlighted_option.id == 'name'
        assert 'integer' in str(columns.get_option('id').prompt)
        columns.focus()
        await pilot.press('up', 'enter')
        assert canvas.view.has_focus and app.trace_events[-1] == (root, 'id')
        assert canvas.trace == app.graph.trace(root, 'id')
        assert 'Selected: id' in text(panel, 'selection') and 'Trace:' in text(panel, 'selection')
        await pilot.press('t')
        assert not text(panel, 'selection')

        # Reuse the controls, but not an activation queued against a previous snapshot.
        old_option = columns.get_option_at_index(0)
        columns.post_message(OptionList.OptionSelected(columns, old_option, 0))
        panel.query_one('#lineage-inspector-edit', Button).press()
        canvas.focus_node(key(app.graph.index, 'int_orders'))  # also has a column named id
        await pilot.pause()
        assert canvas.trace is None and not app.action_events
        assert text(panel, 'title') == 'int_orders'
        await pilot.click('#lineage-inspector-columns', offset=(1, 0))
        assert app.trace_events[-1] == (canvas.focused_key, 'id') and canvas.view.has_focus


@async_test
async def test_cached_evidence_and_context_actions_follow_metadata_without_refocus(tmp_path):
    graph = cached_graph(tmp_path)
    app = CanvasApp(graph)
    async with app.run_test(size=(160, 40)) as pilot:
        canvas = app.canvas
        root = canvas.focused_key
        path = graph.node(root).path
        await pilot.press('i')
        panel = canvas.query_one(GraphInspector)
        assert 'Last run: unknown' in text(panel, 'status')
        assert not panel.query_one('#lineage-inspector-apply').display
        assert not panel.query_one('#lineage-inspector-diff').display
        assert graph.node_evidence[root].sources[0] in text(panel, 'evidence')
        canvas.set_model_badges(WorkspaceModelBadges(
            enabled=True, index=graph.index, failed_model_paths={path: 'bad [name]'},
            failed_paths={path: 'bad [name]'}, run_context_paths={path: ('fail', 'dev', 'last build', False)},
            source_freshness={('raw', 'orders'): ('warn', 'late import')},
        ))
        canvas.set_pending_files((path,))
        impact = NodeImpact(root, 'stg_orders', 'model', path, NodeDiffStatus.MODIFIED)
        canvas.set_impact_report(LineageImpactReport(
            DiffMode.GIT_DIFF, 'working tree', 'HEAD', '', {root: impact}, (), (), (), {}, {},
        ))
        await pilot.pause()
        status = text(panel, 'status')
        assert all(part in status for part in ('FAILED', 'bad [name]', 'dev', 'last build',
                                                'Pending AI', 'working tree', 'modified'))
        for control, action in (('edit', 'edit'), ('show', 'show'), ('diff', 'inspect-diff'),
                                ('apply', 'apply-ai-file'), ('ai', 'ai-prompt'), ('menu', 'menu')):
            await pilot.click(f'#lineage-inspector-{control}')
            assert app.action_events[-1] == (root, action)
        assert len(app.action_events) == 6 and not app.open_events
        source = graph.upstream[root][0]
        canvas.focus_node(source)
        assert 'Source freshness: WARN' in text(panel, 'status') and 'late import' in text(panel, 'status')
        assert not panel.query_one('#lineage-inspector-apply').display
        assert 'FAILED' not in text(panel, 'status')
        canvas.focus_node(root)
        canvas.set_pending_files(())
        canvas.set_impact_report(None)
        canvas.set_model_badges(WorkspaceModelBadges.empty())
        assert 'Pending AI' not in text(panel, 'status') and 'FAILED' not in text(panel, 'status')
        assert not panel.query_one('#lineage-inspector-apply').display
        assert not panel.query_one('#lineage-inspector-diff').display


@async_test
async def test_empty_selection_and_clear_revoke_inspector_controls(tmp_path):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(160, 35)) as pilot:
        canvas = app.canvas
        await pilot.press('i')
        panel = canvas.query_one(GraphInspector)
        assert canvas.apply_selector('raw.orders')
        await pilot.click('#lineage-sources')
        assert not canvas.focused_key and 'Select a node' in text(panel, 'identity')
        assert not panel.query_one('#lineage-inspector-edit').display
        assert all(not rows.option_count for rows in panel.query(OptionList))
        canvas.apply_selector('stg_orders')
        assert text(panel, 'title') == 'stg_orders'
        canvas.show_trace(canvas.focused_key, 'id')
        await pilot.pause()
        panel.query_one('#lineage-inspector-menu', Button).press()
        canvas.clear()
        await pilot.pause()
        assert not app.action_events
        assert not text(panel, 'selection') and not text(panel, 'status')
        assert not panel.query_one('#lineage-inspector-menu').display
        assert all(not rows.option_count for rows in panel.query(OptionList))
        canvas.set_graph(app.graph)
        await pilot.pause()
        assert panel.query_one('#lineage-inspector-menu').display
        assert text(panel, 'title') == app.graph.node(canvas.focused_key).display_name


@async_test
async def test_right_dock_drag_clamps_and_narrow_overlay_preserves_body(tmp_path):
    app = CanvasApp(cached_graph(tmp_path))
    async with app.run_test(size=(150, 34)) as pilot:
        canvas = app.canvas
        body = canvas.query_one('#lineage-graph-body')
        original = canvas.view.region
        await pilot.press('i')
        panel = canvas.query_one(GraphInspector)
        grip = panel.query_one('#lineage-inspector-grip')
        assert panel.region.right == body.region.right and panel.region.x == canvas.view.region.right
        assert canvas.view.region.width < original.width
        assert panel.region.height == original.height and panel.region.y == original.y
        width = panel.region.width
        start = grip.region.offset
        await pilot.mouse_down(grip)
        assert app.mouse_captured is grip
        await pilot.hover(offset=(start.x - 7, start.y))
        await pilot.mouse_up(offset=(start.x - 7, start.y))
        assert panel.region.width == width + 7 and app.mouse_captured is None
        await pilot.mouse_down(grip)
        await pilot.hover(offset=(0, start.y))
        assert canvas.view.region.width >= 60 and panel.region.right == body.region.right
        await pilot.hover(offset=(149, start.y))
        await pilot.mouse_up(offset=(149, start.y))
        assert 25 <= panel.region.width < width
        compact = panel.region.width
        await pilot.press('left')
        assert panel.region.width > compact
        preferred = panel.region.width
        await pilot.mouse_down(grip)
        await pilot.resize_terminal(72, 34)  # same height: no child height change to trigger a resize
        await pilot.pause()
        assert app.mouse_captured is None
        assert canvas.view.region == body.region and panel.region.right == body.region.right
        assert panel.region.height == body.region.height and panel.region.y == body.region.y
        assert panel.region.y >= canvas.query_one('#lineage-toolbar').region.bottom
        await pilot.resize_terminal(25, 18)
        await pilot.pause()
        assert 0 <= panel.region.x and panel.region.right == body.region.right
        assert canvas.view.region == body.region
        await pilot.resize_terminal(150, 34)
        await pilot.pause()
        assert panel.region.width == preferred and canvas.view.region.right == panel.region.x
        await pilot.mouse_down(grip)
        await pilot.press('escape')
        assert app.mouse_captured is None and not panel.display
        assert canvas.view.has_focus and canvas.view.region == original and not app.action_events


@async_test
async def test_manifest_metadata_and_native_source_have_distinct_actions(tmp_path):
    root = project(tmp_path)
    put(root, 'models/native.sql', 'select id from raw.items')
    manifest(root, {'model.demo.native': node('native', config={'materialized': 'view'})})
    index = DbtIndex(DbtFiles(root), {})
    schema = SchemaContext(tables=(TableDef('raw.items', columns=(ColumnDef('id', 'integer'),)),))
    model = key(index, 'native')
    graph = LineageGraph(index, analyzed(index, schema), (model,))
    app = CanvasApp(graph)
    async with app.run_test(size=(130, 34)) as pilot:
        await pilot.press('i')
        panel = app.canvas.query_one(GraphInspector)
        assert 'Materialized (manifest): view' in text(panel, 'identity')
        await pilot.click('#lineage-inspector-upstream')
        assert app.canvas.focused_key not in index.resources
        assert 'raw.items' in text(panel, 'identity') and '[source]' in text(panel, 'identity')
        assert 'Materialized' not in text(panel, 'identity')
        assert not panel.query_one('#lineage-inspector-edit').display
        assert not panel.query_one('#lineage-inspector-show').display
        await pilot.click('#lineage-inspector-menu')
        assert app.action_events == [(app.canvas.focused_key, 'menu')]
