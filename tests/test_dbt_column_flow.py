"""One-hop inspector and exact column traces on an actual D1 adapter source."""
from textual.widgets import Static

from datapug.tui.app import DataPugApp
from datapug_dbt.tui.lineage_inspector import DbtLineage, LineageRow
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home
from tests.test_native_tui import async_test


async def choose_column(app, pilot, name):
    row = next(r for r in app.query(LineageRow) if r.kind == 'column' and r.column == name)
    row.focus()
    await pilot.press('enter')
    await pilot.pause()
    return row


@async_test
async def test_narrow_rail_follows_join_branches_backtracks_and_opens_authored_file(tmp_path, d1_source, d1_harness):
    root = project(tmp_path)
    put(root, 'models/units.sql', 'select 2 as n')
    put(root, 'models/rate.sql', 'select 3 as k')
    blend = "select a.n + a.n + b.k as total from {{ ref('units') }} a cross join {{ ref('rate') }} b"
    put(root, 'models/blend.sql', blend)
    put(root, 'models/yearly.sql', "select total as amt from {{ ref('blend') }}")
    put(root, 'models/tax.sql', "select total * 3 as due from {{ ref('blend') }}")
    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace')
    session.update_settings(pane_sizes={'explorer': 24})
    app = DataPugApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        assert app.set_dbt_enabled(True)
        assert app.set_dbt_project_dir(str(root))
        await pilot.pause()
        requests = list(d1_harness.requests)
        app.open_dbt_file(str(root), 'models/blend.sql')
        app.action_dbt_lineage()
        await feedback_ready(app, pilot)
        inspector = app.query_one(DbtLineage)
        assert inspector.region.width <= 24
        row = await choose_column(app, pilot, 'total')
        assert row.has_class('traced')
        assert app.editor.cursor_location == app.editor.document.get_location_from_index(blend.index('total'))
        graph = inspector.graph
        assert {(graph.nodes[k].display_name, c) for k, c in app.lineage.trace.columns} == {
            ('units', 'n'), ('rate', 'k'), ('blend', 'total'), ('yearly', 'amt'), ('tax', 'due')}
        upstream = list(inspector.query_one('#lineage-upstream-rows').query(LineageRow))
        assert {r.label for r in upstream} == {'units', 'rate'}
        upstream[0].focus()
        await pilot.press('enter')
        await feedback_ready(app, pilot)
        assert app._dbt_file['path'] == graph.nodes[upstream[0].key].path and app.editor.has_focus
        assert d1_harness.requests == requests


@async_test
async def test_catalog_input_has_no_authored_target_and_partial_declaration_has_no_invented_edges(tmp_path, d1_source):
    root = project(tmp_path)
    put(root, 'models/base.sql', 'select t.id as record_id from records t')
    put(root, 'models/properties.yml', 'models: [{name: base, columns: [{name: undocumented}]}]')
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(145, 55)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/base.sql')
        app.action_dbt_lineage()
        await feedback_ready(app, pilot)
        await choose_column(app, pilot, 'record_id')
        graph = app.query_one(DbtLineage).graph
        inputs = [graph.nodes[k] for k, c in app.lineage.trace.columns if c == 'id']
        assert len(inputs) == 1 and inputs[0].display_name == 'records' and not inputs[0].path
        app.lineage.open_node(inputs[0].key)
        assert app._dbt_file['path'] == 'models/base.sql'
        row = await choose_column(app, pilot, 'undocumented')
        assert str(row.query_one('.lineage-badges', Static).content) == '?'
        assert not app.lineage.trace.edges
        assert app.lineage.trace.columns == {(app.query_one(DbtLineage).key, 'undocumented')}
