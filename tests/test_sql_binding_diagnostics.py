"""Binding errors are attached to authored tokens, with or without a cached schema."""
import pytest

from datapug_dbt.dbt_analysis import analyze_native_sql
from datapug.sql import ColumnDef, FnDef, SchemaContext, TableDef


pytestmark = pytest.mark.intellisense
OFFLINE = SchemaContext()
CATALOG = SchemaContext(tables=(
    TableDef('items', columns=(ColumnDef('id', 'integer'), ColumnDef('label', 'text'))),
    TableDef('groups', columns=(ColumnDef('id', 'integer'),)),
))


def errors(sql, dialect='postgres', schema=OFFLINE):
    return [d for d in analyze_native_sql(sql, dialect, schema).diagnostics if d.severity == 'error']


@pytest.mark.parametrize('dialect', ['postgres', 'sqlite'])
def test_typo_without_a_connection_points_only_at_the_qualifier(dialect):
    sql = 'select * from table t where x.id = 5'
    problem, = errors(sql, dialect)
    assert (problem.start, problem.end, problem.source) == (sql.index('x.id'), sql.index('x.id') + 1, 'SQL')
    assert 'qualifier' in problem.message.lower() and 't' in problem.message.split('Visible inputs:')[1]


@pytest.mark.parametrize(('marked', 'kind'), [
    ('SELECT |items|.* FROM items i', 'qualifier'),
    ('SELECT i.* FROM items i WHERE EXISTS (\r\n SELECT |"Unknown Name"|.id)', 'qualifier'),
    ('SELECT * FROM a JOIN b ON EXISTS (SELECT |later|.id) JOIN c later ON true', 'qualifier'),
    ('SELECT * FROM items i JOIN (SELECT |i|.id) q ON true', 'qualifier'),
    ('SELECT * FROM items i JOIN LATERAL (SELECT |later|.id) q ON true JOIN groups later ON true', 'qualifier'),
    ('WITH q AS (SELECT |outside|.id) SELECT q.id FROM q, items outside', 'qualifier'),
    ('WITH q AS (SELECT id FROM items) SELECT q.|nope| FROM q', 'schema'),
    ('SELECT i.|wrong| FROM items i', 'schema'),
    ('SELECT |wrong| FROM items i', 'schema'),
    ('SELECT |id| FROM items i JOIN groups g ON i.id = g.id', 'ambiguous'),
    ('SELECT 1 FROM items i JOIN groups |i| ON true', 'duplicate'),
    ('WITH q AS (SELECT 1), |q| AS (SELECT 2) SELECT 1', 'duplicate'),
    ('SELECT id AS nick FROM items WHERE |nick| > 1', 'schema'),
    ('SELECT id AS nick FROM items GROUP BY id HAVING |nick| > 1', 'schema'),
    ('SELECT id AS nick FROM items ORDER BY |nick| + 1', 'schema'),
    ('SELECT * FROM items i JOIN groups g USING (|label|)', 'schema'),
    ('SELECT |x|.id FROM items AS "X"', 'qualifier'),
    ('SELECT good.id FROM items good;\r\nSELECT |good|.* FROM items other', 'qualifier'),
])
def test_postgres_reports_one_authored_token(marked, kind):
    before, token, after = marked.split('|')
    problem, = errors(before + token + after, schema=CATALOG)
    assert (problem.start, problem.end) == (len(before), len(before) + len(token))
    assert kind in problem.message.lower()


@pytest.mark.parametrize(('dialect', 'sql'), [
    ('postgres', 'SELECT i.id, i.ctid, i FROM items i WHERE EXISTS (SELECT i.id)'),
    ('postgres', 'SELECT (SELECT i.label UNION SELECT i.label) FROM items i'),
    ('postgres', 'SELECT (WITH q AS (SELECT i.label AS k) SELECT k FROM q) FROM items i'),
    ('postgres', 'SELECT q.id FROM items i JOIN LATERAL (SELECT i.id) q ON q.id = i.id'),
    ('postgres', 'SELECT g.* FROM items i, generate_series(1, i.id) AS g'),
    ('postgres', 'SELECT u.* FROM items i, unnest(ARRAY[i.id]) AS u'),
    ('postgres', 'SELECT id FROM items JOIN groups USING (id)'),
    ('postgres', 'SELECT id FROM items NATURAL JOIN groups'),
    ('postgres', 'SELECT id AS nick FROM items GROUP BY nick ORDER BY nick'),
    ('postgres', 'SELECT count(*) FROM items ORDER BY count'),
    ('postgres', 'SELECT user, current_role, system_user, current_timestamp FROM items'),
    ('postgres', 'SELECT label COLLATE pg_catalog."C" FROM items'),
    ('postgres', 'SELECT id, unknown_field FROM offline_table'),
    ('postgres', 'SELECT unknown_field FROM items, offline_table'),
    ('postgres', 'SELECT raw.a.id, other.a.id FROM raw.a JOIN other.a ON true'),
    ('postgres', 'UPDATE items i SET id = (SELECT i.id)'),
    ('duckdb', 'SELECT x.id FROM items "X"'),
    ('duckdb', "SELECT rec.n FROM (SELECT {'n': 1} AS rec) s"),
    ('duckdb', 'SELECT * FROM items i, (SELECT i.id) q'),
    ('sqlite', 'SELECT x.id, X.rowid, "not a column" FROM items "X"'),
    ('sqlite', 'SELECT id AS nick FROM items WHERE nick > 1 ORDER BY nick'),
    ('sqlite', 'SELECT x.label FROM items x, groups x'),
    ('duckdb', 'SELECT @parameter AS value'),
    ('duckdb', "SELECT q.rec.n FROM (SELECT {'n': 1} AS rec) q"),
])
def test_legal_and_unproven_bindings_are_quiet(dialect, sql):
    assert errors(sql, dialect, CATALOG) == []


def test_saved_relation_arguments_are_not_input_column_names():
    schema = SchemaContext(fns=(FnDef('project_from', ('rel', 'col'), 'SELECT @col FROM @rel',
                                     param_types=('relation', 'identifier')),))
    assert not errors('SELECT f.* FROM project_from(raw.source_table, field_name) f', schema=schema)


def test_current_schema_snapshot_controls_field_errors_but_not_alias_errors():
    sql = 'SELECT i.missing, x.missing FROM items i'
    assert [sql[d.start:d.end] for d in errors(sql)] == ['x']
    assert sorted(sql[d.start:d.end] for d in errors(sql, schema=CATALOG)) == ['missing', 'x']


def test_unterminated_and_broken_previous_statements_scope_diagnostics_and_hovers():
    # Two SELECTs without a semicolon: statement 2 cannot use statement 1's alias `i`.
    cross = 'SELECT i.id FROM items i\n\nSELECT i.id FROM groups g'
    analysis = analyze_native_sql(cross, 'postgres', CATALOG)
    errs = [d for d in analysis.diagnostics if d.severity == 'error']
    assert [(d.start, d.end) for d in errs] == [(cross.rindex('i.id'), cross.rindex('i.id') + 1)]
    assert 'g' in errs[0].message and 'i' not in errs[0].message.split('Visible inputs:')[1]
    assert not analysis.stars and not analysis.complete
    # Alias hovers stay isolated to their own statement.
    clean_pair = 'SELECT i.id FROM items i\n\nSELECT g.id FROM groups g'
    pair_analysis = analyze_native_sql(clean_pair, 'postgres', CATALOG)
    assert not [d for d in pair_analysis.diagnostics if d.severity == 'error']
    aliases = {(clean_pair[h.start:h.end], h.title) for h in pair_analysis.hovers if h.alias}
    assert aliases == {('i', 'i → Table items'), ('g', 'g → Table groups')}
    # Broken/typo statement 1 without semicolon still leaves statement 2 inspected in isolation.
    for broken in (
        'SELECT (i.id FROM items i\n\nSELECT i.id FROM groups g',
        'SELECT i.id FROM items i WHERE i.id =\n\nSELECT i.id FROM groups g',
        'SELEC i.id FROM items i\n\nSELECT i.id FROM groups g',
    ):
        found = errors(broken, schema=CATALOG)
        second_i = broken.rindex('i.id')
        assert any((d.start, d.end) == (second_i, second_i + 1) and 'qualifier' in d.message.lower()
                   for d in found), (broken, found)
