"""Broken authoring drafts: an exact underline, a working repair, and a native plan oracle."""
import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

import duckdb
import psycopg
import pytest

from datapug.completion.engine import complete
from datapug_dbt.dbt_analysis import analyze_native_sql
from datapug.engine import EngineError, refresh_source_schema
from datapug.sql import ColumnDef, SchemaContext, TableDef
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_query_diagnostic_tui import rendered_at


pytestmark = pytest.mark.intellisense
ROOT = Path(__file__).with_name('broken_sql')
SCHEMA = SchemaContext(tables=(
    TableDef('items', columns=(ColumnDef('id', 'integer'), ColumnDef('label', 'text'), ColumnDef('qty', 'integer'))),
    TableDef('batches', columns=(ColumnDef('id', 'integer'), ColumnDef('item_id', 'integer'), ColumnDef('note', 'text'))),
))
# Empty tables are sufficient: these errors must be provable without examining rows.
TABLES = ('items(id INTEGER PRIMARY KEY, label TEXT, qty INTEGER)',
          'batches(id INTEGER PRIMARY KEY, item_id INTEGER, note TEXT)')


@dataclass(frozen=True)
class Case:
    path: Path
    dialect: str
    bad: str
    token: str
    fix: str
    reason: str
    completion: dict | None = None

    def draft(self):
        text = self.path.read_text(encoding='utf-8')
        assert self.bad and text.count(self.bad) == 1, (self.path, self.bad)
        assert self.token and self.bad.count(self.token) == 1, (self.path, self.token)
        start = text.index(self.bad) + self.bad.index(self.token)
        return text, text.replace(self.bad, self.fix, 1), start

    @property
    def name(self):
        return self.path.relative_to(ROOT).as_posix()


def load_cases():
    cases = []
    for manifest in sorted(ROOT.glob('*/cases.json')):
        entries = json.loads(manifest.read_text(encoding='utf-8'))
        cases.extend(Case(manifest.parent / name, **entry) for name, entry in entries.items())
    assert {c.path for c in cases} == set(ROOT.rglob('*.sql')), 'Every SQL fixture needs an expectation'
    assert len(cases) >= 50, 'The regression corpus must not silently shrink'
    return cases


CASES = load_cases()


@pytest.mark.parametrize('case', CASES, ids=lambda c: c.name)
@pytest.mark.parametrize('shifted', [False, True], ids=['original', 'unicode-crlf-neighbor'])
def test_editor_marks_the_fault_and_accepts_its_repair(case, shifted):
    broken, repaired, start = case.draft()
    token = case.token
    if shifted:
        prefix = "SELECT 'caf\u00e9; \U00020000' AS preceding;\r\n-- ; not another statement\r\n"
        start += len(prefix) + broken.count('\n', 0, start)
        broken = prefix + broken.replace('\n', '\r\n')
        repaired = prefix + repaired.replace('\n', '\r\n')
        token = token.replace('\n', '\r\n')
    problems = [p for p in analyze_native_sql(broken, case.dialect, SCHEMA).diagnostics if p.severity == 'error']
    assert [(p.start, p.end) for p in problems] == [(start, start + len(token))], problems
    assert not problems[0].line_only and case.reason.casefold() in problems[0].message.casefold(), problems
    assert not [p for p in analyze_native_sql(repaired, case.dialect, SCHEMA).diagnostics if p.severity == 'error']


@pytest.mark.parametrize('case', [c for c in CASES if c.completion], ids=lambda c: c.name)
def test_completion_repairs_only_the_authored_identifier(case):
    broken, repaired, _ = case.draft()
    cursor = case.completion['cursor_after']
    assert broken.count(cursor) == 1
    # Both neighboring statements use the same alias for a different shape.
    prefix = 'SELECT page.note FROM batches page;\r\n'
    suffix = '\r\n; SELECT page.qty FROM items page;'
    result = complete(prefix + broken + suffix, len(prefix) + broken.index(cursor) + len(cursor), SCHEMA,
                      dialect=case.dialect, manual=True)
    labels = {item.label for item in result.items}
    assert not labels.intersection(case.completion['forbid']), labels
    assert case.completion['label'] in labels, labels
    choice = next(item for item in result.items if item.label == case.completion['label'])
    start = result.context.start if choice.start is None else choice.start
    end = result.context.end if choice.end is None else choice.end
    text = prefix + broken + suffix
    assert text[:start] + choice.insert + text[end:] == prefix + repaired + suffix


@pytest.fixture(scope='module')
def duckdb_plan():
    with duckdb.connect(config={'enable_external_access': 'false', 'threads': '1'}) as connection:
        for table in TABLES:
            connection.execute('CREATE TABLE ' + table)

        def plan(sql):
            statements = connection.extract_statements('EXPLAIN ' + sql)
            assert len(statements) == 1  # Never run an unprefixed second command.
            return connection.execute(statements[0]).fetchall()

        yield plan, (duckdb.ParserException, duckdb.BinderException, duckdb.CatalogException)


@pytest.fixture
def sqlite_plan(d1_source):
    con = d1_source.con
    with con.operation() as operation:
        for table in TABLES:
            con.raw('CREATE TABLE ' + table, operation)

    def plan(sql):
        with con.operation() as operation:
            return con.raw('EXPLAIN ' + sql, operation, submitted=True)[1]

    return plan, EngineError


@pytest.fixture(scope='module')
def postgres_plan():
    dsn = os.environ.get('DATAPUG_TEST_POSTGRES_DSN')
    if not dsn:
        pytest.skip('Set DATAPUG_TEST_POSTGRES_DSN for native PostgreSQL plan verification')
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute('SET search_path TO pg_temp')
        for table in TABLES:
            connection.execute('CREATE TEMP TABLE ' + table)

        def plan(sql):
            return connection.execute('EXPLAIN ' + sql, prepare=True).fetchall()

        yield plan, psycopg.ProgrammingError


@pytest.mark.parametrize('case', [pytest.param(c, id=c.name, marks=pytest.mark.postgres if c.dialect == 'postgres' else ())
                                  for c in CASES])
def test_native_engine_rejects_original_and_plans_repair(case, request):
    plan, rejection = request.getfixturevalue(case.dialect + '_plan')
    broken, repaired, _ = case.draft()
    with pytest.raises(rejection):
        plan(broken)
    assert plan(repaired)


@pytest.mark.postgres
def test_postgres_plans_identifier_dollars_but_rejects_a_separate_unclosed_tag(postgres_plan):
    from datapug.sql import parse_sql

    plan, rejection = postgres_plan
    valid = 'SELECT cafe\u0301$$ FROM (SELECT 1 AS cafe\u0301$$) x'
    assert parse_sql(valid).statements == (valid,)
    assert plan(valid)
    invalid = 'SELECT cafe\u0301, $tag$unterminated;'
    assert parse_sql(invalid).errors
    with pytest.raises(rejection):
        plan(invalid)


@pytest.mark.parametrize('join', ['SEMI', 'ANTI'])
@pytest.mark.parametrize('lateral', ['', 'LATERAL '])
def test_duckdb_lateral_namespace_matches_binder(duckdb_plan, join, lateral):
    from datapug.completion.context import analyze

    plan, rejection = duckdb_plan
    source = f' FROM items {join} JOIN batches AS b ON b.item_id = items.id'
    query = 'SELECT *' + source + f', {lateral}(SELECT items.id) AS d'
    offset = query.index('items.id)', query.index(', '))
    assert {r.reference for r in analyze(query, offset, SCHEMA, dialect='duckdb').relations} == {'items'}
    assert plan(query)
    with pytest.raises(rejection):
        plan(query[:offset] + 'b.id' + query[offset + len('items.id'):])
    for query, point, expected in (
        ('SELECT *' + source, 'b.item_id', {'items', 'b'}),
        ('SELECT *' + source + ' JOIN batches AS next_b ON next_b.item_id = items.id', 'next_b.item_id', {'items', 'next_b'}),
        ('SELECT items.id' + source, 'items.id', {'items'}),
    ):
        assert {r.reference for r in analyze(query, query.index(point), SCHEMA, dialect='duckdb').relations} == expected
        assert plan(query)


def test_merged_key_does_not_mask_an_unjoined_third_input():
    joined = ' FROM items i JOIN batches b USING (id)'
    for dialect in ('postgres', 'duckdb', 'sqlite'):
        for query in ('SELECT id' + joined, 'SELECT id' + joined + ' NATURAL JOIN items t'):
            assert not [p for p in analyze_native_sql(query, dialect, SCHEMA).diagnostics if p.severity == 'error']
        query = 'SELECT id' + joined + ' JOIN items t ON t.id = i.id'
        errors = [p for p in analyze_native_sql(query, dialect, SCHEMA).diagnostics if p.severity == 'error']
        assert [(p.start, p.end) for p in errors] == [(7, 9)]


def test_native_dialect_exceptions_remain_quiet():
    controls = (
        ('sqlite', 'SELECT id FROM items WHERE qty IN ()'),
        ('sqlite', 'UPDATE items SET qty = 1, qty = 2'),
        ('postgres', 'INSERT INTO items VALUES (42)'),
        ('postgres', 'SELECT EXISTS (SELECT id, label FROM items)'),
        ('duckdb', 'SELECT (1, 2) = (SELECT row(id, qty) FROM items LIMIT 1)'),
        ('duckdb', 'SELECT id AS k FROM items UNION BY NAME SELECT label AS t, id AS k FROM items'),
    )
    for dialect, sql in controls:
        assert not [p for p in analyze_native_sql(sql, dialect, SCHEMA).diagnostics if p.severity == 'error'], sql


def test_unterminated_dollar_body_cannot_offer_sql_or_editor_commands():
    case = next(c for c in CASES if c.path.name == 'combining_mark_dollar_tag.sql')
    broken, repaired, _ = case.draft()
    tail = '\nSELECT b.it FROM batches b'
    inside = complete(broken + tail, len(broken) + len('\nSELECT b.it'), SCHEMA, dialect=case.dialect, manual=True)
    assert inside.context.blocked and not inside.items
    from datapug.completion.context import command_span
    command = broken + '\n\\setup'
    assert command_span(command, len(command), dialect=case.dialect) is None
    outside = complete(repaired + ';' + tail, len(repaired) + 1 + len('\nSELECT b.it'), SCHEMA,
                       dialect=case.dialect, manual=True)
    assert 'b.item_id' in {item.label for item in outside.items}


def test_editor_accepts_mid_token_repair_and_undo_restores_error(d1_source, d1_harness):
    case = next(c for c in CASES if c.path.name == 'derived_output.sql')
    broken, repaired, start = case.draft()
    for table in TABLES:
        d1_harness.connection.execute('CREATE TABLE ' + table)
    refresh_source_schema(d1_source)
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)

    async def exercise():
        async with app.run_test(size=(130, 42)) as pilot:
            before = len(d1_harness.requests)
            editor = app.editor
            editor.load_text(broken)
            editor.focus()
            await feedback_ready(app, pilot)
            loc = editor.document.get_location_from_index
            assert rendered_at(editor, loc(start)).style.underline
            assert not rendered_at(editor, loc(start - 1)).style.underline
            cursor = case.completion['cursor_after']
            editor.move_cursor(loc(broken.index(cursor) + len(cursor)))
            await pilot.press('ctrl+space')
            palette = app.palette
            assert palette.suggestions_visible and case.completion['label'] in palette.view.labels
            steps = (palette.view.labels.index(case.completion['label']) - palette.highlighted) % palette.option_count
            await pilot.press(*(['down'] * steps), session.completion_keys['completion_accept'])
            await feedback_ready(app, pilot)
            assert editor.text == repaired and not any(d.severity == 'error' for d in editor._dbt_diagnostics)
            await pilot.press('ctrl+z')
            await feedback_ready(app, pilot)
            assert editor.text == broken and rendered_at(editor, loc(start)).style.underline
            assert not session.history and len(d1_harness.requests) == before

    asyncio.run(exercise())
