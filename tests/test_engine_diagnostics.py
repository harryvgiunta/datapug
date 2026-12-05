"""Locations refer to editor SQL, never to provider messages or control statements."""
import json

import httpx
import psycopg
from psycopg.pq import DiagnosticField
import pytest

from datapug.engine import EngineError, execute_sql, explain_sql, prepare_sql
from datapug.engine.datasources import _safe_error
from tests.d1_support import API_TOKEN
from tests.test_d1_engine import _transport
from tests.test_native_engine import postgres_source


@pytest.mark.parametrize('action', ['execute', 'page', 'prepare'])
def test_duckdb_missing_column_after_unicode_crlf(parquet_source, action):
    sql = "-- private comment\r\nSELECT 'é🌱', private_column FROM data"
    with pytest.raises(EngineError) as caught:
        if action == 'prepare':
            prepare_sql(parquet_source, sql)
        else:
            execute_sql(parquet_source, sql, readonly=True, offset=int(action == 'page'))
    assert caught.value.position == sql.index('private_column') + 1
    assert caught.value.sqlstate == '42703'
    assert 'private' not in str(caught.value) and '🌱' not in str(caught.value)


@pytest.mark.parametrize('projection', ['private_column, private_column', '(SELECT private_column)',
                                        "concat(private_column, 'secret')"])
def test_unpositioned_page_error_does_not_guess_in_complex_projections(parquet_source, projection):
    with pytest.raises(EngineError) as caught:
        execute_sql(parquet_source, f'SELECT {projection} FROM data', readonly=True, offset=1)
    assert caught.value.sqlstate == '42703' and caught.value.position is None
    assert 'private_column' not in str(caught.value) and 'secret' not in str(caught.value)


@pytest.mark.parametrize(('tail', 'term'), [(' )', ')'), (' +', '')])
def test_duckdb_native_parser_offsets(parquet_source, tail, term):
    sql = "SELECT 'é🌱'" + tail
    with pytest.raises(EngineError) as caught:
        execute_sql(parquet_source, sql)
    assert caught.value.position == (sql.index(term) if term else len(sql)) + 1
    assert 'é' not in str(caught.value)


def test_duckdb_view_definition_position_is_not_the_callers(parquet_source):
    execute_sql(parquet_source, 'CREATE TABLE base(private_col INT)')
    execute_sql(parquet_source, 'CREATE VIEW broken AS SELECT private_col FROM base')
    execute_sql(parquet_source, 'ALTER TABLE base RENAME COLUMN private_col TO replacement')
    # Long enough for the stored view's position to be within bounds, but not evidence.
    with pytest.raises(EngineError) as caught:
        execute_sql(parquet_source, 'SELECT /* long private caller comment */ * FROM broken')
    assert caught.value.position is None and caught.value.sqlstate == '42703'
    assert 'private' not in str(caught.value)


@pytest.mark.parametrize('source_name', ['parquet_source', 'd1_source'])
@pytest.mark.parametrize(('values', 'state'), [('(1, 5)', '23505'), ('(2, NULL)', '23502'),
                                              ('(3, -1)', '23514'), ('(4)', '21000')])
def test_constraints_and_arity_have_curated_hints(request, source_name, values, state):
    source = request.getfixturevalue(source_name)
    execute_sql(source, 'CREATE TABLE private_target(k INTEGER PRIMARY KEY, v INTEGER NOT NULL CHECK (v >= 0))')
    execute_sql(source, 'INSERT INTO private_target VALUES (1, 1)')
    with pytest.raises(EngineError) as caught:
        execute_sql(source, f'INSERT INTO private_target VALUES {values}')
    assert caught.value.sqlstate == state and 'Hint: ' in str(caught.value)
    assert 'private_target' not in str(caught.value) and caught.value.position is None


@pytest.mark.parametrize(('value', 'expected'), [(b'1', None), (b'8', None), (b'9', 1), (b'18', 10), (b'19', None)])
def test_postgres_cursor_prefix_and_native_eof(value, expected):
    exc = psycopg.errors.SyntaxError('private-driver-message', info={
        DiagnosticField.STATEMENT_POSITION: value, DiagnosticField.INTERNAL_POSITION: b'1',
        DiagnosticField.INTERNAL_QUERY: b'SELECT private', DiagnosticField.MESSAGE_HINT: b'private hint',
    })
    native = 'EXPLAIN ' + "SELECT 'é"  # 8-character prefix, 9-character editor SQL
    error = _safe_error(exc, sql=native, position_offset=8)
    assert error.position == expected and 'private' not in str(error)
    assert _safe_error(exc).position is None  # A control command has no source span.


@pytest.mark.parametrize('action', ['declare', 'prepare', 'explain', 'direct'])
def test_postgres_live_command_boundaries(postgres_source, action):
    sql = "-- private comment\r\nSELECT 'é🌱', private_column"
    if action == 'direct':
        # A locking clause selects the original native command rather than DECLARE.
        sql += ' FROM (VALUES (1)) AS t(id) FOR UPDATE'
    with pytest.raises(EngineError) as caught:
        if action == 'prepare':
            prepare_sql(postgres_source, sql)
        elif action == 'explain':
            explain_sql(postgres_source, sql)
        else:
            execute_sql(postgres_source, sql, readonly=action == 'declare')
    assert caught.value.position == sql.index('private_column') + 1
    assert 'private' not in str(caught.value) and '🌱' not in str(caught.value)


def test_postgres_live_eof(postgres_source):
    sql = "SELECT 'é🌱' ||"
    with pytest.raises(EngineError) as caught:
        execute_sql(postgres_source, sql, readonly=True)
    assert caught.value.position == len(sql) + 1


@pytest.mark.parametrize('readonly', [True, False])
def test_actual_sqlite_named_error_without_offset(d1_source, d1_harness, readonly):
    sql = '  -- é\r\nSELECT missing_private;'
    d1_harness.requests.clear()
    with pytest.raises(EngineError) as caught:
        execute_sql(d1_source, sql, readonly=readonly)
    assert caught.value.position == sql.index('missing_private') + 1
    assert caught.value.sqlstate == '42703' and 'private' not in str(caught.value)
    assert len(d1_harness.requests) == 1


@pytest.mark.parametrize('stage', ['native', 'explain', 'page', 'suffix', 'prefix'])
def test_d1_cloudflare_byte_offsets_in_owned_requests(d1_source, d1_harness, stage):
    # A real SQLite EXPLAIN is used when we need to reach the guarded page request.
    sql = f" \r\nSELECT 'é🌱{API_TOKEN}', id FROM records;  "
    calls = []

    def handler(request):
        native = json.loads(request.content)['sql']
        calls.append(native)
        if stage in {'page', 'suffix'} and native.startswith('EXPLAIN '):
            return d1_harness.handle(request)
        token = {'prefix': 'EXPLAIN', 'suffix': '_datapug_read'}.get(stage, 'id')
        index = len(native[:native.index(token)].encode('utf-8'))
        message = f'D1_ERROR: near "{token}": syntax error at offset {index}: SQLITE_ERROR'
        return httpx.Response(400, json={'success': False, 'errors': [{'code': 7500, 'message': message}]})

    with _transport(d1_source, handler), pytest.raises(EngineError) as caught:
        execute_sql(d1_source, sql, readonly=stage != 'native', offset=int(stage in {'page', 'suffix'}))
    assert caught.value.position == (None if stage in {'prefix', 'suffix'} else sql.index('id') + 1)
    assert API_TOKEN not in str(caught.value) and '🌱' not in str(caught.value)
    assert len(calls) == (2 if stage in {'page', 'suffix'} else 1)


@pytest.mark.parametrize('message', [
    'no such column: x',  # repeated x: names alone are insufficient
    'no such column: x at offset 9: SQLITE_ERROR',  # split code point
    'no such column: x at offset 99: SQLITE_ERROR',
    'no such column: x at offset -1: SQLITE_ERROR',
    'no such column: x at offset 0: SQLITE_ERROR',  # points at SELECT
    'no such column: x at offset 13: SQLITE_ERROR followed by private text',
    'no such column: private at offset 13: SQLITE_ERROR',
])
def test_d1_unverified_remote_locations_are_omitted(d1_source, message):
    sql = "SELECT '🌱', x, x"
    def handler(request):
        return httpx.Response(200, json={'success': True, 'result': [{'success': False, 'error': message}]})
    with _transport(d1_source, handler), pytest.raises(EngineError) as caught:
        execute_sql(d1_source, sql)
    assert caught.value.position is None and caught.value.sqlstate == '42703'
    assert 'private' not in str(caught.value) and '🌱' not in str(caught.value)


def test_postgres_live_control_query_does_not_point_into_editor(postgres_source, monkeypatch):
    from datapug.engine import execute

    def failing_control(con, words, tokens):
        con.execute('SELECT private_control_column')

    monkeypatch.setattr(execute, '_pg_previewable', failing_control)
    with pytest.raises(EngineError) as caught:
        execute_sql(postgres_source, 'SELECT 1234567890')
    assert caught.value.sqlstate == '42703' and caught.value.position is None
    assert 'at character' not in str(caught.value) and 'private' not in str(caught.value)


def test_d1_conflicting_response_does_not_publish_position(d1_source):
    message = 'no such column: x at offset 7: SQLITE_ERROR'
    def handler(request):
        return httpx.Response(400, json={'success': False, 'errors': [{'message': message}, {'message': API_TOKEN}]})
    with _transport(d1_source, handler), pytest.raises(EngineError) as caught:
        execute_sql(d1_source, 'SELECT x')
    assert caught.value.sqlstate == '42703' and caught.value.position is None
    assert API_TOKEN not in str(caught.value)


def test_duckdb_failed_transaction_has_actionable_message(parquet_source):
    execute_sql(parquet_source, 'BEGIN')
    with pytest.raises(EngineError, match='input format'):
        execute_sql(parquet_source, "SELECT 'private'::INT")
    with pytest.raises(EngineError, match='ROLLBACK') as caught:
        execute_sql(parquet_source, 'SELECT 1')
    assert caught.value.position is None and caught.value.sqlstate == '25P02'
    execute_sql(parquet_source, 'ROLLBACK')


@pytest.mark.parametrize(('expr', 'anchor'), [("CAST('private-literal' AS INT)", 'CAST'),
                                              ("'private-literal'::INT", '::')])
def test_duckdb_explicit_cast_has_verified_position(parquet_source, expr, anchor):
    sql = "SELECT 'é', " + expr
    with pytest.raises(EngineError) as caught:
        execute_sql(parquet_source, sql)
    assert caught.value.position == sql.index(anchor) + 1
    assert caught.value.sqlstate == '22P02' and 'private' not in str(caught.value)


def test_duckdb_view_offset_coincides_with_the_same_caller_token(parquet_source):
    execute_sql(parquet_source, 'CREATE TABLE base(bad INT)')
    execute_sql(parquet_source, 'CREATE VIEW broken AS SELECT bad FROM base')
    execute_sql(parquet_source, 'ALTER TABLE base RENAME COLUMN bad TO replacement')
    # DuckDB attributes byte 29 to 'bad' in CREATE VIEW, even though the
    # identically positioned caller reference isn't bound before the view fails.
    caller = 'SELECT'.ljust(29) + 'bad FROM broken'
    with pytest.raises(EngineError) as caught:
        execute_sql(parquet_source, caller)
    assert caught.value.sqlstate == '42703' and caught.value.position is None


def test_duckdb_positionless_page_does_not_trust_replaced_data_view(parquet_source):
    execute_sql(parquet_source, 'CREATE TABLE base(bad INT, id INT)')
    execute_sql(parquet_source, 'CREATE OR REPLACE VIEW data AS SELECT bad FROM base')
    execute_sql(parquet_source, 'ALTER TABLE base DROP COLUMN bad')
    with pytest.raises(EngineError) as caught:
        execute_sql(parquet_source, 'SELECT bad FROM data', readonly=True, offset=1)
    assert caught.value.sqlstate == '42703' and caught.value.position is None


@pytest.mark.parametrize('catalog_changed', [False, True])
@pytest.mark.parametrize('offset', [0, 1])
def test_duckdb_relation_free_page_recovers_missing_projection(parquet_source, catalog_changed, offset):
    if catalog_changed:
        execute_sql(parquet_source, 'CREATE TABLE other(i INTEGER)')
    sql = "SELECT '界', private_missing"
    with pytest.raises(EngineError) as caught:
        execute_sql(parquet_source, sql, readonly=True, offset=offset)
    assert caught.value.sqlstate == '42703' and caught.value.position == sql.index('private_missing') + 1
    assert 'private_missing' not in str(caught.value)


def test_postgres_routine_internal_query_has_no_caller_span(postgres_source):
    execute_sql(postgres_source, "CREATE FUNCTION pg_temp.datapug_private() RETURNS int LANGUAGE plpgsql AS $$"
                "BEGIN EXECUTE 'SELECT private_inner_name'; RETURN 1; END $$")
    with pytest.raises(EngineError) as caught:
        execute_sql(postgres_source, 'SELECT pg_temp.datapug_private() AS private_inner_name')
    assert caught.value.sqlstate == '42703' and caught.value.position is None
    assert 'private' not in str(caught.value)


@pytest.mark.parametrize('source_name', ['parquet_source', pytest.param('postgres_source', marks=pytest.mark.postgres)])
def test_prepare_wraps_only_the_statement_and_restores_its_offset(request, source_name):
    source = request.getfixturevalue(source_name)
    prefix = '; -- private skipped 界\r\n ;   '
    prepare_sql(source, prefix + 'SELECT 42;')
    sql = prefix + "SELECT '界', absent_field;"
    with pytest.raises(EngineError) as caught:
        prepare_sql(source, sql)
    assert caught.value.position == sql.index('absent_field') + 1
    assert 'private' not in str(caught.value)


def test_postgres_cursor_wraps_only_one_executable_statement(postgres_source):
    result = execute_sql(postgres_source, '; -- ignored\n; SELECT 42;   ', readonly=True)
    assert result['rows'] == [[42]]


@pytest.mark.parametrize(('fields', 'unique'), [("'界', 12, private_missing", True),
                                               ('private_missing, PRIVATE_MISSING', False)])
def test_d1_relation_free_projection_requires_one_candidate(d1_source, d1_harness, fields, unique):
    sql = '  SELECT ' + fields + ';'
    d1_harness.requests.clear()
    with pytest.raises(EngineError) as caught:
        execute_sql(d1_source, sql, readonly=True)
    assert caught.value.position == (sql.index('private_missing') + 1 if unique else None)
    assert caught.value.sqlstate == '42703' and 'private' not in str(caught.value)
    assert len(d1_harness.requests) == 1


def test_d1_offsetless_stored_view_does_not_blame_matching_projection(d1_source, d1_harness):
    execute_sql(d1_source, 'CREATE VIEW broken AS SELECT private_missing FROM records')
    d1_harness.requests.clear()
    with pytest.raises(EngineError) as caught:
        execute_sql(d1_source, 'SELECT private_missing FROM broken', readonly=True)
    assert caught.value.position is None and caught.value.sqlstate == '42703'
    assert len(d1_harness.requests) == 1 and 'private' not in str(caught.value)


@pytest.mark.parametrize(('projection', 'source', 'marker'), [
    ('d /* missing */ . "private field"', 'data AS d', '"private field"'),
    ('main.data.private_missing', 'data', 'private_missing'),
    ('id', 'main.private_table', 'private_table'),
])
def test_duckdb_qualified_error_points_at_failing_identifier(parquet_source, projection, source, marker):
    sql = f"-- {marker}\r\nSELECT '界',\r\n{projection}\r\nFROM {source}"
    with pytest.raises(EngineError) as caught:
        execute_sql(parquet_source, sql)
    assert caught.value.position == sql.rindex(marker) + 1
    assert 'private' not in str(caught.value)


@pytest.mark.parametrize('unique', [False, True])
def test_d1_syntax_without_offset_requires_unique_malformed_clause(d1_source, unique):
    sql = "SELECT 'FROM', id, -- FROM\r\nFROM records"
    if not unique:
        sql += ' WHERE id IN (SELECT id FROM records)'
    with pytest.raises(EngineError) as caught:
        execute_sql(d1_source, sql, readonly=True)
    assert caught.value.sqlstate == '42601'
    assert caught.value.position == (sql.index('FROM records') + 1 if unique else None)


def test_postgres_binds_qualified_missing_field_at_reported_reference(postgres_source):
    sql = "-- missing from preceding comment\r\nSELECT '界',\r\n   d /* missing */ . missing FROM (VALUES (1)) d(id)"
    with pytest.raises(EngineError) as caught:
        prepare_sql(postgres_source, sql)
    assert caught.value.sqlstate == '42703'
    assert caught.value.position == sql.rindex('missing') + 1
    assert 'missing' not in str(caught.value)
