"""An executed star or the Refresh controls bring the editor back to the live catalog."""
import asyncio
import os
from typing import LiteralString
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql as pg
from textual.widgets import TabbedContent, Tree
from textual.widgets.text_area import Selection

from datapug.engine import EngineError
from datapug.sql import TableDef
from datapug.tui.app import DataPugApp
from datapug.tui.query_editor import RelationHover
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests import test_native_engine

isolated_pg = test_native_engine.postgres_source


def table_for(session: Session, name: str) -> TableDef:
    table = session.schema.table_by_name(name, dialect=session.dialect)
    assert table is not None
    return table


def test_query_refreshes_highlight_and_samples_from_the_same_run(d1_source, d1_harness):
    source = d1_source
    session = Session({source.id: source})
    sql = 'SELECT r.* FROM main."records" AS r WHERE r.id = 1'
    draft = sql + ';\nSELECT r.added_9, x.id FROM main."records" r'
    fields = [f'added_{i}' for i in range(10)]
    dataset = table_for(session, 'records').name
    app = DataPugApp(session)

    async def scenario():
        async with app.run_test(size=(145, 48)) as pilot:
            editor = app.editor
            editor.load_text(draft)
            editor.focus()
            await feedback_ready(app, pilot)
            for field in fields:
                d1_harness.connection.execute(f'ALTER TABLE records ADD COLUMN {field} TEXT')
            d1_harness.connection.execute("UPDATE records SET added_9='fresh' WHERE id=1")
            editor.selection = Selection((0, 0), (0, len(sql)))
            await pilot.press('ctrl+enter')
            await app.workers.wait_for_complete()
            await feedback_ready(app, pilot)
            assert app._main_outcome is not None
            assert app._main_outcome.columns == ['id', 'label', *fields]
            assert session.cached_values(source, dataset, 'added_9') == (['fresh'], False)
            assert [draft[d.start:d.end] for d in editor._dbt_diagnostics if d.severity == 'error'] == ['x']
            editor.move_cursor((0, sql.index('r.*')))
            await pilot.press('shift+right')
            assert editor.parent is not None
            hover = editor.parent.query_one(RelationHover)
            assert editor.selected_text == 'r' and hover.display
            assert all(field in str(hover._body.content) for field in fields)
            assert len(session.history) == 1 and editor.text == draft

    asyncio.run(scenario())


@pytest.mark.parametrize('button', ['refresh-schema', 'dbt-refresh'])
def test_refresh_buttons_update_the_catalog_without_executing_the_draft(button, d1_source, d1_harness):
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)

    async def scenario():
        async with app.run_test(size=(155, 50)) as pilot:
            if button == 'dbt-refresh':
                assert app.set_dbt_enabled(True)
                app.query_one('#explorer-tabs', TabbedContent).active = 'tab-dbt'
                await pilot.pause()
            app.editor.load_text('DELETE FROM records')
            d1_harness.connection.execute('ALTER TABLE records RENAME COLUMN label TO city')
            assert await pilot.click('#' + button)
            await app.workers.wait_for_complete()
            await pilot.pause()
            table = table_for(session, 'records')
            assert [col.name for col in table.columns] == ['id', 'city']
            tabs = app.query_one('#explorer-tabs', TabbedContent)
            tabs.active = 'tab-schema'
            node = next(n for n in app.query_one('#schema-tree', Tree).root.children
                        if n.data and n.data.get('name') == table.name)
            node.expand()
            await pilot.pause()
            assert any(n.data and n.data.get('name') == 'city' for n in node.children)
            assert not session.history and app.editor.text == 'DELETE FROM records'
            assert d1_harness.connection.execute('SELECT count(*) FROM records').fetchone() == (3,)

    asyncio.run(scenario())


@pytest.mark.postgres
def test_postgres_external_ddl_reconciles_wire_names_types_and_empty_results(isolated_pg):
    source = isolated_pg
    session = Session({source.id: source})
    identifier = pg.Identifier('public', 'drift_' + uuid4().hex)
    with psycopg.connect(os.environ['DATAPUG_TEST_POSTGRES_DSN'], autocommit=True) as external:
        table = identifier.as_string(external)

        def change(command: LiteralString):
            external.execute(pg.SQL(command).format(identifier))

        change('CREATE TABLE {} (id integer, label varchar(12))')
        try:
            sql = f'SELECT * FROM {table}'
            empty = session.run(sql, record=False)
            assert empty.ok and empty.rows == [] and empty.schema_changed
            assert table_for(session, table).columns[1].type == 'character varying(12)'
            change('ALTER TABLE {} ALTER COLUMN label TYPE varchar(24)')
            assert session.run(sql, record=False).schema_changed
            assert table_for(session, table).columns[1].type == 'character varying(24)'
            change('ALTER TABLE {} RENAME COLUMN label TO "City"')
            change("INSERT INTO {} VALUES (1, 'Paris')")
            nested = f'WITH q AS ({sql}) SELECT q.* FROM q'
            assert session.run(nested, record=False).schema_changed
            assert session.cached_values(source, table, 'City') == (['Paris'], False)
            assert session.cached_values(source, table, 'label') is None
            assert not session.run(nested, record=False).schema_changed
            change('ALTER TABLE {} DROP COLUMN id')
            assert session.run(sql, record=False).schema_changed
            assert [column.name for column in table_for(session, table).columns] == ['City']
        finally:
            change('DROP TABLE {}')


def test_duckdb_fixed_aliases_are_not_table_fields_and_type_drift_is_detected(parquet_source):
    source = parquet_source
    session = Session({source.id: source})
    source.con.execute('CREATE TABLE numbers AS SELECT 42::integer AS n')
    assert session.run('SELECT * FROM numbers', record=False).schema_changed
    old = session.schema
    for statement in ('WITH numbers AS (SELECT 7 AS other) SELECT * FROM numbers',
                      'SELECT * FROM numbers AS v(renamed)',
                      "SELECT count(*), 'not a column' FROM numbers",
                      'SELECT n AS renamed FROM numbers'):
        assert session.run(statement, record=False).ok
        assert session.schema is old
    session.update_settings(value_cache_enabled=False)
    source.con.execute('ALTER TABLE numbers ALTER COLUMN n SET DATA TYPE BIGINT')
    result = session.run('SELECT 1 AS tag, numbers.* FROM numbers WHERE false', record=False)
    assert result.ok and result.rows == [] and result.schema_changed
    assert table_for(session, 'numbers').columns[0].type == 'BIGINT'
    assert session.cached_value_columns == 0


def test_failed_metadata_refresh_keeps_successful_result_and_does_not_sample_stale_labels(d1_source, d1_harness, monkeypatch):
    source = d1_source
    session = Session({source.id: source})
    dataset = table_for(session, 'records').name
    assert session.run('SELECT * FROM records', record=False).rows
    d1_harness.connection.execute('ALTER TABLE records RENAME COLUMN label TO city')

    def fail(_source):
        raise EngineError('Schema discovery unavailable')

    monkeypatch.setattr(session, 'reload_schema', fail)
    outcome = session.run('SELECT * FROM records ORDER BY id')
    assert outcome.ok and not outcome.error and outcome.columns == ['id', 'city']
    assert outcome.rows[0] == [1, 'alpha'] and 'not refreshed' in outcome.status
    assert len(session.history) == 1 and session.cached_values(source, dataset, 'label') is None
    assert table_for(session, 'records').columns[1].name == 'label'
