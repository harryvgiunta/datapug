"""Lineage editor-tab behavior on a real native source, without executing SQL."""
from __future__ import annotations

import pytest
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


async def choose_lineage_action(app, pilot, key, *path):
    """Follow the visible menu path, including each parent, with Enter."""
    app.lineage.menu(key)
    await pilot.pause()
    screen = app.screen
    assert isinstance(screen, LineageActions)
    menu = screen.query_one(OptionList)
    for option_id in path:
        assert app.screen is screen and menu.has_focus
        assert not menu.get_option(option_id).disabled
        menu.highlighted = menu.get_option_index(option_id)
        await pilot.press('enter')
    await pilot.pause()
    assert app.screen is not screen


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
async def test_project_graph_from_ai_locked_yaml_without_a_resource(tmp_path, d1_source, d1_harness):
    root, _ = lineage_project(tmp_path)
    path = 'models/marts/schema.yml'
    put(root, path, 'version: 2\n')
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(145, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/staging/stg_orders.sql')
        app.action_dbt_lineage()
        await feedback_ready(app, pilot)
        panel = app.query_one(DbtLineage)
        assert panel.query_one('#lineage-sections').is_on_screen
        requests = list(d1_harness.requests)

        # A properties entry with no matching model leaves a diagnostic, not an empty project.
        app.diff_controller.capture_before_ai(str(root), (path,))
        text = 'version: 2\nmodels:\n  - name: not_created_yet\n'
        put(root, path, text)
        app.diff_controller.finish_ai_write(str(root), (path,))
        app.open_dbt_file(str(root), path)
        await feedback_ready(app, pilot)
        manager = app.diff_controller.active_manager()
        assert manager.is_locked(path)
        assert panel.query_one('#lineage-problems').is_on_screen
        assert not panel.query_one('#lineage-sections').display and not panel.key
        assert await pilot.click('#lineage-open')
        await feedback_ready(app, pilot)
        canvas = app.lineage.canvas
        assert canvas.is_on_screen and canvas.view.has_focus
        assert {'stg_orders', 'fct_shutdown_scenarios', 'report'} <= {
            canvas.graph.node(key).display_name for key in canvas.visible_keys}
        assert canvas.graph.column_edges
        await pilot.press('escape')
        assert app._dbt_file['path'] == path and app.editor.text == text
        assert manager.is_locked(path) and not app.session.history and d1_harness.requests == requests


@async_test
async def test_project_graph_shortcut_without_an_open_dbt_file(tmp_path, d1_source):
    root = project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(145, 52)) as pilot:
        await open_home(app, pilot, root)
        app.action_dbt_lineage()
        await feedback_ready(app, pilot)
        button = app.query_one('#lineage-open', Button)
        assert button.disabled and app._dbt_file is None
        await pilot.press('g')
        assert not app.lineage.visible

        put(root, 'models/base.sql', 'select 1 as id')
        app.dbt_authoring.invalidate()
        await feedback_ready(app, pilot)
        assert not button.disabled
        await pilot.press('g')
        await feedback_ready(app, pilot)
        canvas = app.lineage.canvas
        assert canvas.is_on_screen and canvas.graph.node(canvas.focused_key).display_name == 'base'
        assert app._dbt_file is None and not app.session.history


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
        assert canvas.view.horizontal_scrollbar.is_on_screen
        assert canvas.view.vertical_scrollbar.is_on_screen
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
        # Menu backdrop must stay transparent so the Lineage graph remains visible behind it.
        assert app.screen.styles.background.a == 0
        # Verify the rendered frame outside the menu still shows the Lineage graph & toolbar.
        rendered_screen = app.export_screenshot().replace('&#160;', ' ')
        assert 'View ▾' in rendered_screen and 'orders' in rendered_screen
        menu = app.screen.query_one(OptionList)
        menu.highlighted = menu.get_option_index('group-open')
        await pilot.press('right')
        assert menu.has_focus and not menu.get_option('copy').disabled
        menu.highlighted = menu.get_option_index('copy')
        await pilot.press('enter')
        assert app.clipboard == "ref('fct_shutdown_scenarios')"
        await choose_lineage_action(app, pilot, key, 'group-open', 'split')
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
        app.lineage.canvas.move_node(source.key, 10, 5)
        assert app.set_dbt_enabled(False)
        await pilot.pause()
        assert app.lineage.graph is None and not app.lineage.is_open
        assert not app.query_one(LineageCanvas).is_on_screen
        assert not app.lineage.canvas._box_offsets
        app.lineage.open_node(source.key)
        app.lineage.perform(source.key, 'preview')
        assert app.editor.text == 'SELECT * FROM "raw"."orders" LIMIT 100'
        assert d1_harness.requests == requests


@async_test
async def test_old_page_graph_cannot_retarget_project_actions(tmp_path, d1_source, d1_harness):
    from textual.widgets import Select
    from datapug.tui.dbt import DbtMoveScreen

    old, sql = lineage_project(tmp_path)
    other = tmp_path / 'other'
    other.mkdir()
    configured, _ = lineage_project(other)
    path = 'models/marts/fct_shutdown_scenarios.sql'
    put(configured, path, 'select 99 as configured_only')
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(160, 55)) as pilot:
        await open_home(app, pilot, old)
        app.open_dbt_file(str(old), path)
        assert app.set_dbt_project_dir(str(configured))
        await feedback_ready(app, pilot)
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        workspace = app.lineage
        graph = workspace.graph
        assert workspace.current and graph.index.read(path) == sql
        assert app._dbt_home == str(old) and app.session.dbt_project_dir == str(configured)
        model = next(k for k, n in graph.nodes.items() if n.path == path)
        source = next(k for k, n in graph.nodes.items() if n.kind == 'source')
        exposure = next(k for k, n in graph.nodes.items() if n.kind == 'exposure')
        test = next(k for k, n in graph.test_nodes.items() if n.path == 'tests/check_refunds.sql')
        requests = list(d1_harness.requests)

        workspace.menu(model)
        await pilot.pause()
        menu = app.screen.query_one(OptionList)
        assert not menu.get_option('show').disabled
        for group, commands in (
            ('group-manage', ('move-model', 'delete-model', 'rename-model')),
            ('group-create', ('create-unit-test', 'create-downstream-model', 'create-exposure')),
            ('group-build', ('build', 'execution-scope')),
        ):
            menu.highlighted = menu.get_option_index(group)
            await pilot.press('enter')
            for command in commands:
                option = menu.get_option(command)
                assert option.disabled and 'project' in str(option.prompt)
            await pilot.press('left')
        await pilot.press('escape')

        # The action may also arrive directly, without passing through a menu.
        for key, commands in (
            (model, ('move-model', 'rename-model', 'delete-model', 'create-downstream-model', 'create-exposure',
                     'create-unit-test', 'create-data-test', 'add-column-test', 'compile-preview-draft',
                     'build', 'execution-scope', 'build-selector', 'ai-prompt')),
            (source, ('source-freshness',)),
            (exposure, ('edit-exposure', 'build-exposure-upstream', 'test-exposure-upstream')),
            (test, ('delete-test-file', 'run-test-node')),
        ):
            for command in commands:
                app._set_status('')
                workspace.perform(key, command)
                assert 'project' in str(app.query_one('#status', Static).content), command
                assert not app._modal_open() and not app.runs.busy and workspace.visible
        await choose_lineage_action(app, pilot, model, 'show')
        assert workspace.code_popup.viewer.text == sql
        await pilot.press('escape')
        assert (configured / path).read_text() == 'select 99 as configured_only'
        assert not app.session.history and d1_harness.requests == requests

        # Reopen the same relative path in the configured project. Navigation
        # and the selected model in Move must now both belong to that project.
        workspace.close()
        app.open_dbt_file(str(configured), path)
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        await choose_lineage_action(app, pilot, model, 'group-manage', 'move-model')
        assert isinstance(app.screen, DbtMoveScreen) and app.screen.home == str(configured)
        assert app.screen.query_one('#dbt-move-model', Select).value == path
        await pilot.press('escape')
        await choose_lineage_action(app, pilot, model, 'group-open', 'open')
        assert app._dbt_home == str(configured) and app.editor.text == 'select 99 as configured_only'


@async_test
async def test_node_diff_keeps_show_and_distinguishes_file_impact_and_overview(tmp_path):
    from textual.widgets import DataTable, TabbedContent
    from datapug.tui.diff_view import UnifiedDiffRenderer
    from tests.test_lineage_diff_and_selector import _make_dbt_repo

    root = _make_dbt_repo(tmp_path / 'shop')
    path = 'models/staging/stg_orders.sql'
    sources = 'models/staging/sources.yml'
    put(root, path, (root / path).read_text().replace(',\n  legacy_flag', ''))
    put(root, sources, (root / sources).read_text().replace('raw_payments', 'new_payments'))
    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(165, 55)) as pilot:
        app.open_dbt_file(str(root), path)
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        workspace = app.lineage
        graph = workspace.graph
        report = app.diff_controller.refresh_lineage_impact()
        assert report and path in report.file_diffs and sources in report.file_diffs
        keys = {node.display_name: key for key, node in graph.nodes.items()}
        unchanged, changed, impacted = keys['stg_legacy'], keys['stg_orders'], keys['fct_revenue']
        orders = next(k for k, r in graph.index.resources.items() if r.source == 'raw' and r.name == 'orders')
        show, diff = workspace.code_popup, workspace.diff_popup
        renderer = diff.query_one(UnifiedDiffRenderer)

        workspace.canvas.focus_node(changed)
        workspace.show_node(unchanged)
        await pilot.pause()
        assert await pilot.click('#lineage-show-diffs')
        assert not diff.display and show.display and show.node_key == unchanged
        status = str(app.query_one('#status', Static).content)
        assert 'No changes' in status and 'stg_legacy' in status
        await pilot.press('escape')
        assert workspace.visible and not show.display and workspace.canvas.view.has_focus

        workspace.show_node(changed)
        await pilot.pause()
        assert await pilot.click('#lineage-show-diffs')
        assert diff.display and diff.node_key == changed and renderer.file_diff.path == path
        assert 'legacy_flag' in str(diff.query_one('#unified-diff-content', Static).content)
        columns = diff.query_one('#lineage-diff-columns-table', DataTable)
        assert any(str(columns.get_row_at(i)[0]) == 'legacy_flag' for i in range(columns.row_count))
        await pilot.press('escape')
        assert not diff.display and show.viewer.has_focus and show.node_key == changed
        await pilot.press('escape')

        # Only payments changed in this shared YAML. Show the file, not a
        # payments card, and do not borrow the unrelated SQL diff or columns.
        workspace.show_node(orders)
        await pilot.pause()
        assert await pilot.click('#lineage-show-diffs')
        assert diff.display and diff.node_key == orders and renderer.file_diff.path == sources
        assert 'new_payments' in str(diff.query_one('#unified-diff-content', Static).content)
        assert columns.row_count == 0
        await pilot.press('escape', 'escape')

        await choose_lineage_action(app, pilot, impacted, 'group-inspect', 'inspect-diff')
        assert diff.display and diff.node_key == impacted and renderer.file_diff is None
        assert diff.query_one(TabbedContent).active == 'lineage-diff-tab-impact'
        assert 'stg_orders' in str(diff.query_one('#lineage-diff-impact-body', Static).content)
        await pilot.press('escape')
        await choose_lineage_action(app, pilot, unchanged, 'group-inspect', 'inspect-overview')
        assert diff.display and not diff.node_key and columns.row_count > 0
        assert 'Overview' in str(diff.query_one('#lineage-diff-title', Static).content)
        await pilot.press('escape')
        assert workspace.visible and workspace.canvas.view.has_focus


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
            before = len(calls)
            await choose_lineage_action(app, pilot, key, 'group-build', action)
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
        await choose_lineage_action(app, pilot, key, 'group-build', 'build-both')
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
        canvas.move_node(key, 8, -3)
        moved_box = canvas.graph_layout.boxes[key]
        canvas.view.action_pan(3, 2)
        camera = canvas.view.camera_x, canvas.view.camera_y, canvas.view.zoom
        app.dbt_authoring.invalidate()
        await feedback_ready(app, pilot)
        assert (canvas.view.camera_x, canvas.view.camera_y, canvas.view.zoom) == camera
        assert canvas.graph_layout.boxes[key] == moved_box
        assert app.lineage.selected == (key, 'id')
        assert not app.session.history


@async_test
async def test_tab_switches_preserve_dragged_layout_camera_focus_and_trace(tmp_path, d1_source, d1_harness):
    from math import floor

    root, _ = lineage_project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(180, 55)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/staging/stg_orders.sql')
        staging_page = app._document_identity
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        mart_page = app._document_identity
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas, view = app.lineage.canvas, app.lineage.canvas.view
        staging = next(k for k, n in canvas.graph.nodes.items() if n.display_name == 'stg_orders')
        assert staging != app.lineage.root
        assert canvas.apply_selector('+fct_shutdown_scenarios+')
        requests = list(d1_harness.requests)

        def view_state():
            trace = (canvas.trace.columns, frozenset(canvas.trace.edges)) if canvas.trace is not None else None
            return (canvas.graph_layout.boxes, view.camera_x, view.camera_y, view.zoom,
                    canvas.focused_key, canvas.selected_column, canvas.selector, trace)

        for traced in (False, True):
            canvas.focus_node(staging)
            if traced:
                canvas.show_trace(staging, 'id')
            view.action_reset()
            await feedback_ready(app, pilot)
            box = canvas.graph_layout.boxes[staging]
            row = 0.5 if staging in canvas.effective_expanded else 1.5
            x, y = view.world_to_screen(box.x + 3, box.y + row)
            start = floor(x), floor(y)
            finish = start[0] + 5, start[1] + 2
            await pilot.mouse_down(view, offset=start)
            await pilot.hover(view, offset=finish)
            await pilot.mouse_up(view, offset=finish)
            await pilot.pause()
            assert canvas.graph_layout.boxes[staging] != box
            view.action_pan(3, 2)
            view.zoom_at(0.85)
            await pilot.pause()
            before = view_state()

            # Both the current SQL tab and another SQL page must leave the graph intact.
            for another_page in (False, True):
                if another_page:
                    page = staging_page if app._document_identity != staging_page else mart_page
                    tab = next(b for b in app.query('.pinned-page') if b.name == page)
                    tab.scroll_visible(animate=False)
                    await pilot.pause()
                    assert await pilot.click(tab)
                else:
                    assert await pilot.click('#dbt-file-path')
                await feedback_ready(app, pilot)
                assert not canvas.is_on_screen
                assert await pilot.click('#lineage-tab-open')
                await feedback_ready(app, pilot)
                assert canvas.is_on_screen and view.has_focus and view_state() == before
                assert staging in view.rendered_nodes

            # Clicking the already-active Lineage tab must not reset or recenter it either.
            assert await pilot.click('#lineage-tab-open')
            await pilot.pause()
            assert view_state() == before
        assert not app.session.history and d1_harness.requests == requests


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


@async_test
async def test_ctrl_click_navigates_to_model_and_source(tmp_path, d1_source, d1_harness):
    root, _ = lineage_project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(160, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas = app.query_one(LineageCanvas)
        canvas.view.action_fit()
        await pilot.pause()

        stg_key = next(k for k, n in canvas.graph.nodes.items() if n.display_name == 'stg_orders')
        src_key = next(k for k, n in canvas.graph.nodes.items() if n.kind == 'source')

        # Ctrl+click on a model brings you directly to that model's SQL file.
        box = canvas.graph_layout.boxes[stg_key]
        sx, sy = canvas.view.world_to_screen(box.x + 3, box.y + 1.5)
        await pilot.click('#lineage-dag', offset=(int(sx), int(sy)), control=True)
        await feedback_ready(app, pilot)
        assert not app.lineage.visible and not canvas.is_on_screen
        assert app._dbt_file['path'] == 'models/staging/stg_orders.sql'
        assert app.editor.has_focus

        # Reopen Lineage and Ctrl+click on a source brings you to its source YAML declaration.
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas.view.action_fit()
        await pilot.pause()
        src_box = canvas.graph_layout.boxes[src_key]
        sx, sy = canvas.view.world_to_screen(src_box.x + 3, src_box.y + 1.5)
        await pilot.click('#lineage-dag', offset=(int(sx), int(sy)), control=True)
        await feedback_ready(app, pilot)
        assert not app.lineage.visible
        assert app._dbt_file['path'] == 'models/schema.yml'
        assert app.editor.has_focus


@async_test
async def test_lineage_node_menu_edit_show_and_in_graph_execution(tmp_path, d1_source, d1_harness):
    from datapug.tui.lineage_workspace import LineageCodePopup
    from datapug.tui.results import ResultsTable

    root, fct_sql = lineage_project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(160, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas = app.query_one(LineageCanvas)
        canvas.view.action_fit()
        await pilot.pause()
        stg_key = next(k for k, n in canvas.graph.nodes.items() if n.display_name == 'stg_orders')

        # Open node menu via the card's ⋮ icon and verify expected menu structure.
        menu_pos = canvas.view.menu_screen_offset(stg_key)
        assert menu_pos is not None
        await pilot.click('#lineage-dag', offset=menu_pos)
        await pilot.pause()
        assert isinstance(app.screen, LineageActions)
        # Menu backdrop must stay transparent so the Lineage graph remains visible behind it.
        assert app.screen.styles.background.a == 0
        # Verify the rendered frame outside the menu still shows the Lineage graph & toolbar.
        rendered_screen = app.export_screenshot().replace('&#160;', ' ')
        assert 'View ▾' in rendered_screen and 'orders' in rendered_screen
        menu = app.screen.query_one(OptionList)
        root_ids = {option.id for option in menu.options}
        assert {'edit', 'show', 'ai-prompt', 'preview', 'compile-preview-draft'} <= root_ids
        assert 'apply-ai-file' not in root_ids and 'delete-model' not in root_ids
        assert menu.highlighted_option.id == 'show'
        origin = menu.region.offset
        assert app.screen.region.contains_region(menu.region)
        for verb, enter, back in (('run', 'click', 'click'), ('test', 'right', 'left'), ('build', 'enter', 'escape')):
            group = f'group-{verb}'
            commands = {verb + suffix for suffix in ('', '-up', '-down', '-both')}
            assert not commands & root_ids
            index = menu.get_option_index(group)
            if enter == 'click':
                assert await pilot.click(menu, offset=(menu.gutter.left, menu.gutter.top + index))
            else:
                menu.highlighted = index
                await pilot.press(enter)
            assert menu.has_focus and menu.region.offset == origin
            assert app.screen.region.contains_region(menu.region)
            assert {option.id for option in menu.options} == commands | {'back', 'execution-scope'}
            assert all(not option.disabled for option in menu.options)
            assert 'Back' in str(menu.get_option('back').prompt)
            await pilot.press('right')  # Right on a command must not execute it.
            assert not app.runs.records and menu.has_focus
            if back == 'click':
                assert await pilot.click(menu, offset=(menu.gutter.left, menu.gutter.top))
            else:
                await pilot.press(back)
            assert menu.has_focus and menu.highlighted_option.id == group
            assert menu.region.offset == origin and {option.id for option in menu.options} == root_ids

        # "Show" opens read-only code in the graph without replacing the open editor page.
        menu.highlighted = menu.get_option_index('show')
        await pilot.press('enter')
        await pilot.pause()
        popup = app.query_one(LineageCodePopup)
        assert popup.display and popup.is_on_screen
        viewer = popup.query_one('#lineage-show-code')
        assert viewer.read_only and "source('raw', 'orders')" in viewer.text
        assert not popup.query_one('#lineage-show-apply').is_on_screen
        assert app._dbt_file['path'] == 'models/marts/fct_shutdown_scenarios.sql'
        await pilot.click('#lineage-show-copy')
        assert "source('raw', 'orders')" in app.clipboard
        await pilot.press('escape')
        await pilot.pause()
        assert not popup.display and canvas.view.has_focus

        # "Edit" spawns the full query window inside the graph with Intellisense and Run support.
        await choose_lineage_action(app, pilot, stg_key, 'edit')
        await feedback_ready(app, pilot)
        window = app.query_one('#editor-window')
        assert app.lineage.visible and app.lineage.graph_edit and canvas.is_on_screen
        assert window.has_class('in-graph') and app.query_one('#lineage-editor-header').is_on_screen
        assert app.query_one('#query-toolbar').is_on_screen
        assert app._dbt_file['path'] == 'models/staging/stg_orders.sql'
        assert app.editor.is_on_screen and app.editor.has_focus

        # Inner controls consume Escape without dismissing the floating editor.
        await pilot.press('ctrl+f')
        assert app.query_one('#sql-find').has_focus_within
        await pilot.press('escape')
        assert not app.query_one('#sql-find').display and app.lineage.graph_edit
        await pilot.click('#query-actions')
        assert app._modal_open()
        await pilot.press('escape')
        assert not app._modal_open() and app.lineage.graph_edit and app.lineage.visible

        # Full Intellisense works inside the in-graph query window and paints on top.
        app.editor.focus()
        app.editor.move_cursor(app.editor.document.end)
        await pilot.press('enter')
        app.editor.insert("SELECT * FROM {{ ref('")
        await pilot.pause()
        app.palette.sync(manual=True)
        await pilot.pause()
        assert app.palette.suggestions_visible and app.palette.is_on_screen
        assert app.screen.get_widget_at(*app.palette.region.center)[0] is app.palette
        await pilot.press('escape')
        assert not app.palette.is_open and app.lineage.graph_edit and app.lineage.visible

        # Dragging the floating header repositions the in-graph query window.
        hdr = app.query_one('#lineage-editor-header')
        win_before = window.region
        sx, sy = hdr.region.x + 2, hdr.region.y
        await pilot.mouse_down(offset=(sx, sy))
        await pilot.hover(offset=(sx + 6, sy + 2))
        await pilot.mouse_up(offset=(sx + 6, sy + 2))
        await pilot.pause()
        assert window.region.x != win_before.x or window.region.y != win_before.y

        # Executing SQL inside the in-graph editor pops up Results even if Output was closed.
        app.action_close_output()
        await pilot.pause()
        assert not app.query_one('#output-slot').display
        app.editor.load_text('SELECT 42 AS answer')
        app.editor.focus()
        await pilot.press('ctrl+enter')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.query_one('#output-slot').display
        assert app.query_one('#results-table', ResultsTable).raw_rows == ((42,),)
        assert app.lineage.visible and app.lineage.graph_edit

        # Closing the in-graph editor returns cleanly to the graph without closing Lineage.
        app.editor.focus()
        app.palette.close()
        await pilot.press('escape')
        await pilot.pause()
        assert app.lineage.visible and not app.lineage.graph_edit
        assert not window.has_class('in-graph') and canvas.view.has_focus
        assert app.editor.text == 'SELECT 42 AS answer'

        # Pop-out transitions from in-graph Edit into the full-screen editor.
        app.lineage.perform(stg_key, 'edit')
        await feedback_ready(app, pilot)
        assert app.lineage.graph_edit
        await pilot.click('#lineage-editor-popout')
        await pilot.pause()
        assert not app.lineage.visible and not app.lineage.graph_edit and app.editor.has_focus


@async_test
async def test_lineage_ai_new_prompt_loads_model_context_and_launches_assistant(tmp_path, d1_source, monkeypatch):
    from datapug.ai import client
    from datapug.tui.lineage_workspace import LineageAIPromptScreen

    from tests.omp_test_support import finish_chat, install_omp

    root, _ = lineage_project(tmp_path)
    sent: list[str] = []

    async def turn(transport, frame):
        sent.append(str(frame.get("message") or ""))
        await transport.emit_text("Looked at stg_orders.")
        await transport.finish_turn(str(frame.get("id") or ""), status="completed", settled=True)

    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace')
    session.update_settings(ai=client.AIConfig(base_url='http://localhost:11434/v1', model='test-model'))
    install_omp(session, turn, config=None)
    app = DataPugApp(session)
    async with app.run_test(size=(160, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas = app.query_one(LineageCanvas)
        stg_key = next(k for k, n in canvas.graph.nodes.items() if n.display_name == 'stg_orders')

        # Choose "AI: New Prompt" from the node menu -> small prompt box appears.
        await choose_lineage_action(app, pilot, stg_key, 'ai-prompt')
        assert isinstance(app.screen, LineageAIPromptScreen)
        prompt_box = app.screen.query_one('#lineage-ai-prompt-input')
        assert prompt_box.has_focus
        prompt_box.insert('Explain the grain of stg_orders')
        await pilot.press('enter')
        await finish_chat(app, pilot)

        # Prompt box dismissed, stg_orders loaded into AI context, AI assistant popped up & sent!
        assert not isinstance(app.screen, LineageAIPromptScreen)
        assert app._dbt_file['path'] == 'models/staging/stg_orders.sql'
        assert app.ai_panel.display and app.query_one('#assistant-slot').display
        assert app.lineage.visible and canvas.is_on_screen
        assert sent and 'Explain the grain of stg_orders' in sent[-1]
        assert app.ai_panel.chat is not None and app.ai_panel.chat.target is not None
        assert app.ai_panel.chat.target.dbt_file[1] == 'models/staging/stg_orders.sql'

        # Closing AI with Escape returns focus cleanly to the open Lineage graph.
        app.ai_panel.query_one('#ai-input').focus()
        await pilot.press('escape')
        await pilot.pause()
        assert not app.ai_panel.display and app.lineage.visible and canvas.view.has_focus


def _card_label(canvas, key, label):
    view = canvas.view
    left, top, width, height = view._screen_box(canvas.graph_layout.boxes[key])
    for row in range(top, top + height):
        col = view.render_line(row).text.find(label, max(0, left), left + width)
        if col >= 0:
            return col, row
    return None


@pytest.mark.parametrize('card_first', [True, False])
@async_test
async def test_apply_staged_source_in_lineage_preserves_page_and_companion(tmp_path, card_first):
    from tests.omp_test_support import project_app, script_steps, send_chat

    root, sql = lineage_project(tmp_path)
    path = 'models/new_sources.yml'
    source = 'version: 2\nsources:\n  - name: landing\n    tables:\n      - name: invoices\n'
    companion = 'models/report.sql'
    before = (root / companion).read_text()
    turn = script_steps([
        ('write_file', {'path': path, 'content': source, 'create_only': True}),
        ('write_file', {'path': companion, 'content': before + '\n-- pending\n'}),
    ])
    app = project_app(tmp_path, root, turn, auto_accept=False)
    async with app.run_test(size=(160, 52)) as pilot:
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        page = app._document_identity
        await send_chat(app, pilot, 'Add a source and annotate the report')
        chat = app.ai_panel.chat
        assert chat is not None and chat.proposal, chat.status_text if chat else ''
        await pilot.press('escape', 'alt+l')
        await feedback_ready(app, pilot)
        # Show is still a preview; only an explicit Apply writes the file.
        canvas = app.lineage.canvas
        report = next(k for k, node in canvas.graph.nodes.items() if node.path == companion)
        canvas.focus_node(report)
        await pilot.pause()
        assert _card_label(canvas, report, '[AI]') is not None
        assert _card_label(canvas, report, 'Apply') is None
        await pilot.press('c')
        assert report in canvas.effective_expanded
        assert _card_label(canvas, report, '[AI]') is None
        popup = app.lineage.code_popup
        await choose_lineage_action(app, pilot, report, 'show')
        assert popup.is_on_screen and popup.node_key == report and not app._modal_open()
        assert popup.viewer.pending_patch is chat.file_patches()[companion]
        assert popup.query_one('#lineage-show-apply').is_on_screen
        assert any('-- pending' in popup.viewer.render_line(y).text for y in range(popup.viewer.size.height))
        await pilot.press('escape')
        assert (root / companion).read_text() == before and set(chat.file_patches()) == {path, companion}

        app.pending_edits.open(chat, path)
        await pilot.pause()
        assert popup.is_on_screen and not app._modal_open() and not (root / path).exists()
        assert popup.viewer.pending_patch is chat.file_patches()[path]
        assert not popup.query_one('#lineage-show-edit').is_on_screen
        assert 'invoices' in app.export_screenshot(simplify=True)
        assert await pilot.click('#lineage-show-copy')
        assert app.clipboard == source and not (root / path).exists()
        await pilot.press('escape')
        if card_first:
            # The card targets only its own file, even with another proposal waiting.
            button = _card_label(canvas, report, '[Apply]')
            assert button is not None and await pilot.click('#lineage-dag', offset=button)
            await feedback_ready(app, pilot)
            assert not popup.display and not app.lineage.diff_popup.display and not app._modal_open()
            assert (root / companion).read_text() == before + '\n-- pending\n', chat.status_text
            assert not (root / path).exists() and set(chat.file_patches()) == {path}

        assert await pilot.click('#lineage-apply-ai')
        if not card_first:
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index(path)
            await pilot.press('enter')
        assert not popup.display and not app._modal_open()
        await feedback_ready(app, pilot)
        assert (root / path).read_text() == source, chat.status_text
        assert app.lineage.visible and app.lineage.canvas.view.has_focus
        assert any(r.source == 'landing' and r.name == 'invoices' for r in app.lineage.graph.index.resources.values())
        assert app._document_identity == page and app.editor.text == sql and not app.session.history

        if not card_first:
            assert (root / companion).read_text() == before and set(chat.file_patches()) == {companion}
            await choose_lineage_action(app, pilot, report, 'show')
            assert await pilot.click('#lineage-show-apply')
            await feedback_ready(app, pilot)
        assert (root / companion).read_text() == before + '\n-- pending\n', chat.status_text
        assert not popup.display and not app.lineage.diff_popup.display and not app._modal_open()
        assert app.lineage.visible and canvas.view.has_focus and not chat.file_patches()
        assert app._document_identity == page and app.editor.text == sql and not app.session.history


@pytest.mark.parametrize('published', [False, True])
@async_test
async def test_card_applies_one_yaml_table_not_its_sibling(tmp_path, published):
    from datapug.shadow_git import AI_BASE_REF
    from tests.omp_test_support import project_app, script_steps, send_chat
    from tests.test_lineage_diff_and_selector import _make_dbt_repo

    root = _make_dbt_repo(tmp_path / 'shop')
    path, model = 'models/staging/sources.yml', 'models/staging/stg_orders.sql'
    header = (root / path).read_text()
    first, second = '      - name: t1\n', '      - name: t2\n'
    put(root, path, header if published else header + first + second)
    t1 = first if published else first + '        description: First table\n'
    t2 = second if published else second + '        description: Second table\n'
    target = header + t1 + t2
    turn = script_steps([('write_file', {'path': path, 'content': target})])
    app = project_app(tmp_path, root, turn, auto_accept=published)
    async with app.run_test(size=(160, 52)) as pilot:
        app.open_dbt_file(str(root), model)
        await send_chat(app, pilot, 'Update both source tables')
        await pilot.press('escape', 'alt+l')
        await feedback_ready(app, pilot)
        canvas = app.lineage.canvas

        def raw_keys():
            return {r.name: k for k, r in canvas.graph.index.resources.items() if r.source == 'raw'}

        keys = raw_keys()
        manager = app.diff_controller.active_manager()
        if published:
            assert len(manager.file_diff(path).hunks) == 1
        assert not canvas.has_file_review(keys['orders'], path)
        for name in ('t1', 't2'):
            key = keys[name]
            canvas.focus_node(key)
            if key not in canvas.effective_expanded:
                await pilot.press('c')
            await pilot.pause()
            button = _card_label(canvas, key, '[Apply]')
            assert button is not None and await pilot.click('#lineage-dag', offset=button)
            await feedback_ready(app, pilot)
            # Publishing t1's description moves t2 down a row, changing its indexed graph key.
            keys = raw_keys()
            key = keys[name]
            assert not app.lineage.code_popup.display and not app._modal_open() and canvas.view.has_focus
            assert not canvas.has_file_review(key, path) and not canvas.model_badges.for_node(key).ai_pending
            if name == 't1':
                assert canvas.has_file_review(keys['t2'], path) and canvas.model_badges.for_node(keys['t2']).ai_pending
                canvas.toggle_filter('ai')
                assert canvas.visible_keys.intersection(keys.values()) == {keys['t2']}
                canvas.toggle_filter('clear')
                if published:
                    assert manager.is_locked(path) and (root / path).read_text() == target
                    assert manager.shadow.show_ref_file(AI_BASE_REF, path) == header + t1
                else:
                    remaining = app.ai_panel.chat.file_patches()[path]
                    assert remaining.before == (root / path).read_text() == header + t1 + second
                    assert remaining.after == target
        assert not manager.is_locked(path) and (root / path).read_text() == target
        assert app._dbt_file['path'] == model and not app.session.history


@async_test
async def test_unpublished_yaml_tables_can_be_chosen_individually_without_cards(tmp_path):
    from tests.omp_test_support import project_app, script_steps, send_chat

    root, _ = lineage_project(tmp_path)
    path = 'models/new_sources.yml'
    header = 'version: 2\nsources:\n  - name: landing\n    tables:\n'
    t1, t2 = '      - name: t1\n', '      - name: t2\n'
    turn = script_steps([('write_file', {'path': path, 'content': header + t1 + t2, 'create_only': True})])
    app = project_app(tmp_path, root, turn, auto_accept=False)
    async with app.run_test(size=(160, 52)) as pilot:
        app.open_dbt_file(str(root), 'models/report.sql')
        await send_chat(app, pilot, 'Add t1 and t2')
        await pilot.press('escape', 'alt+l')
        await feedback_ready(app, pilot)
        assert await pilot.click('#lineage-apply-ai')
        menu = app.screen.query_one(OptionList)
        menu.highlighted = next(i for i, option in enumerate(menu.options) if 'landing.t2' in str(option.prompt))
        await pilot.press('enter')
        await feedback_ready(app, pilot)
        assert (root / path).read_text() == header + t2
        assert app.ai_panel.chat.file_patches()[path].after == header + t1 + t2
        assert await pilot.click('#lineage-apply-ai')
        await feedback_ready(app, pilot)
        assert (root / path).read_text() == header + t1 + t2 and not app.ai_panel.chat.file_patches()
        assert not app.lineage.code_popup.display and not app._modal_open()


@async_test
async def test_apply_published_ai_source_from_graph_only_unlocks_reviewed_yaml(tmp_path):
    from datapug.diff_state import DiffMode
    from tests.omp_test_support import project_app, script_steps, send_chat
    from tests.test_lineage_diff_and_selector import _make_dbt_repo

    root = _make_dbt_repo(tmp_path / 'shop')
    path = 'models/staging/sources.yml'
    source = (root / path).read_text() + '      - name: invoices\n'
    model = 'models/staging/stg_orders.sql'
    turn = script_steps([
        ('write_file', {'path': path, 'content': source}),
        ('write_file', {'path': model, 'content': (root / model).read_text() + '-- pending\n'}),
    ])
    app = project_app(tmp_path, root, turn)
    async with app.run_test(size=(160, 52)) as pilot:
        app.open_dbt_file(str(root), model)
        await send_chat(app, pilot, 'Add raw invoices and annotate staging')
        await pilot.press('escape', 'alt+l')
        await feedback_ready(app, pilot)
        manager = app.diff_controller.active_manager()
        assert manager.mode == DiffMode.AI_REVIEW and manager.is_locked(path) and manager.is_locked(model)
        key = next(k for k, r in app.lineage.graph.index.resources.items() if r.source == 'raw' and r.name == 'invoices')
        await choose_lineage_action(app, pilot, key, 'show')
        popup = app.lineage.code_popup
        assert popup.node_key == key and popup.query_one('#lineage-show-apply').is_on_screen
        assert 'invoices' in app.export_screenshot(simplify=True)
        # An Apply queued against the source must not follow Show to a different file.
        popup.apply_button.press()
        model_key = next(k for k, n in app.lineage.graph.nodes.items() if n.path == model)
        app.lineage.show_node(model_key)
        await pilot.pause()
        assert popup.node_key == model_key and manager.is_locked(path) and manager.is_locked(model)
        await pilot.press('escape')
        canvas = app.lineage.canvas
        canvas.focus_node(key)
        await pilot.pause()
        assert _card_label(canvas, key, '[AI]') is not None and _card_label(canvas, key, 'Apply') is None
        await pilot.press('c')
        button = _card_label(canvas, key, '[Apply]')
        assert button is not None and await pilot.click('#lineage-dag', offset=button)
        assert not popup.display and not app.lineage.diff_popup.display and not app._modal_open()
        await pilot.pause()
        assert not manager.is_locked(path) and manager.is_locked(model)
        assert _card_label(canvas, key, 'Apply') is None and not popup.display
        assert app.lineage.visible and app.lineage.canvas.view.has_focus
        assert app._dbt_file['path'] == model and not app.session.history
        assert (root / path).read_text() == source


@async_test
async def test_double_click_show_and_escape_keep_lineage_and_the_open_page(tmp_path, d1_source, d1_harness):
    from math import floor

    from datapug.tui.diff_view import InitGitScreen
    from datapug.tui.lineage_workspace import LineageAIPromptScreen

    root, sql = lineage_project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(160, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas, popup = app.lineage.canvas, app.lineage.code_popup
        requests = list(d1_harness.requests)
        model = next(k for k, n in canvas.graph.nodes.items() if n.display_name == 'stg_orders')
        source = next(k for k, n in canvas.graph.nodes.items() if n.kind == 'source')
        for target in (model, source):
            canvas.focus_node(target)
            canvas.view.action_reset()
            for expanded in (False, True):
                if expanded:
                    await pilot.press('c')
                await pilot.pause()
                box = canvas.graph_layout.boxes[target]
                x, y = canvas.view.world_to_screen(box.x + 3, box.y + 1.5)
                assert await pilot.click('#lineage-dag', offset=(floor(x), floor(y)), times=2)
                await pilot.pause()
                viewer = popup.query_one('#lineage-show-code')
                assert popup.is_on_screen and popup.node_key == target and viewer.has_focus
                assert viewer.read_only and viewer.text == canvas.graph.index.read(canvas.graph.node(target).path)
                assert app._dbt_file['path'] == 'models/marts/fct_shutdown_scenarios.sql'
                assert app.editor.text == sql and app.lineage.visible
                assert 'Show diffs' in app.export_screenshot().replace('&#160;', ' ')
                if not expanded and target == model:
                    # A floating Show must still own Escape when the graph has focus.
                    assert await pilot.click('#lineage-dag', offset=(0, 0))
                    assert canvas.view.has_focus and popup.display
                await pilot.press('escape')
                assert not popup.display and app.lineage.visible and canvas.view.has_focus
                if canvas.trace is not None:
                    await pilot.press('escape')
                    assert canvas.trace is None and app.lineage.visible
                if not expanded:
                    await pilot.press('escape')
                    assert not app.lineage.visible and not app.lineage.is_open and app.editor.has_focus
                    await pilot.press('alt+l')
                    await feedback_ready(app, pilot)

        # Both keyboard menus and forms unwind without closing their parent graph.
        canvas.focus_node(model)
        await pilot.press('m')
        assert isinstance(app.screen, LineageActions)
        menu = app.screen.query_one(OptionList)
        menu.highlighted = menu.get_option_index('group-inspect')
        await pilot.press('enter')
        diff = menu.get_option('inspect-diff')
        assert diff.disabled and 'no active diff' in str(diff.prompt)
        await pilot.press('escape')
        assert menu.has_focus and menu.highlighted_option.id == 'group-inspect'
        await pilot.press('escape')
        assert app.lineage.visible and canvas.view.has_focus
        app.lineage.perform(model, 'ai-prompt')
        await pilot.pause()
        assert isinstance(app.screen, LineageAIPromptScreen)
        await pilot.press('escape')
        assert app.lineage.visible and canvas.view.has_focus
        app.lineage.perform(model, 'compare')
        await pilot.pause()
        assert isinstance(app.screen, InitGitScreen)
        await pilot.press('escape')
        assert app.lineage.visible and canvas.view.has_focus
        assert app.editor.text == sql and not app.session.history and d1_harness.requests == requests


@async_test
async def test_node_run_test_build_scopes_for_models_and_sources(tmp_path, monkeypatch):
    from datapug import dbt_run
    from tests.test_dbt_run import _event

    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, 'profiles.yml', 'demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, dbname: analytics, schema: stage}\n')
    monkeypatch.setenv('DBT_PROFILES_DIR', str(root))
    put(root, 'models/sources.yml', yaml.safe_dump({'version': 2, 'sources': [{'name': 'raw', 'tables': [{'name': 'orders'}]}]}))
    put(root, 'models/stg_base.sql', "select 1 as id from {{ source('raw', 'orders') }}")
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
        model_key = app.lineage.root
        source_key = next(k for k, n in app.lineage.graph.nodes.items() if n.kind == 'source')

        for verb in ('run', 'test', 'build'):
            for suffix, before_op, after_op in (('', '', ''), ('-up', '+', ''), ('-down', '', '+'), ('-both', '+', '+')):
                action = f'{verb}{suffix}'
                expected_sel = f'{before_op}path:models/fct_target.sql{after_op}'
                before_len = len(calls)
                await choose_lineage_action(app, pilot, model_key, f'group-{verb}', action)
                await app.workers.wait_for_complete()
                await pilot.pause()
                verb_calls = [args for v, args in calls[before_len:] if v == verb]
                assert len(verb_calls) == 1, (action, calls[before_len:])
                assert verb_calls[0][verb_calls[0].index('--select') + 1] == expected_sel
                await feedback_ready(app, pilot)

        # Only source-compatible scopes are shown, even at the lower-right edge.
        app.lineage.menu(source_key, anchor=(144, 51))
        await pilot.pause()
        menu = app.screen.query_one(OptionList)
        assert app.screen.region.contains_region(menu.region)
        root_ids = {option.id for option in menu.options}
        assert {'source-freshness', 'preview'} <= root_ids
        assert not {'group-manage', 'compile-preview-draft'} & root_ids
        for verb in ('run', 'test', 'build'):
            group = f'group-{verb}'
            menu.highlighted = menu.get_option_index(group)
            await pilot.press('right')
            expected = {'back', f'{verb}-down', 'execution-scope'}
            if verb == 'test':
                expected.add('test')
                assert 'source only' in str(menu.get_option('test').prompt)
            assert {option.id for option in menu.options} == expected
            assert all(not option.disabled for option in menu.options)
            assert app.screen.region.contains_region(menu.region)
            await pilot.press('escape')
            assert menu.has_focus and menu.highlighted_option.id == group
        await pilot.press('escape')
        assert app.lineage.visible and app.lineage.canvas.view.has_focus

        for verb, suffix in (('test', ''), ('test', '-down'), ('run', '-down'), ('build', '-down')):
            before_len = len(calls)
            await choose_lineage_action(app, pilot, source_key, f'group-{verb}', verb + suffix)
            await app.workers.wait_for_complete()
            await pilot.pause()
            verb_calls = [args for v, args in calls[before_len:] if v == verb]
            assert len(verb_calls) == 1
            expected_sel = 'source:raw.orders+' if suffix else 'source:raw.orders'
            assert verb_calls[0][verb_calls[0].index('--select') + 1] == expected_sel
            await feedback_ready(app, pilot)

        # A busy session keeps relevant actions discoverable but inert.
        before_len = len(calls)
        monkeypatch.setattr(app.session, 'busy', 'Query running')
        app.lineage.menu(source_key)
        await pilot.pause()
        menu = app.screen.query_one(OptionList)
        assert menu.get_option('source-freshness').disabled
        menu.highlighted = menu.get_option_index('group-test')
        await pilot.press('enter')
        for action in ('test', 'test-down', 'execution-scope'):
            option = menu.get_option(action)
            assert option.disabled and 'Query running' in str(option.prompt)
        menu.highlighted = menu.get_option_index('test-down')
        await pilot.press('enter')
        assert menu.has_focus and len(calls) == before_len
        await pilot.press('left', 'escape')
        assert app.lineage.visible and app.lineage.canvas.view.has_focus


@async_test
async def test_lineage_menu_exclude_from_selector_directional_multi_and_remove(tmp_path):
    from textual.widgets import Input

    root, _ = lineage_project(tmp_path)
    put(root, 'models/standalone.sql', 'select 1 as id')
    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(160, 54)) as pilot:
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas = app.lineage.canvas
        graph = app.lineage.graph
        assert graph is not None

        raw_orders = next(k for k, n in graph.nodes.items() if n.kind == 'source')
        stg_orders = next(k for k, n in graph.nodes.items() if n.display_name == 'stg_orders')
        fct_model = next(k for k, n in graph.nodes.items() if n.display_name == 'fct_shutdown_scenarios')
        report = next(k for k, n in graph.nodes.items() if n.display_name == 'report')
        exposure = next(k for k, n in graph.nodes.items() if n.kind == 'exposure')
        standalone = next(k for k, n in graph.nodes.items() if n.display_name == 'standalone')
        field = canvas.query_one('#lineage-selector', Input)

        # Start with +fct_shutdown_scenarios+ in the top selector bar.
        assert canvas.apply_selector('+fct_shutdown_scenarios+')
        assert field.value == '+fct_shutdown_scenarios+'
        assert {raw_orders, stg_orders, fct_model, report, exposure} == canvas.visible_keys

        # Mid-graph model exposes directional exclude submenu; excluding with successors hides subtree.
        app.lineage.menu(fct_model)
        await pilot.pause()
        menu = app.screen.query_one(OptionList)
        menu.highlighted = menu.get_option_index('group-exclude')
        await pilot.press('enter')
        assert {opt.id for opt in menu.options} == {
            'back', 'exclude-selector', 'exclude-selector-up',
            'exclude-selector-down', 'exclude-selector-both',
        }
        await pilot.press('left', 'escape')

        await choose_lineage_action(app, pilot, fct_model, 'group-exclude', 'exclude-selector-down')
        assert canvas.selector == '+fct_shutdown_scenarios+ --exclude fct_shutdown_scenarios+'
        assert field.value == '+fct_shutdown_scenarios+ --exclude fct_shutdown_scenarios+'
        assert canvas.visible_keys == {raw_orders, stg_orders}
        assert canvas.view.has_focus

        # Source exposes only single + successors (never predecessors).
        app.lineage.menu(raw_orders)
        await pilot.pause()
        menu = app.screen.query_one(OptionList)
        menu.highlighted = menu.get_option_index('group-exclude')
        await pilot.press('enter')
        assert {opt.id for opt in menu.options} == {'back', 'exclude-selector', 'exclude-selector-down'}
        await pilot.press('left', 'escape')

        # Temporarily revealing an excluded model offers Remove from Exclusions in its menu.
        canvas.focus_node(fct_model)
        await pilot.pause()
        await choose_lineage_action(app, pilot, fct_model, 'group-exclude', 'unexclude-selector')
        assert canvas.selector == '+fct_shutdown_scenarios+'
        assert field.value == '+fct_shutdown_scenarios+'
        assert canvas.visible_keys == {raw_orders, stg_orders, fct_model, report, exposure}

        # Isolated node with no upstream/downstream offers a direct flat 1-click Exclude action.
        assert canvas.apply_selector('All')
        app.lineage.menu(standalone)
        await pilot.pause()
        menu = app.screen.query_one(OptionList)
        root_ids = {opt.id for opt in menu.options}
        assert 'exclude-selector' in root_ids and 'group-exclude' not in root_ids
        menu.highlighted = menu.get_option_index('exclude-selector')
        await pilot.press('enter')
        await pilot.pause()
        assert canvas.selector == 'All --exclude standalone'
        assert standalone not in canvas.visible_keys

        # Multi-selecting nodes offers Exclude Selection (N selected) in the submenu.
        canvas.toggle_multi_select(report)
        canvas.toggle_multi_select(exposure)
        await pilot.pause()
        await choose_lineage_action(app, pilot, report, 'group-exclude', 'exclude-selector-selection')
        assert canvas.selector == 'All --exclude standalone refund_dashboard report'
        assert report not in canvas.visible_keys and exposure not in canvas.visible_keys
        assert not app.session.history
