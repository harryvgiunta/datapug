"""SQL backslash commands exercised through their own chooser, including refusals."""
from __future__ import annotations

import json

from textual import events
from textual.widgets import Button, Input, OptionList, Static, TabbedContent, TextArea

from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug.tui.plans import ImportActualPlan, PlanComparison
from datapug.tui.results import PlanTree, ResultsTable
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test
from tests.test_postgres_analysis_pilot import ACTUAL
from tests.test_pg_workload import WorkloadOutput
from tests.test_query_grid_contracts import SqlGate


async def invoke(app, pilot, action, *, at=None):
    editor = app.editor
    document = editor.text
    editor.focus()
    editor.move_cursor(at if at is not None else editor.document.end)
    app.post_message(events.Paste('\\' + action))
    await pilot.press('ctrl+space')
    chooser = app.palette
    assert chooser.suggestions_visible, action
    chooser.highlighted = next(i for i, row in enumerate(chooser.view.entries) if row.action == action)
    await pilot.press(app.session.completion_keys['completion_accept'])
    assert editor.text == document


async def finished(app, pilot):
    await app.workers.wait_for_complete()
    await pilot.pause()


def status(app):
    return str(app.query_one('#status', Static).content)


@async_test
async def test_run_statement_and_preview_commands_execute_only_their_own_sql(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(135, 46)) as pilot:
        grid = app.query_one('#results-table', ResultsTable)
        table = 'CREATE TEMP TABLE palette_log (n int)'
        write = 'INSERT INTO palette_log VALUES (19)'
        sql = f'{table};\n{write};\nSELECT * FROM palette_log'
        app.editor.load_text(sql)
        await invoke(app, pilot, 'compile')
        assert app.query_one('#sql-text', TextArea).text.strip().rstrip(';') == sql
        assert not session.history and parquet_source.con.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name='palette_log'").fetchone() == (0,)
        await invoke(app, pilot, 'run')
        await finished(app, pilot)
        assert parquet_source.con.execute('SELECT * FROM palette_log').fetchall() == [(19,)]
        assert [entry.doc for entry in reversed(session.history)] == [table, write, 'SELECT * FROM palette_log']
        app.editor.load_text('DELETE FROM palette_log;\nSELECT n + 10 AS answer FROM palette_log;\nDELETE FROM palette_log')
        await invoke(app, pilot, 'run-statement', at=(1, 7))
        await finished(app, pilot)
        assert grid.raw_rows == ((29,),) and grid.raw_columns == ('answer',)
        assert parquet_source.con.execute('SELECT * FROM palette_log').fetchall() == [(19,)]
        before = list(session.history)
        app.editor.load_text('   ')
        await invoke(app, pilot, 'run-statement')
        assert 'Not executed' in status(app) and grid.raw_rows == ((29,),)
        app.editor.load_text('SELECT 1 +; DELETE FROM palette_log')
        await invoke(app, pilot, 'run')
        await finished(app, pilot)
        assert app.query_one('#results-error', Static).content and grid.row_count == 0
        assert session.history == before and parquet_source.con.execute('SELECT * FROM palette_log').fetchall() == [(19,)]


@async_test
async def test_busy_source_setup_and_preview_commands_leave_query_owner_untouched(d1_source, d1_harness):
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    gate = SqlGate(d1_harness)
    async with app.run_test(size=(140, 46)) as pilot:
        app.editor.load_text('SELECT query_gate(73)')
        workspace = app.screen
        await invoke(app, pilot, 'add-source')
        assert isinstance(app.screen, AddSourceModal)
        await pilot.press('escape')
        assert session.source is d1_source and app.screen is workspace
        with gate:
            await pilot.press('ctrl+shift+f5')
            await gate.wait()
            app.editor.load_text('DELETE FROM records')
            before = len(d1_harness.requests)
            for action, message in [('add-source', 'Manage connections'), ('setup', 'Setup guide'), ('compile', 'SQL preview')]:
                await invoke(app, pilot, action)
                assert message + ' unavailable' in status(app) and app.screen is workspace
                assert not session.history and len(d1_harness.requests) == before
        await finished(app, pilot)
        assert app.query_one('#results-table', ResultsTable).raw_rows == ((73,),)
        assert d1_harness.connection.execute('SELECT count(*) FROM records').fetchone() == (3,)


@async_test
async def test_problem_function_and_insight_commands_with_and_without_evidence(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    session.save_fn('palette_value', '', 'SELECT 52', '')
    app = DataPugApp(session)
    async with app.run_test(size=(140, 46)) as pilot:
        sql = 'SELECT * FROM '
        app.editor.load_text(sql)
        await invoke(app, pilot, 'fn')
        search = app.query_one('#fn-search', Input)
        search.value = 'not-in-library'
        await pilot.press('down', 'enter')
        assert app.editor.text == sql and app.query_one('#fn-edit-selected', Button).disabled
        search.focus()
        search.value = 'palette_value'
        await pilot.press('down', 'enter')
        assert app.editor.text == sql + 'palette_value()'
        await invoke(app, pilot, 'dreams')
        assert 'Off' in str(app.screen.query_one('#dream-status', Static).content)
        assert not app.screen.query_one('#dream-explain', Button).display
        await pilot.click('#dream-toggle')
        assert '0 retained receipt(s)' in str(app.screen.query_one('#dream-status', Static).content)
        await pilot.click('#dream-close')
        app.editor.load_text('SELECT 1')
        await invoke(app, pilot, 'problems')
        panel = app.query_one('#problems-output-list', OptionList)
        assert panel.has_focus and app.query_one('#result-tabs', TabbedContent).active == 'tab-problems'
        await pilot.press('f', 'n')
        assert app.editor.text == 'SELECT 1' and not session.history


@async_test
async def test_disconnected_plan_commands_and_unresolved_insights_refuse_without_receipts():
    session = Session()
    app = DataPugApp(session)
    async with app.run_test(size=(140, 46)) as pilot:
        draft = 'DELETE FROM forbidden'
        app.editor.load_text(draft)
        workspace = app.screen
        app.copy_to_clipboard('keep clipboard')
        await invoke(app, pilot, 'dreams')
        assert 'resolved, current workspace target' in status(app)
        await invoke(app, pilot, 'explain')
        assert 'Connect to PostgreSQL' in status(app)
        for command in ('pg-workload', 'refresh-pg-schema', 'copy-plan', 'pin-plan', 'compare-plan'):
            await invoke(app, pilot, command)
            assert app.screen is workspace and not list(app.query(PlanTree))
            assert app.clipboard == 'keep clipboard' and not session.source_connected() and not session.history
        await invoke(app, pilot, 'import-plan')
        modal = app.screen
        assert isinstance(modal, ImportActualPlan)
        area = modal.query_one(TextArea)
        area.load_text(draft)
        await pilot.press('ctrl+enter')
        assert app.screen is modal and 'Invalid' in str(modal.query_one('#actual-plan-error', Static).content)
        area.load_text(ACTUAL)
        await pilot.press('ctrl+enter')
        await pilot.pause()
        assert 'origin unverified' in app.query_one(PlanTree).root.label.plain
        await invoke(app, pilot, 'copy-plan')
        assert app.clipboard == ACTUAL
        await invoke(app, pilot, 'pin-plan')
        await invoke(app, pilot, 'compare-plan')
        assert app.screen is workspace and not isinstance(app.screen, PlanComparison)
        assert app.editor.text == draft and not session.history and not session.source_connected()


@async_test
async def test_postgres_palette_plans_counts_and_scoped_refresh(postgres_source):
    source = postgres_source
    session = Session({source.id: source})
    app = DataPugApp(session)
    source.con.execute('CREATE TEMP TABLE palette_plan (n int)')
    source.con.execute('INSERT INTO palette_plan VALUES (42)')
    output = WorkloadOutput()
    async with app.run_test(size=(140, 46), message_hook=output.observe) as pilot:
        app.editor.load_text('SELECT 1')
        await invoke(app, pilot, 'explain')
        await finished(app, pilot)
        await invoke(app, pilot, 'copy-plan')
        assert json.loads(app.clipboard)[0]['Plan']['Node Type'] == 'Result'
        await invoke(app, pilot, 'pin-plan')
        app.editor.load_text('SELECT n FROM palette_plan')
        await invoke(app, pilot, 'explain')
        await finished(app, pilot)
        await invoke(app, pilot, 'compare-plan')
        assert isinstance(app.screen, PlanComparison)
        diff = app.screen.query_one(TextArea).text.splitlines()
        assert any(line.startswith('+') and '"Relation Name": "palette_plan"' in line for line in diff)
        await pilot.press('escape')
        app.editor.load_text('DELETE FROM palette_plan')
        await invoke(app, pilot, 'pg-workload')
        assert app.screen.query_one('#workload-plan', Button).disabled
        await pilot.click('#workload-read')
        await output.wait_for(app.screen.query_one('#workload-output', TextArea), 'Database statistics reset:')
        assert 'Database statistics reset:' in app.screen.query_one('#workload-output', TextArea).text
        await pilot.click('#workload-close')
        schema, = source.con.execute('SELECT nspname FROM pg_namespace WHERE oid=pg_my_temp_schema()').fetchone()
        await invoke(app, pilot, 'refresh-pg-schema')
        app.screen.query_one('#pg-schema-name', Input).value = schema
        await pilot.press('enter')
        await finished(app, pilot)
        assert 'Schema refreshed' in status(app) and any('palette_plan' in name for name in source.datasets)
        assert not session.history and source.con.execute('SELECT * FROM palette_plan').fetchall() == [(42,)]


@async_test
async def test_pane_command_words_in_plan_modal_cannot_change_workspace():
    app = DataPugApp(Session())
    async with app.run_test(size=(130, 45)) as pilot:
        draft = 'SELECT 73'
        app.editor.load_text(draft)
        tabs = app.query_one('#result-tabs', TabbedContent)
        explorer = app.query_one('#explorer-slot')
        explorer_tabs = app.query_one('#explorer-tabs', TabbedContent)
        def panes():
            return (tabs.active, *(tabs.get_tab(name).display for name in ('tab-results', 'tab-sql', 'tab-history')),
                    explorer.display, explorer_tabs.active)
        original = panes()
        await invoke(app, pilot, 'import-plan')
        modal = app.screen
        area = modal.query_one(TextArea)
        for name in ('history', 'pages', 'queries', 'results', 'sql', 'schema'):
            text = '\\' + name
            app.post_message(events.Paste(text))
            await pilot.press('ctrl+space', 'enter')
            assert area.text.endswith(text + '\n') and area.has_focus
            assert app.screen is modal and panes() == original
        await pilot.press('escape')
        assert app.editor.text == draft and not app.session.history


@async_test
async def test_accept_inside_existing_command_removes_its_suffix_not_following_sql(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    session.save_fn('chosen', '', 'SELECT 42', '')
    app = DataPugApp(session)
    async with app.run_test(size=(130, 45)) as pilot:
        app.editor.load_text('SELECT * FROM \\FUNCTIONS WHERE true')
        app.editor.move_cursor((0, len('SELECT * FROM \\FUN')))
        app.editor.focus()
        await pilot.press('ctrl+space', session.completion_keys['completion_accept'])
        assert app.editor.text == 'SELECT * FROM  WHERE true'
        assert app.query_one('#fn-search', Input).has_focus
        await pilot.press('down', 'enter')
        assert app.editor.text == 'SELECT * FROM chosen() WHERE true' and not session.history
