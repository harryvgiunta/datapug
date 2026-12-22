"""Token-level field inspection is a display proof, not a navigation or rename binding."""
import pytest

from datapug_dbt.dbt_analysis import analyze_file, analyze_native_sql
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug.sql import ColumnDef, SchemaContext, TableDef
from tests.test_dbt_exchange import project, put


pytestmark = pytest.mark.intellisense

SCHEMA = SchemaContext(tables=(
    TableDef('raw.sales', columns=(ColumnDef('Key ID', 'integer'), ColumnDef('qty', 'integer'))),
    TableDef('raw.adjustments', columns=(ColumnDef('qty', 'integer'), ColumnDef('delta', 'integer'))),
))


def hints(sql, dialect='postgres', schema=SCHEMA, *, index=None):
    result = (analyze_native_sql(sql, dialect, schema) if index is None else
              analyze_file(index, 'models/report.sql', sql, dialect, schema))
    fields = {}
    for item in result.hovers:
        if item.column_reference_start is None:
            continue
        assert 0 <= item.column_reference_start <= item.start < item.end <= len(sql)
        assert item.definition is None and not (item.alias or item.resource_key or item.catalog_name)
        assert '__datapug_relation_' not in item.text and '__missing_field' not in item.text
        assert item.title and item.note and item.note in item.text
        assert item.start not in fields
        fields[item.start] = item
    return result, fields


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_direct_quoted_field_has_two_authored_ranges_and_separate_alias_hint(dialect):
    sql = 'SELECT\r\n  "S" . "Key ID" FROM raw.sales AS "S"'
    result, fields = hints(sql, dialect)
    h, = fields.values()
    assert sql[h.start:h.end] == '"Key ID"'
    assert sql[h.column_reference_start:h.end] == '"S" . "Key ID"'
    assert 'integer' in h.title and 'raw.sales.Key ID' in h.note and '"S"' in h.note
    qualifier, = [item for item in result.hovers if item.start == h.column_reference_start]
    assert qualifier.alias == '"S"' and qualifier.column_reference_start is None


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_computed_alias_known_inputs_literals_and_unverified_inputs(dialect):
    sql = ('SELECT a.qty + b.delta AS score, 17 AS fixed, a.qty + b.missing AS subtotal '
           'FROM raw.sales a JOIN raw.adjustments b ON true ORDER BY score')
    _, fields = hints(sql, dialect)
    score = fields[sql.index('score')]
    ordered = fields[sql.rindex('score')]
    for item in (score, ordered):
        assert item.start == item.column_reference_start
        assert all(s in item.note for s in ('Computed', 'raw.sales.qty', 'raw.adjustments.delta'))
    assert 'Constant' in fields[sql.index('fixed')].note
    assert 'integer' in fields[sql.index('fixed')].title
    partial = fields[sql.index('subtotal')].note
    assert 'raw.sales.qty' in partial and 'not all' in partial.lower() and 'adjustments.missing' not in partial
    assert 'unverified' in fields[sql.index('missing')].note.lower()


def test_cte_derived_renames_and_union_keep_both_terminal_inputs():
    sql = ('WITH u(renamed) AS (SELECT qty FROM raw.sales UNION ALL SELECT delta FROM raw.adjustments) '
           'SELECT d.final FROM (SELECT u.renamed AS final FROM u) AS d')
    _, fields = hints(sql)
    value = fields[sql.index('d.final') + 2]
    assert all(text in value.note for text in ('Derived query', 'd', 'UNION', 'raw.sales.qty', 'raw.adjustments.delta'))
    cte = fields[sql.index('u.renamed') + 2]
    assert 'CTE u' in cte.note and 'UNION' in cte.note


def test_alias_in_a_computation_names_its_immediate_cte_and_constant_expression():
    sql = 'WITH x AS (SELECT qty FROM raw.sales) SELECT x.qty + 1 AS next_qty, CAST(17 AS integer) AS fixed FROM x'
    _, fields = hints(sql)
    assert 'CTE x' in fields[sql.index('next_qty')].note
    assert 'raw.sales.qty' in fields[sql.index('next_qty')].note
    assert 'Constant expression' in fields[sql.index('fixed')].note


def test_duplicate_output_alias_never_chooses_either_input():
    sql = ('SELECT a.qty AS k, b.delta AS k FROM raw.sales a, raw.adjustments b ORDER BY k')
    _, fields = hints(sql)
    order = fields[sql.rindex('k')]
    assert 'unverified' in order.note and 'raw.' not in order.note


def test_unqualified_ambiguity_partial_metadata_and_inexact_table_never_claim_an_origin():
    for sql, status in (
        ('SELECT qty FROM raw.sales a JOIN raw.adjustments b ON true', 'ambiguous'),
        ('SELECT qty FROM raw.sales a JOIN missing b ON true', 'unverified'),
        ('SELECT a.qty FROM sales a', 'unverified'),
        ('WITH q AS (SELECT * FROM sales) SELECT qty FROM q', 'unverified'),
    ):
        _, fields = hints(sql)
        field = fields[sql.index('qty')]
        assert status in field.note.lower() and 'raw.sales' not in field.note
    schema = SchemaContext(tables=SCHEMA.tables, default_schema='raw')
    _, fields = hints('SELECT qty FROM sales', schema=schema)
    assert 'raw.sales.qty' in fields[7].note


def test_join_visibility_and_correlated_subquery_shadowing():
    sql = ('SELECT (SELECT a.qty), (SELECT a.qty FROM raw.adjustments a) FROM raw.sales a '
           'JOIN raw.adjustments b ON late.qty = a.qty AND EXISTS (SELECT late.delta) '
           'JOIN raw.adjustments late ON EXISTS (SELECT late.delta)')
    _, fields = hints(sql)
    assert 'raw.sales.qty' in fields[sql.index('a.qty') + 2].note
    assert 'raw.adjustments.qty' in fields[sql.index('a.qty FROM') + 2].note
    assert 'unverified' in fields[sql.index('late.qty') + 5].note.lower()
    assert 'unverified' in fields[sql.index('late.delta') + 5].note.lower()
    assert 'raw.adjustments.delta' in fields[sql.rindex('late.delta') + 5].note


def test_sqlite_forward_cte_never_masquerades_as_physical_relation():
    sql = 'WITH a AS (SELECT qty FROM sales), sales AS (SELECT 1 AS qty) SELECT qty FROM a'
    _, fields = hints(sql, 'sqlite', SchemaContext(tables=SCHEMA.tables, default_schema='raw'))
    assert all('raw.sales' not in hint.note for hint in fields.values())


def test_known_neighbours_survive_a_parse_error_without_publishing_edits():
    sql = 'SELECT qty FROM raw.sales; SELECT a. FROM raw.sales a; SELECT delta FROM raw.adjustments; SELECT * FROM'
    result, fields = hints(sql)
    assert 'raw.sales.qty' in fields[sql.index('qty')].note
    assert 'raw.adjustments.delta' in fields[sql.index('delta')].note
    assert not result.columns and not result.uses and not result.stars


@pytest.mark.parametrize('dbt', [False, True])
def test_unterminated_literal_preserves_finished_queries_not_literal_semicolons(dbt):
    sql = "SELECT qty FROM raw.sales; SELECT 'not; a; boundary', '; SELECT delta FROM raw.adjustments"
    result = (analyze_file(None, 'draft.sql', sql, 'postgres', SCHEMA) if dbt else
              analyze_native_sql(sql, 'postgres', SCHEMA))
    fields = [h for h in result.hovers if h.column_reference_start is not None]
    assert [(sql[h.start:h.end], 'raw.sales.qty' in h.note) for h in fields] == [('qty', True)]
    assert not result.stars and not result.columns and not result.uses


def test_unbalanced_parenthesis_cannot_swallow_the_next_statement():
    sql = 'SELECT (1; SELECT delta FROM raw.adjustments'
    result, fields = hints(sql)
    assert 'raw.adjustments.delta' in fields[sql.index('delta')].note
    assert result.diagnostics and not result.columns and not result.uses and not result.stars


def test_dbt_model_field_has_its_own_identity_and_authored_source_evidence(tmp_path):
    home = project(tmp_path)
    put(home, 'models/sources.yml', '''sources:
  - name: landing
    tables:
      - name: sales
        columns: [{name: units, data_type: integer}]
''')
    put(home, 'models/base.sql', "select s.units AS quantity from {{ source('landing', 'sales') }} s")
    index = DbtIndex(DbtFiles(home), {})
    sql = "{{ config(materialized='view') }}\r\nSELECT b.quantity FROM {{ ref('base') }} AS b"
    result, fields = hints(sql, index=index)
    field = fields[sql.index('quantity')]
    assert sql[field.column_reference_start:field.end] == 'b.quantity'
    assert all(text in field.note for text in ('demo.base [model].quantity', 'demo.landing.sales [source].units'))
    column, = result.columns
    base, = index.for_path('models/base.sql')
    assert column.name_from.key == base.key and column.name_from.column == 'quantity'
    assert [origin.key for origin in column.origins] == [base.key]


def test_unsupported_recursive_scope_does_not_publish_a_field_guess():
    sql = 'WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT x FROM c'
    assert not hints(sql)[1]


def test_exact_manifest_relation_is_not_a_leaf_name_guess(tmp_path):
    from tests.test_dbt_exchange import manifest, node

    home = project(tmp_path)
    put(home, 'models/base.sql', 'select qty as units from raw.sales')
    manifest(home, {'model.demo.base': node('base', relation='old_schema.base'),
                    'model.dependency.base': node('base', relation='analytics.base', package_name='dependency',
                                                  columns={'units': {'name': 'units', 'data_type': 'integer'}})})
    index = DbtIndex(DbtFiles(home), {})
    for name, proven in [('analytics.base', True), ('base', False), ('old_schema.base', False)]:
        sql = f'SELECT units FROM {name}'
        _, fields = hints(sql, index=index)
        assert ('dependency.base [model].units' in fields[7].note) == proven
        assert 'raw.sales.qty' not in fields[7].note  # The homonymous local model is not this physical relation.
        if not proven:
            assert 'unverified' in fields[7].note


def test_limit_cannot_bind_to_a_field_of_its_select():
    sql = 'SELECT a.qty FROM raw.sales a LIMIT a.qty'
    _, fields = hints(sql)
    assert 'raw.sales.qty' in fields[sql.index('qty')].note
    assert sql.rindex('qty') not in fields
