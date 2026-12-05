"""Walk rendered value edges in the explorer without running dbt or a query."""
from __future__ import annotations

from textual.widgets import Button, OptionList, Tree

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home
from tests.test_native_tui import async_test


def viewport(listing: OptionList) -> str:
    return '\n'.join(listing.render_line(y).text.rstrip() for y in range(listing.content_size.height))


async def choose_column(app, pilot, name):
    tree = app.query_one('#dbt-lineage-tree', Tree)
    resource = next(n for n in tree.root.children if n.data == (app._dbt_file['path'], 0))
    columns = next(n for n in resource.children if n.label.plain.startswith('Column graph'))
    tree.move_cursor(columns)
    tree.focus()
    await pilot.press('space')
    await pilot.pause()
    output = next(n for n in columns.children if n.label.plain.startswith(name + ' ·'))
    tree.move_cursor(output)
    await pilot.press('enter')
    listing = app.query_one('#dbt-column-flow', OptionList)
    assert listing.has_focus
    return listing


@async_test
async def test_narrow_rail_follows_join_branches_backtracks_and_opens_authored_file(tmp_path, d1_source, d1_harness):
    root = project(tmp_path)
    put(root, 'models/units.sql', 'select 2 as n')
    put(root, 'models/rate.sql', 'select 3 as k')
    blend = ("select a.n + a.n + b.k as total from {{ ref('units') }} a "
             "cross join {{ ref('rate') }} b")
    put(root, 'models/blend.sql', blend)
    put(root, 'models/yearly.sql', "select total as amt from {{ ref('blend') }}")
    put(root, 'models/tax.sql', "select total * 3 as due from {{ ref('blend') }}")
    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace')
    session.update_settings(pane_sizes={'explorer': 24})
    app = DataPugApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        # Enter the project through its workspace settings; the dbt tab can be offscreen at 24 cells.
        assert app.set_dbt_enabled(True)
        assert app.set_dbt_project_dir(str(root))
        await pilot.pause()
        requests = list(d1_harness.requests)
        app.open_dbt_file(str(root), 'models/blend.sql')
        app.action_dbt_lineage()
        await feedback_ready(app, pilot)
        flow = await choose_column(app, pilot, 'total')
        assert flow.region.width <= 24
        drawn = viewport(flow)
        assert drawn.count('demo.units') == drawn.count('demo.rate') == 1
        assert 'Inputs · 2' in drawn and 'Consumers · 2' in drawn
        assert '╭─' in drawn and '├─' in drawn and '▼ total' in drawn and '├→' in drawn and '╰→' in drawn
        assert max(drawn.index('demo.units'), drawn.index('demo.rate')) < drawn.index('▼ total')
        assert drawn.index('▼ total') < min(drawn.index('demo.yearly'), drawn.index('demo.tax'))

        await pilot.press('up')
        origin = str(flow.get_option_at_index(flow.highlighted).prompt)
        await pilot.press('enter')
        drawn = viewport(flow)
        assert 'No traced inputs' in drawn and '╰→ total' in drawn
        assert ('▼ n' if 'demo.units' in origin else '▼ k') in drawn
        assert app._dbt_file['path'] == 'models/blend.sql'
        await pilot.press('backspace', 'down', 'enter')
        drawn = viewport(flow)
        assert '╭─ total' in drawn and 'No traced consumers' in drawn
        destination = 'yearly' if '▼ amt' in drawn else 'tax'
        assert f'demo.{destination}' in drawn
        await pilot.press('o')
        await feedback_ready(app, pilot)
        assert app._dbt_file['path'] == f'models/{destination}.sql' and app.editor.has_focus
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
        flow = await choose_column(app, pilot, 'record_id')
        await pilot.press('up')
        assert 'records' in viewport(flow) and app.query_one('#flow-open', Button).disabled
        await pilot.press('o', 'enter')
        assert '▼ id' in viewport(flow) and '╰→ record_id' in viewport(flow)
        assert app._dbt_file['path'] == 'models/base.sql'
        await pilot.press('backspace', 'backspace')
        tree = app.query_one('#dbt-lineage-tree', Tree)
        assert tree.has_focus
        declared = next(n for n in tree.cursor_node.parent.children if n.label.plain.startswith('undocumented ·'))
        tree.move_cursor(declared)
        await pilot.press('enter')
        drawn = viewport(flow)
        assert '▼ undocumented' in drawn and 'No traced inputs' in drawn and 'No traced consumers' in drawn
