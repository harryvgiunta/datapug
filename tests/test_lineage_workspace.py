"""Lineage editor-tab behavior on a real native source, without executing SQL."""
from __future__ import annotations

import yaml

from textual.widgets import Button, Collapsible, OptionList, Static

from datapug.tui.app import DataPugApp
from datapug.tui.lineage_canvas import LineageCanvas
from datapug.tui.lineage_inspector import DbtLineage, LineageRow
from datapug.tui.lineage_workspace import LineageActions
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home
from tests.test_native_tui import async_test


def lineage_project(tmp_path):
    root = project(tmp_path)
    put(root, 'models/staging/stg_orders.sql', "select id, amount from {{ source('raw', 'orders') }}")
    sql = "select\n  id,\n  amount as refund_liability_dollars,\n  amount * 2 as doubled,\n  amount as unknown_amount,\n  amount as other_amount\nfrom {{ ref('stg_orders') }}"
    put(root, 'models/marts/fct_shutdown_scenarios.sql', sql)
    put(root, 'models/report.sql', "select refund_liability_dollars from {{ ref('fct_shutdown_scenarios') }}")
    put(root, 'tests/check_refunds.sql', "select * from {{ ref('fct_shutdown_scenarios') }} where id < 0")
    columns = ['id', 'refund_liability_dollars', 'doubled', 'unknown_amount', 'other_amount']
    put(root, 'models/schema.yml', yaml.safe_dump({
        'sources': [{'name': 'raw', 'schema': 'raw', 'tables': [{'name': 'orders', 'columns': [
            {'name': 'id', 'data_type': 'integer'}, {'name': 'amount'}]}]}],
        'models': [{'name': 'fct_shutdown_scenarios', 'columns': [
            {'name': name, 'tests': ['not_null', 'unique', {'accepted_values': {'values': [1, 2]}}]}
            for name in columns]}],
        'exposures': [{'name': 'refund_dashboard', 'depends_on': ["ref('fct_shutdown_scenarios')"]}],
    }))
    return root, sql


@async_test
async def test_inspector_suppresses_fifteen_schema_tests_and_jumps_to_column(tmp_path, d1_source, d1_harness):
    root, sql = lineage_project(tmp_path)
    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace')
    session.update_settings(pane_sizes={'explorer': 26})
    app = DataPugApp(session)
    async with app.run_test(size=(145, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        requests = list(d1_harness.requests)
        app.action_dbt_lineage()
        await feedback_ready(app, pilot)
        inspector = app.query_one(DbtLineage)
        downstream = inspector.query_one('#lineage-downstream-rows')
        assert {r.label for r in downstream.query(LineageRow)} == {'report', 'refund_dashboard'}
        assert inspector.query_one('#lineage-tests', Collapsible).collapsed
        assert inspector.query_one('#lineage-tests', Collapsible).title == 'Tests (16)'
        row = next(r for r in inspector.query(LineageRow) if r.column == 'refund_liability_dollars')
        assert row.label == 'refund_liability_dollars'
        assert str(row.tooltip).startswith('demo.fct_shutdown_scenarios.refund_liability_dollars')
        assert '?' in row.badges and 'NN' in row.badges and 'UQ' in row.badges
        row.focus()
        await pilot.press('enter')
        assert app.editor.cursor_location == app.editor.document.get_location_from_index(sql.index('refund_liability_dollars'))
        assert row.has_class('traced') and len(app.lineage.trace.edges) == 3
        inspector.query_one('#lineage-tests', Collapsible).collapsed = False
        await pilot.pause()
        labels = [r.label for r in inspector.query_one('#lineage-tests-rows').query(LineageRow)]
        assert 'refund_liability_dollars · not_null' in labels and 'singular' in labels
        assert all('fct_shutdown_scenarios' not in text for text in labels)
        assert not session.history and d1_harness.requests == requests


@async_test
async def test_canvas_tab_navigation_split_copy_and_hidden_sql_guard(tmp_path, d1_source, d1_harness):
    root, sql = lineage_project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(150, 55)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        requests = list(d1_harness.requests)
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas = app.query_one(LineageCanvas)
        assert canvas.is_on_screen and canvas.has_focus_within
        assert app.query_one('#lineage-tab').is_on_screen and not app.editor.is_on_screen
        assert app.editor.text == sql
        await pilot.press('f5', 'ctrl+enter', 'ctrl+k')
        assert not app.session.history and d1_harness.requests == requests
        key = canvas.focused_key
        await pilot.press('h')
        assert canvas.graph.node(canvas.focused_key).display_name == 'stg_orders'
        await pilot.press('enter')
        await feedback_ready(app, pilot)
        assert app._dbt_file['path'] == 'models/staging/stg_orders.sql' and app.editor.has_focus
        assert not canvas.is_on_screen
        await pilot.click('#lineage-tab-open')
        await feedback_ready(app, pilot)
        canvas.focus_node(key)
        app.lineage.menu(key)
        await pilot.pause()
        assert isinstance(app.screen, LineageActions)
        menu = app.screen.query_one(OptionList)
        menu.highlighted = menu.get_option_index('copy')
        await pilot.press('enter')
        assert app.clipboard == "ref('fct_shutdown_scenarios')"
        app.lineage.menu(key)
        await pilot.pause()
        menu = app.screen.query_one(OptionList)
        menu.highlighted = menu.get_option_index('split')
        await pilot.press('enter')
        await feedback_ready(app, pilot)
        assert canvas.is_on_screen and app.editor.is_on_screen and app.lineage.split
        assert app.editor.text == sql
        assert not app.editor.region.overlaps(canvas.region)
        await pilot.click('#lineage-tab-close')
        assert app.editor.is_on_screen and not canvas.is_on_screen
        assert not app.session.history and d1_harness.requests == requests


@async_test
async def test_graph_revokes_on_project_disable_and_preview_opens_native_query(tmp_path, d1_source, d1_harness):
    root, _ = lineage_project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(145, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        graph = app.lineage.graph
        source = next(n for n in graph.nodes.values() if n.kind == 'source')
        requests = list(d1_harness.requests)
        app.lineage.preview(source.key)
        await pilot.pause()
        assert app.editor.text == 'SELECT * FROM "raw"."orders" LIMIT 100'
        assert app._dbt_file is None and app.editor.has_focus
        assert not app.session.history and d1_harness.requests == requests
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        assert app.set_dbt_enabled(False)
        await pilot.pause()
        assert app.lineage.graph is None and not app.lineage.is_open
        assert not app.query_one(LineageCanvas).is_on_screen
        app.lineage.open_node(source.key)
        app.lineage.perform(source.key, 'preview')
        assert app.editor.text == 'SELECT * FROM "raw"."orders" LIMIT 100'
        assert d1_harness.requests == requests


@async_test
async def test_node_build_scopes_reach_guarded_runner_and_dirty_drafts_refuse(tmp_path, monkeypatch):
    from datapug import dbt_run
    from tests.test_dbt_run import _event

    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, 'profiles.yml', 'demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, dbname: analytics, schema: stage}\n')
    monkeypatch.setenv('DBT_PROFILES_DIR', str(root))
    put(root, 'models/stg_base.sql', 'select 1 as id')
    put(root, 'models/fct_target.sql', "select id from {{ ref('stg_base') }}")
    calls = []

    async def execute(run, args, events):
        calls.append((events.verb, args))
        _event(events, 'MainReportVersion', 'A001')
        return 0

    monkeypatch.setattr(dbt_run, '_execute', execute)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(145, 52)) as pilot:
        app.open_dbt_file(str(root), 'models/fct_target.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        key = app.lineage.root
        for action, selector in [('build', 'path:models/fct_target.sql'),
                                 ('build-up', '+path:models/fct_target.sql'),
                                 ('build-down', 'path:models/fct_target.sql+'),
                                 ('build-both', '+path:models/fct_target.sql+')]:
            app.lineage.menu(key)
            await pilot.pause()
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index(action)
            before = len(calls)
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            await pilot.pause()
            build_calls = [args for verb, args in calls[before:] if verb == 'build']
            assert len(build_calls) == 1
            args = build_calls[0]
            assert args[args.index('--select') + 1] == selector
            assert not app.session.history
            await feedback_ready(app, pilot)
        app.lineage.show_sql()
        put(root, 'models/fct_target.sql', 'select 99 as id -- external edit\n')
        app.editor.insert(' -- unsaved', app.editor.document.end)
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        before = len(calls)
        app.lineage.perform(key, 'build-both')
        await pilot.pause()
        assert len(calls) == before
        assert 'Save the selected model drafts' in str(app.query_one('#status', Static).content)


@async_test
async def test_lazy_column_focus_retains_trace_and_camera_on_refresh(tmp_path, parquet_source):
    root = project(tmp_path)
    put(root, 'models/root.sql', 'select 1 as id')
    leaves = [f'leaf_{n:02}' for n in range(40)]
    for name in leaves:
        put(root, f'models/{name}.sql', "select id from {{ ref('root') }}")
    put(root, 'models/schema.yml', yaml.safe_dump({'models': [
        {'name': name, 'columns': [{'name': 'id'}]} for name in leaves]}))
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(145, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/root.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas = app.lineage.canvas
        key = next(k for k in canvas.graph.nodes if k not in canvas.graph.analyzed_keys)
        canvas.show_trace(key, 'id')
        await feedback_ready(app, pilot)
        assert app.lineage.selected == (key, 'id')
        assert key in app.lineage.graph.analyzed_keys
        assert {(app.lineage.graph.node(e.source_model).display_name, e.source_col) for e in app.lineage.trace.edges} == {('root', 'id')}
        canvas.view.action_pan(3, 2)
        camera = canvas.view.camera_x, canvas.view.camera_y, canvas.view.zoom
        app.dbt_authoring.invalidate()
        await feedback_ready(app, pilot)
        assert (canvas.view.camera_x, canvas.view.camera_y, canvas.view.zoom) == camera
        assert app.lineage.selected == (key, 'id')
        assert not app.session.history


@async_test
async def test_schema_tree_clicks_focus_and_trace_in_open_lineage_and_close_paths(tmp_path, d1_source, d1_harness):
    from textual.widgets import TabbedContent, Tree

    root, sql = lineage_project(tmp_path)
    d1_source.datasets['raw.orders'] = {
        'rows': None,
        'columns': (
            __import__('datapug.sql', fromlist=['ColumnDef']).ColumnDef('id', 'integer'),
            __import__('datapug.sql', fromlist=['ColumnDef']).ColumnDef('amount', 'numeric'),
        ),
    }
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(150, 55)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        app._refresh_tree()
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas = app.query_one(LineageCanvas)
        assert canvas.is_on_screen and app.lineage.visible

        # Switch Explorer to Schema tab and click a table, then a column: focuses/traces in Lineage, never edits hidden SQL.
        app.query_one('#explorer-tabs', TabbedContent).active = 'tab-schema'
        await pilot.pause()
        tree = app.query_one('#schema-tree', Tree)

        def find_node(node, predicate):
            if predicate(node):
                return node
            for child in node.children:
                found = find_node(child, predicate)
                if found is not None:
                    return found
            return None

        table_node = find_node(tree.root, lambda n: isinstance(n.data, dict) and n.data.get('kind') == 'dataset'
                               and 'orders' in n.data.get('name', ''))
        assert table_node is not None
        tree.post_message(Tree.NodeSelected(table_node))
        await pilot.pause()
        assert canvas.is_on_screen and canvas.graph.node(canvas.focused_key).display_name == 'orders'
        assert app.editor.text == sql

        col_node = find_node(table_node, lambda n: isinstance(n.data, dict) and n.data.get('kind') == 'column'
                             and n.data.get('name') == 'id')
        assert col_node is not None
        tree.post_message(Tree.NodeSelected(col_node))
        await pilot.pause()
        assert canvas.is_on_screen and canvas.trace is not None and canvas.selected_column == 'id'
        assert app.editor.text == sql

        # Escape clears trace first, then a second Escape closes Lineage!
        await pilot.press('escape')
        await pilot.pause()
        assert canvas.is_on_screen and canvas.trace is None
        await pilot.press('escape')
        await pilot.pause()
        assert not canvas.is_on_screen and not app.lineage.visible and app.editor.has_focus

        # Alt+L toggles Lineage open and closed.
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        assert canvas.is_on_screen and app.lineage.visible
        await pilot.press('alt+l')
        await pilot.pause()
        assert not canvas.is_on_screen and not app.lineage.visible
