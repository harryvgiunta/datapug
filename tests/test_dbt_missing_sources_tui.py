"""The actual editor hover writes only a current, unambiguous declaration."""
from __future__ import annotations

import asyncio

import yaml
from textual.widgets import Input

from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DBTScreen
from datapug.tui.query_editor import RelationHover
from datapug.tui.session import Session
from tests.test_alias_navigation_tui import cell
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import workspace


def test_missing_literal_sources_use_setting_and_existing_dirty_group(tmp_path):
    home = project(tmp_path, model_path='transform')
    default = 'transform/catalog/raw.yaml'
    existing = 'transform/teams.yml'
    original = '# owners\nversion: 2\nsources: [{name: people, schema: workforce, tables: [{name: staff}]}]\n'
    file = put(home, existing, original)
    sql = "select * from {{ source('new_group', 'orders') }}\nunion all select * from {{ source('people', 'teams') }}"
    model = 'transform/report.sql'
    put(home, model, sql)
    app = DataPugApp(workspace(tmp_path))

    async def wait_for_missing_sources(pilot, count):
        # The previous analysis is still current until the Add worker publishes the YAML.
        async with asyncio.timeout(5):
            while not (app.dbt_authoring.current and
                       sum('literal source()' in d.message for d in app.editor._dbt_diagnostics) == count):
                await pilot.pause(0.03)

    async def scenario():
        async with app.run_test(size=(150, 54)) as pilot:
            assert app.set_dbt_enabled(True)
            form = DBTScreen(app, focus_field='dbt-sources-path')
            app.push_screen(form)
            await pilot.pause()
            form.query_one('#dbt-project-dir', Input).value = str(home)
            field = form.query_one('#dbt-sources-path', Input)
            field.value = '../outside.yml'
            await pilot.press('enter')
            assert app.screen is form and not app.session.dbt_sources_path
            field.value = default
            await pilot.press('enter')
            assert app.screen is not form and app.session.dbt_sources_path == default
            assert not (home / default).exists()

            app.open_dbt_file(str(home), existing)
            app.open_dbt_file(str(home), model)
            # Restore a pending Pages draft as on restart, without autosaving it first.
            dirty = original.replace('# owners', '# owners: keep this unsaved note')
            pages = [{**p, 'document': dirty} if p.get('dbt_file', {}).get('path') == existing else p
                     for p in app.session.workspace['pages']]
            assert app.save_workspace(pages=pages)
            app.dbt_authoring.invalidate()
            await wait_for_missing_sources(pilot, 2)
            popup = app.editor.parent.query_one(RelationHover)
            await pilot.hover(app.editor, offset=cell(app.editor, sql.index('new_group')))
            link = popup._add_source
            # display flips before the compositor assigns the link a clickable region.
            async with asyncio.timeout(5):
                while not link.region or app.get_widget_at(*link.region.offset)[0] is not link:
                    await pilot.pause(0.03)
            assert popup.display and link.display
            assert await pilot.hover(link)
            assert await pilot.click(link)
            await wait_for_missing_sources(pilot, 1)
            assert yaml.safe_load((home / default).read_text())['sources'] == [{'name': 'new_group', 'tables': [{'name': 'orders'}]}]

            app.editor.move_cursor(app.editor.document.get_location_from_index(sql.index('teams')))
            await pilot.press('f9')
            assert popup.display and popup._add_source.display and app.editor.has_focus
            await pilot.press('alt+enter')
            await wait_for_missing_sources(pilot, 0)
            text = file.read_text()
            assert text.startswith('# owners: keep this unsaved note')
            assert yaml.safe_load(text)['sources'] == [{'name': 'people', 'schema': 'workforce',
                                                       'tables': [{'name': 'staff'}, {'name': 'teams'}]}]
            assert app._dbt_page(str(home), existing)['document'] == text
            await pilot.press('f9')
            assert not popup._add_source.display and app.editor.text == sql
        assert workspace(tmp_path).dbt_sources_path == default

    asyncio.run(scenario())


def test_physical_hover_rechecks_changed_project_before_writing(tmp_path, parquet_source):
    home = project(tmp_path, model_path='transform')
    model = 'transform/report.sql'
    put(home, model, 'select * from data')
    path = home / 'transform/sources.yml'
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(150, 54)) as pilot:
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
            app.open_dbt_file(str(home), model)
            await feedback_ready(app, pilot)
            editor = app.editor
            editor.move_cursor((0, editor.text.index('data')))
            await pilot.press('f9')
            popup = editor.parent.query_one(RelationHover)
            assert popup.display and popup._add_source.display
            path.write_text('# added by another editor\nversion: 2\n', encoding='utf-8')
            await pilot.press('alt+enter')
            await feedback_ready(app, pilot)
            assert 'changed' in str(app.query_one('#status').content).lower()
            assert 'sources:' not in path.read_text()
            await pilot.press('f9', 'alt+enter')
            await feedback_ready(app, pilot)
            assert path.read_text().startswith('# added by another editor')
            assert yaml.safe_load(path.read_text())['sources'] == [{'name': 'main', 'tables': [{'name': 'data'}]}]
            await pilot.press('f9')
            assert popup.display and not popup._add_source.display
            assert editor.text == 'select * from data' and not app.session.history

    asyncio.run(scenario())


def test_schema_explorer_add_as_source_injects_into_sources_yml_only_when_dbt_enabled(tmp_path, d1_source):
    from textual.widgets import Static, TabbedContent, Tree
    from datapug.sql import ColumnDef

    home = project(tmp_path)
    d1_source.datasets['"raw"."orders"'] = {
        'rows': None,
        'columns': (ColumnDef('id', 'integer'), ColumnDef('amount', 'numeric')),
    }
    d1_source.datasets['"raw"."customers"'] = {
        'rows': None,
        'columns': (ColumnDef('id', 'integer'), ColumnDef('email', 'text')),
    }
    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace')
    app = DataPugApp(session)

    def find_child(parent, predicate):
        return next((n for n in parent.children if predicate(n)), None)

    async def scenario():
        async with app.run_test(size=(150, 52)) as pilot:
            app.query_one('#explorer-tabs', TabbedContent).active = 'tab-schema'
            await pilot.pause()
            tree = app.query_one('#schema-tree', Tree)

            # With dbt disabled, "Add as source" must NOT appear under tables.
            orders = find_child(tree.root, lambda n: isinstance(n.data, dict) and n.data.get('name') == '"raw"."orders"')
            assert orders is not None
            orders.expand()
            await pilot.pause()
            assert find_child(orders, lambda n: isinstance(n.data, dict) and n.data.get('kind') == 'dbt_add_source') is None

            # Enable dbt and set project home -> "Add as source" appears under each table.
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
            await pilot.pause()
            orders = find_child(tree.root, lambda n: isinstance(n.data, dict) and n.data.get('name') == '"raw"."orders"')
            assert orders is not None
            orders.expand()
            await pilot.pause()
            add_leaf = find_child(orders, lambda n: isinstance(n.data, dict) and n.data.get('kind') == 'dbt_add_source')
            assert add_leaf is not None and add_leaf.label.plain == 'Add as source'

            # Selecting "Add as source" creates models/sources.yml with raw.orders.
            tree.post_message(Tree.NodeSelected(add_leaf))
            await app.workers.wait_for_complete()
            await pilot.pause()
            sources_yml = home / 'models/sources.yml'
            assert sources_yml.exists()
            assert yaml.safe_load(sources_yml.read_text(encoding='utf-8')) == {
                'version': 2,
                'sources': [{'name': 'raw', 'tables': [{'name': 'orders'}]}],
            }

            # Adding a second table from the same schema appends under the existing group.
            customers = find_child(tree.root, lambda n: isinstance(n.data, dict) and n.data.get('name') == '"raw"."customers"')
            assert customers is not None
            customers.expand()
            await pilot.pause()
            add_cust = find_child(customers, lambda n: isinstance(n.data, dict) and n.data.get('kind') == 'dbt_add_source')
            assert add_cust is not None
            tree.post_message(Tree.NodeSelected(add_cust))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert yaml.safe_load(sources_yml.read_text(encoding='utf-8')) == {
                'version': 2,
                'sources': [{'name': 'raw', 'tables': [{'name': 'orders'}, {'name': 'customers'}]}],
            }

            # Re-selecting "Add as source" on an already declared table is idempotent.
            before = sources_yml.read_text(encoding='utf-8')
            tree.post_message(Tree.NodeSelected(add_leaf))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert sources_yml.read_text(encoding='utf-8') == before
            assert 'already declared' in str(app.query_one('#status', Static).content)

            # Disabling dbt removes "Add as source" from the schema tree again.
            assert app.set_dbt_enabled(False)
            await pilot.pause()
            orders = find_child(tree.root, lambda n: isinstance(n.data, dict) and n.data.get('name') == '"raw"."orders"')
            assert orders is not None
            orders.expand()
            await pilot.pause()
            assert find_child(orders, lambda n: isinstance(n.data, dict) and n.data.get('kind') == 'dbt_add_source') is None

    asyncio.run(scenario())
