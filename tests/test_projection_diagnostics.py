"""Editor errors for a fixed select list versus the actual engine's bind decisions."""
import pytest

from datapug_dbt.dbt_analysis import analyze_native_sql
from datapug.engine import EngineError, execute_sql
from datapug.sql import SchemaContext
from datapug.tui.session import Session
from tests import test_native_engine

isolated_pg = test_native_engine.postgres_source


@pytest.fixture(params=['parquet_source', 'd1_source', pytest.param('isolated_pg', marks=pytest.mark.postgres)])
def catalog(request):
    source = request.getfixturevalue(request.param)
    session = Session({source.id: source})
    if source.dialect == 'postgres':
        assert session.run('CREATE TEMP TABLE binding_fixture (id integer, label text)', record=False).ok
        name = 'binding_fixture'
    else:
        name = 'data' if source.dialect == 'duckdb' else 'records'
    return source, session.schema, name


def test_offline_binding_and_projection_errors_agree_with_native_database(catalog):
    source, schema, table = catalog
    queries = (
        (f'SELECT * FROM {table} t WHERE x.id = 5', 'x', 't'),
        (f'SELECT t.id, t.label FROM {table} t ORDER BY 3 DESC', '3', '2'),
        (f'SELECT t.id FROM {table} AS t GROUP BY 2', '2', '1'),
        ('SELECT 1 UNION ALL SELECT 2, 300', '300', None),
    )
    for draft, token, correction in queries:
        problems = analyze_native_sql(draft, source.dialect, schema).diagnostics
        assert [(draft[p.start:p.end], p.severity) for p in problems] == [(token, 'error')], draft
        with pytest.raises(EngineError):
            execute_sql(source, draft, readonly=True)
        start, end = problems[0].start, problems[0].end
        fixed = draft[:start] + correction + draft[end:] if correction else draft.removesuffix(', 300')
        assert not analyze_native_sql(fixed, source.dialect, schema).diagnostics
        assert execute_sql(source, fixed, readonly=True)['columns']


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_fixed_arity_and_ordinal_checks_do_not_borrow_another_scope(dialect):
    draft = ('SELECT 1, 2 ORDER BY 2; SELECT 8 ORDER BY 2; '
             'SELECT (SELECT 9 ORDER BY 1) UNION ALL SELECT 1, 7;')
    errors = [d for d in analyze_native_sql(draft, dialect, SchemaContext()).diagnostics if d.severity == 'error']
    assert [(d.start, draft[d.start:d.end]) for d in errors] == [(draft.index('2; SELECT (', 24), '2'),
                                                                  (draft.rindex('7'), '7')]
    for sql in ('SELECT a.* FROM unknown_source a ORDER BY 9',
                'SELECT count(*) ORDER BY 1', 'SELECT 1 ORDER BY 4 + 3',
                'SELECT row_number() OVER (ORDER BY 19) FROM unknown_source'):
        assert not analyze_native_sql(sql, dialect, SchemaContext()).diagnostics


def test_duckdb_by_name_and_dynamic_star_are_not_positional_width_evidence():
    for sql in ('SELECT 1 AS a UNION ALL BY NAME SELECT 2 AS b, 3 AS c ORDER BY 3',
                "SELECT COLUMNS('^a') FROM data ORDER BY 10"):
        assert not analyze_native_sql(sql, 'duckdb', SchemaContext()).diagnostics


def test_ragged_values_row_marks_its_excess_value():
    sql = 'WITH incoming AS (VALUES (1, 2), (3, 4, 5)) SELECT * FROM incoming'
    problems = analyze_native_sql(sql, 'postgres', SchemaContext()).diagnostics
    assert [(sql[d.start:d.end], d.severity) for d in problems] == [('5', 'error')]
