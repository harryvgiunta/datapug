"""Original command boundaries and exact authored ranges for offline SQL errors."""
import pytest

from datapug_dbt.dbt_analysis import analyze_file, analyze_native_sql
from datapug.sql import SchemaContext


BAD = 'SELECT * FROM table t WHERE x.id = 5'


def errors(sql, dialect='postgres', *, dbt=False):
    analysis = (analyze_file(None, 'model.sql', sql, dialect, SchemaContext()) if dbt else
                analyze_native_sql(sql, dialect, SchemaContext()))
    return [(p.start, sql[p.start:p.end]) for p in analysis.diagnostics if p.severity == 'error']


@pytest.mark.parametrize(('dialect', 'opaque'), [
    ('postgres', 'BEGIN; CREATE TABLE plain (id integer); COMMIT;'),
    ('postgres', 'CREATE FUNCTION f() RETURNS int LANGUAGE SQL BEGIN ATOMIC '
                 'SELECT internal.id FROM secret; SELECT CASE WHEN true THEN 1 END; END;'),
    ('postgres', 'CREATE PROCEDURE p() LANGUAGE SQL AS $body$ SELECT internal.id; $body$;'),
    ('postgres', 'CREATE RULE r AS ON INSERT TO t DO ALSO '
                 '(INSERT INTO logs VALUES (1); SELECT internal.id FROM secret);'),
    ('duckdb', "BEGIN; CREATE MACRO f(s) AS concat(s, '; SELECT internal.id'); COMMIT;"),
    ('d1', 'CREATE TEMP TRIGGER fire AFTER UPDATE ON z BEGIN SELECT internal.id FROM secret; '
           'UPDATE z SET k = CASE WHEN k > 2 THEN 0 ELSE 1 END; END;'),
])
@pytest.mark.parametrize('before', [True, False])
def test_native_commands_are_opaque_without_hiding_neighbors(dialect, opaque, before, caplog):
    query = 'SELECT * FROM (SELECT 1 AS id) t WHERE x.id = 5'
    sql = (opaque + '\r\n/* ; */ ' + query if before else query + ';\r\n' + opaque)
    assert errors(sql, dialect) == [(sql.index('x.id'), 'x')]
    assert 'Falling back' not in caplog.text and 'internal.id' not in caplog.text


@pytest.mark.parametrize('dbt', [False, True])
def test_broken_query_preserves_neighbor_errors_without_edit_authority(dbt):
    sql = BAD + '; SELECT (1; ' + BAD
    assert errors(sql, dbt=dbt) == [(sql.index('x.id'), 'x'), (sql.index('('), '('), (sql.rindex('x.id'), 'x')]


def test_broken_table_definition_does_not_swallow_a_complete_query():
    sql = 'CREATE TABLE broken (id int; ' + BAD
    assert errors(sql) == [(sql.index('('), '('), (sql.index('x.id'), 'x')]


@pytest.mark.parametrize(('tail', 'token'), [("'unclosed; SELECT nope.id", "'"), ('/* unclosed', '/*'),
                                             ('$tag$unclosed', '$tag$'), ('"unclosed', '"')])
@pytest.mark.parametrize('dbt', [False, True])
def test_unterminated_lexical_region_marks_only_its_opening(tail, token, dbt):
    sql = BAD + "; SELECT ';not a boundary', " + tail
    assert errors(sql, dbt=dbt) == [(sql.index('x.id'), 'x'), (sql.index(tail), token)]


@pytest.mark.parametrize(('command', 'token'), [
    ('SELECT price + FROM records', '+'), ('SELECT 1 FROM records WHERE price =', '='),
    ('SELECT 1 FROM records WHERE price = ORDER BY price', '='), ('SELECT (1 + 2', '('),
    ('SELECT 1)', ')'), ('UPDATE records SET id =', '='), ('SELECT 1 FROM', 'FROM'),
    ('SELECT ,id FROM records', ','),
])
def test_structural_failures_point_at_authored_tokens(command, token):
    sql = 'BEGIN;\r\n/* unrelated + = () */ ' + command
    assert errors(sql) == [(sql.index(command) + command.index(token), token)]


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'd1'])
def test_empty_select_list_depends_on_dialect(dialect):
    sql = 'SELECT FROM records'
    assert errors(sql, dialect) == ([] if dialect == 'postgres' else [(0, 'SELECT')])


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_projection_commas_respect_duckdb_trailing_comma(dialect):
    sql = 'SELECT 1, FROM records'
    assert errors(sql, dialect) == ([] if dialect == 'duckdb' else [(sql.index(','), ',')])
    sql = 'SELECT 1,, 2'
    assert errors(sql, dialect) == [(sql.rindex(','), ',')]


def test_lexical_error_after_a_dynamic_command_is_still_authored():
    sql = "SELECT {{ pick() }}; SELECT 'unclosed"
    assert errors(sql, dbt=True) == [(sql.index("'"), "'")]


@pytest.mark.parametrize('head', ['CREATE VIEW v AS', 'CREATE OR REPLACE VIEW v AS', 'CREATE TEMP TABLE t2 AS',
                                  'CREATE MATERIALIZED VIEW v AS'])
def test_query_bearing_commands_do_not_derive_model_outputs(head):
    sql = head + ' ' + BAD
    result = analyze_native_sql(sql, 'postgres', SchemaContext())
    assert [(p.start, sql[p.start:p.end]) for p in result.diagnostics] == [(sql.index('x.id'), 'x')]
    assert not result.columns and not result.stars and not result.uses


def test_recovery_ast_never_publishes_its_binding_findings():
    sql = BAD + '; SELECT phantom.id FROM records t WHERE t.'
    assert errors(sql) == [(sql.index('x.id'), 'x'), (len(sql) - 1, '.')]


@pytest.mark.parametrize('opaque', ["SELECT {{ choose('a; b') }} FROM stuff",
                                    '{% if condition %} SELECT inside.id; SELECT other.id {% endif %}'])
def test_dynamic_template_command_does_not_authorize_edits_or_hide_neighbors(opaque):
    sql = BAD + ';\r\n' + opaque + ';\r\n' + BAD
    analysis = analyze_file(None, 'model.sql', sql, 'postgres', SchemaContext())
    assert [p.start for p in analysis.diagnostics] == [sql.index('x.id'), sql.rindex('x.id')]
    assert not analysis.stars and not analysis.columns and not analysis.uses


def test_literal_template_spans_map_back_after_crlf_and_comment():
    sql = "{{ config(materialized='view') }}\r\nSELECT t.id FROM {{ ref('records') }} t WHERE x.id = 5"
    assert errors(sql, dbt=True) == [(sql.index('x.id'), 'x')]


def test_command_fallback_never_logs_authored_text(caplog):
    sql = 'CREATE TABLE secret AS SELECT 1 VENDOR_PRIVATE_OP option; ' + BAD
    assert errors(sql) == [(sql.index('x.id'), 'x')]
    assert not any('secret' in message or 'VENDOR_PRIVATE' in message for message in caplog.messages)
