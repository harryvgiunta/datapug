"""PostgreSQL analysis via workspace gestures; importing a saved plan needs no server."""
from __future__ import annotations

import json
from uuid import uuid4

from textual.widgets import Button, Input, OptionList, Static, TabbedContent, TextArea, Tree

from datapug.sql import quote_identifier, relation_name
from datapug.tui.app import DataPugApp
from datapug.tui.plans import ImportActualPlan, PlanComparison
from datapug.tui.results import PlanTree
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action, choose_run_mode


# Captured on PostgreSQL 18.7 from EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF,
# SUMMARY OFF, BUFFERS OFF, FORMAT JSON) SELECT 42 WHERE false.
ACTUAL = '''[
  {
    "Plan": {
      "Node Type": "Result",
      "Parallel Aware": false,
      "Async Capable": false,
      "Actual Rows": 0.00,
      "Actual Loops": 1,
      "Disabled": false,
      "One-Time Filter": "false"
    },
    "Triggers": [
    ]
  }
]
'''


@async_test
async def test_disconnected_workspace_imports_native_capture_but_never_plans_or_reads_counters():
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(134, 45)) as pilot:
        draft = 'DELETE FROM must_not_execute'
        app.editor.load_text(draft)
        await pilot.click('#query-actions')
        actions = {item.id for item in app.screen.query_one('#query-action-list', OptionList).options}
        assert 'import-plan' in actions
        assert not actions.intersection({'refresh-pg-schema', 'pg-workload', 'copy-plan', 'pin-plan', 'compare-plan'})
        await pilot.press('escape')
        await choose_action(app, pilot, 'import-plan')
        modal = app.screen
        assert isinstance(modal, ImportActualPlan)
        area = modal.query_one('#actual-plan-json', TextArea)
        area.load_text(draft)
        await pilot.press('ctrl+enter')
        assert app.screen is modal and 'Invalid' in str(modal.query_one('#actual-plan-error', Static).content)
        assert draft not in str(modal.query_one('#actual-plan-error', Static).content)
        await pilot.click('#cancel-import')
        assert not list(app.query(PlanTree))
        await choose_action(app, pilot, 'import-plan')
        app.screen.query_one('#actual-plan-json', TextArea).load_text(ACTUAL)
        await pilot.press('ctrl+enter')
        await pilot.pause()
        tabs = app.query_one('#result-tabs', TabbedContent)
        assert tabs.active == 'tab-plan'
        tree = tabs.get_pane('tab-plan').query_one(PlanTree)
        assert 'origin unverified' in tree.root.label.plain
        result, = tree.root.children
        assert 'actual rows/loop=0.0  loops=1' in result.label.plain
        assert [child.label.plain for child in result.children] == ['One-Time Filter: false']
        await choose_action(app, pilot, 'copy-plan')
        assert app.clipboard == ACTUAL
        tree.focus()
        await pilot.press('p', 'c', 'a')
        assert not isinstance(app.screen, PlanComparison) and tabs.active == 'tab-plan'
        await pilot.click('#results-close')
        assert not list(app.query(PlanTree))
        assert not session.history and not session.source_connected() and app.editor.text == draft


@async_test
async def test_real_estimates_pin_compare_and_refuse_write_without_executing(postgres_source):
    session = Session({postgres_source.id: postgres_source})
    app = DataPugApp(session)
    postgres_source.con.execute('CREATE TEMP TABLE pilot_plan (n int)')
    postgres_source.con.execute('INSERT INTO pilot_plan VALUES (73)')
    async with app.run_test(size=(134, 45)) as pilot:
        async def explain(sql):
            app.editor.load_text(sql)
            await pilot.click('#run-query')
            await app.workers.wait_for_complete()
            await pilot.pause()

        app.editor.load_text('SELECT 42')
        await choose_run_mode(app, pilot, 'explain')
        await app.workers.wait_for_complete()
        await pilot.pause()
        tabs = app.query_one('#result-tabs', TabbedContent)
        assert tabs.active == 'tab-plan'
        tree = tabs.get_pane('tab-plan').query_one(PlanTree)
        assert 'ANALYZE off' in tree.root.label.plain
        await choose_action(app, pilot, 'copy-plan')
        estimated = json.loads(app.clipboard)[0]['Plan']
        assert estimated['Node Type'] == 'Result' and estimated['Plan Rows'] == 1 and 'Actual Rows' not in estimated
        await choose_action(app, pilot, 'pin-plan')
        await explain('SELECT * FROM (VALUES (1), (2)) AS t(n)')
        await choose_action(app, pilot, 'compare-plan')
        comparison = app.screen
        assert isinstance(comparison, PlanComparison)
        diff = comparison.query_one(TextArea).text.splitlines()
        assert any(line.startswith('-') and '"Plan Rows": 1' in line for line in diff)
        assert any(line.startswith('+') and '"Plan Rows": 2' in line for line in diff)
        await pilot.click('#close-comparison')
        await explain('DELETE FROM pilot_plan')
        assert 'Not explained' in str(app.query_one('#status', Static).content)
        assert postgres_source.con.execute('SELECT * FROM pilot_plan').fetchall() == [(73,)]
        assert not session.history and app.editor.text == 'DELETE FROM pilot_plan'


@async_test
async def test_scoped_refresh_changes_catalog_only_on_success_and_keeps_draft(postgres_source):
    source = postgres_source
    session = Session({source.id: source})
    app = DataPugApp(session)
    schema = 'Pilot Scope ' + uuid4().hex
    table = relation_name(schema, 'Mixed Relation')
    async with app.run_test(size=(134, 45)) as pilot:
        draft = 'DELETE FROM ' + table
        app.editor.load_text(draft)
        source.con.execute('BEGIN')
        try:
            source.con.execute('CREATE SCHEMA ' + quote_identifier(schema))
            source.con.execute('CREATE TABLE ' + table + ' ("Case Field" int)')
            source.con.execute('INSERT INTO ' + table + ' VALUES (31)')
            await choose_action(app, pilot, 'refresh-pg-schema')
            modal = app.screen
            modal.query_one(Input).value = ''
            await pilot.press('enter')
            assert app.screen is modal and modal.query_one('#pg-schema-refresh', Button).disabled
            modal.query_one(Input).value = schema
            await pilot.click('#pg-schema-cancel')
            assert session.schema.table_by_name(table) is None
            await choose_action(app, pilot, 'refresh-pg-schema')
            app.screen.query_one(Input).value = schema
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert 'Schema refreshed' in str(app.query_one('#status', Static).content)
            assert set(source.datasets) == {table}
            assert [column.name for column in session.schema.table_by_name(table).columns] == ['Case Field']
            tree = app.query_one('#schema-tree', Tree)
            await pilot.click(app.query_one('#explorer-tabs', TabbedContent).get_tab('tab-schema'))
            dataset, = [node for node in tree.root.children if 'Mixed Relation' in node.label.plain]
            tree.focus()
            tree.move_cursor(dataset)
            await pilot.press('enter')
            definition, = [node for node in dataset.children if node.label.plain == 'Definition']
            tree.move_cursor(definition)
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            await pilot.pause()
            viewer = app.screen.query_one('#catalog-definition-text', TextArea)
            assert viewer.read_only and viewer.text.splitlines() == [
                '-- Column and constraint definitions (not a complete CREATE statement)', '"Case Field" integer',
            ]
            await pilot.click('#catalog-definition-copy')
            assert app.clipboard == viewer.text
            await pilot.click('#catalog-definition-close')
            assert app.editor.text == draft and session.tx_state().open
            await choose_action(app, pilot, 'refresh-pg-schema')
            app.screen.query_one(Input).value = schema + ' missing'
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert 'unavailable' in str(app.query_one('#status', Static).content).lower()
            assert set(source.datasets) == {table} and session.tx_state().open
            assert source.con.execute('SELECT * FROM ' + table).fetchall() == [(31,)]
            assert app.editor.text == draft and not session.history
        finally:
            source.con.execute('ROLLBACK')
