"""Workload receipts are local, bounded, and collected only on explicit review."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from textual.widgets import Button, Select, TextArea

from datapug.engine import EngineError, refresh_source_schema, transaction_open
from datapug.engine.pg_workload import (
    INDEX_LIMIT, SHAPE_LIMIT, Evidence, Index, Shape, Table, _estimate, collect_workload,
)
from datapug.sql import relation_name
from datapug.tui.app import DataPugApp
from datapug.tui.pg_workload import PgWorkloadScreen, format_evidence
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source
from tests.toolbar_support import choose_action


NOW = datetime(2026, 1, 1, tzinfo=UTC)
TABLE = Table('"public"."events"', (('Status', 'text'),), False, (), False, 3, 1, 0, 2)


def evidence(*, schema='public', predicate="(e.\"Status\" = 'synthetic-private-value'::text)", query_id=-4):
    node = {'Node Type': 'Seq Scan', 'Schema': schema, 'Relation Name': 'events', 'Alias': 'e',
            'Plan Rows': 4, 'Total Cost': 2.5, 'Output': ["'synthetic-private-value'"], 'Filter': predicate}
    result = _estimate({'plan': [{'Query Identifier': query_id, 'Plan': node}]}, TABLE)
    return Evidence(NOW, NOW, True, 'Current role', NOW, (Shape(-4, 5, 60.0, 5, NOW),), False, TABLE, result)


def test_matched_plan_uses_physical_columns_but_discards_expressions_and_literals():
    e = evidence()
    assert e.estimate.filter_column == 'Status'
    assert e.estimate.query_id == -4
    text = format_evidence(e)
    assert 'index leading with "Status"' in text and 'speedup is unmeasured' in text
    assert 'synthetic-private-value' not in repr(e) and 'synthetic-private-value' not in text
    assert '0 deleted' in text and '3 inserted' in text
    existing = Index('events_unique', True, False, 'unique_status', True, 0, 'UNIQUE INDEX', 'Status')
    kept = replace(e, table=replace(TABLE, indexes=(existing,)))
    assert 'existing index leads with' in kept.review()
    text = format_evidence(kept)
    assert 'constraint unique_status' in text and 'scans 0' in text and 'drop' not in text.lower()


@pytest.mark.parametrize('kwargs', [
    {'schema': 'other'}, {'query_id': 77}, {'query_id': None},
    {'predicate': '(e.unknown_col = 1)'}, {'predicate': '(e."Status" = other."Status")'},
    {'predicate': '(e."Status" = 1 OR false)'}, {'predicate': '(lower(e."Status") = 1)'},
])
def test_unmatched_or_ambiguous_plan_never_suggests_an_index(kwargs):
    assert 'Candidate for comparison' not in evidence(**kwargs).review()


@pytest.mark.parametrize('delta', [
    {'shapes': ()}, {'database_reset': None}, {'extension_reset': None}, {'tracking_counts': False},
    {'shapes': (Shape(-4, 4, 20.0, 2, None),)}, {'shapes': (Shape(-4, 1, 20.0, 2, NOW),)},
    {'table': replace(TABLE, indexes_cut=True)}, {'table': replace(TABLE, updates=None)},
    {'estimate': _estimate({'plan': None}, TABLE)},
])
def test_suggestions_withheld_when_required_receipt_is_missing(delta):
    assert 'Candidate for comparison' not in replace(evidence(), **delta).review()


def test_other_native_backends_are_not_queried(parquet_source):
    with pytest.raises(EngineError, match='PostgreSQL'):
        collect_workload(parquet_source)


def test_role_transaction_timeout_and_lane_ownership(postgres_source):
    s = postgres_source
    s.con.execute('BEGIN')
    try:
        with pytest.raises(EngineError, match='open transaction'):
            collect_workload(s)
        assert transaction_open(s)
    finally:
        s.con.rollback()
    with s._lock, ThreadPoolExecutor(max_workers=1) as executor:
        with pytest.raises(EngineError, match='busy'):
            executor.submit(collect_workload, s).result(timeout=1)
    previous = s.con.execute('SHOW statement_timeout').fetchone()
    s.con.execute("SET statement_timeout='800ms'")
    try:
        result = collect_workload(s)
        assert result.observed is not None and result.estimate is None
        assert s.con.execute('SHOW statement_timeout').fetchone() == ('800ms',)
        assert not transaction_open(s)
    finally:
        s.con.execute("SELECT pg_catalog.set_config('statement_timeout', %s, false)", previous)


def test_index_definitions_permissions_and_plan_use_real_catalog(postgres_source):
    s = postgres_source
    s.con.execute('CREATE TEMP TABLE workload_items(id int PRIMARY KEY, payload text)')
    s.con.execute('CREATE INDEX workload_partial ON workload_items(lower(payload)) INCLUDE(id) WHERE id > 0')
    refresh_source_schema(s)
    table = next(name for name, meta in s.datasets.items() if meta['temp'] and 'workload_items' in name)
    before = s.con.execute('SELECT oid FROM pg_catalog.pg_extension ORDER BY oid').fetchall()
    e = collect_workload(s, table, approved_sql="SELECT id FROM workload_items WHERE payload='generated-literal'")
    assert e.table.name == table and ('payload', 'text') in e.table.columns
    assert len(e.table.indexes) == 2
    by_name = {i.name: i for i in e.table.indexes}
    assert by_name['workload_items_pkey'].unique and by_name['workload_items_pkey'].constraint == 'workload_items_pkey'
    partial = by_name['workload_partial']
    assert not partial.unique and partial.first_key is None
    assert all(fragment in partial.definition for fragment in ('lower(payload)', 'INCLUDE (id)', 'WHERE'))
    assert e.estimate.nodes and 'generated-literal' not in repr(e)
    assert s.con.execute('SELECT oid FROM pg_catalog.pg_extension ORDER BY oid').fetchall() == before
    with pytest.raises(EngineError):
        collect_workload(s, table, approved_sql='DELETE FROM workload_items')
    s.con.execute('DROP TABLE workload_items')
    with pytest.raises(EngineError, match='no longer visible'):
        collect_workload(s, table)


def test_column_grant_withholds_definitions_without_blocking_own_counters(postgres_source):
    source = postgres_source
    role, schema = ('workload_' + uuid4().hex for _ in range(2))
    target = relation_name(schema, 'items')
    con = source.con
    with con.transaction():
        con.execute(f'CREATE ROLE {role} NOLOGIN')
        con.execute(f'CREATE SCHEMA {schema}')
        con.execute(f'CREATE TABLE {target}(allowed int, private_column text)')
        con.execute(f'CREATE INDEX private_index ON {target}(allowed) INCLUDE(private_column)')
        con.execute(f'GRANT USAGE ON SCHEMA {schema} TO {role}')
        con.execute(f'GRANT SELECT (allowed) ON {target} TO {role}')
    try:
        # Cache as the owner first: the subsequent read must enforce the effective role's live grants.
        refresh_source_schema(source)
        con.execute(f'SET ROLE {role}')
        e = collect_workload(source, target, approved_sql=f'SELECT allowed FROM {target} WHERE allowed=1')
        assert e.table is None and e.table_withheld and e.estimate is not None
        assert e.extension_status and e.observed
        rendered = format_evidence(e)
        assert 'column grants only' in rendered
        assert 'private_column' not in rendered and 'private_index' not in rendered
    finally:
        con.execute('RESET ROLE')
        with con.transaction():
            con.execute(f'DROP SCHEMA {schema} CASCADE')
            con.execute(f'DROP ROLE {role}')


def test_only_own_top_level_numeric_shapes_survive_the_counter_query(postgres_source, monkeypatch):
    # Exercise the real SQL against generated counters, without installing an extension or reading real SQL text.
    s = postgres_source
    s.con.execute('''CREATE TEMP TABLE workload_counters (dbid oid, userid oid, toplevel boolean,
        queryid bigint, calls bigint, total_exec_time float8, rows bigint, stats_since timestamptz)''')
    s.con.execute('''CREATE FUNCTION pg_temp.pg_stat_statements(showtext boolean)
        RETURNS SETOF pg_temp.workload_counters LANGUAGE sql AS
        $$ SELECT * FROM pg_temp.workload_counters WHERE NOT showtext $$''')
    db, role = s.con.execute('''SELECT d.oid, r.oid FROM pg_catalog.pg_database d, pg_catalog.pg_roles r
        WHERE d.datname=current_database() AND r.rolname=current_user''').fetchone()
    with s.con.cursor() as cur:
        cur.executemany('INSERT INTO workload_counters VALUES(%s,%s,%s,%s,1,%s,3,now())',
                        [(db, role, True, n, n) for n in range(1, SHAPE_LIMIT + 2)]
                        + [(0, role, True, 901, 999), (db, 0, True, 902, 999), (db, role, False, 903, 999)])
    discovery = '''SELECT nspname, true, ARRAY['toplevel','total_exec_time','stats_since'], true,
        {view_grant}, false FROM pg_catalog.pg_namespace WHERE oid=pg_catalog.pg_my_temp_schema()'''
    monkeypatch.setattr('datapug.engine.pg_workload._EXTENSION', discovery.format(view_grant='true'))
    e = collect_workload(s)
    assert [q.query_id for q in e.shapes] == list(range(SHAPE_LIMIT + 1, 1, -1))
    assert e.shapes_cut and e.extension_reset is None and all(q.since for q in e.shapes)
    monkeypatch.setattr('datapug.engine.pg_workload._EXTENSION', discovery.format(view_grant='false'))
    denied = collect_workload(s)
    assert not denied.shapes and 'permission' in denied.extension_status.lower()


def test_truncated_inventory_never_looks_complete(postgres_source):
    s = postgres_source
    s.con.execute('CREATE TEMP TABLE workload_many (id int)')
    for n in range(INDEX_LIMIT + 1):
        s.con.execute(f'CREATE INDEX workload_{n} ON workload_many (id)')
    refresh_source_schema(s)
    name = next(name for name in s.datasets if 'workload_many' in name)
    t = collect_workload(s, name).table
    assert len(t.indexes) == INDEX_LIMIT and t.indexes_cut


def test_screen_collects_only_after_authorization_and_discards_on_edit(postgres_source, tmp_path):
    source = postgres_source
    source.con.execute('CREATE TEMP TABLE pilot_workload (id int PRIMARY KEY, payload text)')
    source.con.execute("INSERT INTO pilot_workload VALUES (17, 'private-literal')")
    refresh_source_schema(source)
    name = next(name for name, meta in source.datasets.items() if meta['temp'] and 'pilot_workload' in name)
    session = Session({source.id: source}, data_dir=tmp_path / 'workload-ui')

    async def scenario():
        app = DataPugApp(session)
        output = WorkloadOutput()
        async with app.run_test(size=(132, 44), message_hook=output.observe) as pilot:
            app.editor.load_text('DELETE FROM pilot_workload')
            await choose_action(app, pilot, 'pg-workload')
            screen = app.screen
            assert isinstance(screen, PgWorkloadScreen)
            editor = screen.query_one('#workload-sql', TextArea)
            out = screen.query_one('#workload-output', TextArea)
            plan = screen.query_one('#workload-plan', Button)
            assert not editor.text and plan.disabled
            plan.active_effect_duration = 0  # Allow both deliberate clicks without animation debounce.
            screen.query_one('#workload-table', Select).value = name
            editor.load_text("SELECT id FROM pilot_workload WHERE payload = 'private-literal'")
            await pilot.pause()
            await output.wait_for(out, 'No evidence collected for this selection.')
            assert out.text == 'No evidence collected for this selection.'
            await pilot.click('#workload-read')
            await output.wait_for(out, 'Database statistics reset:')
            assert name in out.text and 'pilot_workload_pkey' in out.text and 'payload: text' in out.text
            assert 'Approved estimate' not in out.text and 'private-literal' not in out.text
            await pilot.click('#workload-plan')
            await output.wait_for(out, 'Approved estimate')
            assert 'Approved estimate' in out.text and 'private-literal' not in out.text
            editor.load_text('DELETE FROM pilot_workload')
            await pilot.pause()
            await output.wait_for(out, 'No evidence collected for this selection.')
            assert out.text == 'No evidence collected for this selection.'
            await pilot.click('#workload-plan')
            await output.wait_for(out, 'Read-only tools accept a single non-mutating query only')
            assert out.text == 'Read-only tools accept a single non-mutating query only'
            await pilot.click('#workload-close')
            assert app.screen is not screen and app.editor.text == 'DELETE FROM pilot_workload'
            assert not session.history and source.con.execute('SELECT * FROM pilot_workload').fetchall() == [(17, 'private-literal')]
    asyncio.run(scenario())


class WorkloadOutput:
    """Wake only on publication to the workload modal's visible result area."""

    def __init__(self):
        self.changed = asyncio.Event()

    def observe(self, message):
        if isinstance(message, TextArea.Changed) and message.text_area.id == 'workload-output':
            self.changed.set()

    async def wait_for(self, area, marker):
        try:
            async with asyncio.timeout(5):
                while marker not in area.text:
                    self.changed.clear()
                    await self.changed.wait()
        except TimeoutError:
            pytest.fail(f'Expected {marker!r} in workload output; got {area.text!r}')
