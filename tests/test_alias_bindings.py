"""Offline alias hints are scoped to authored SQL, and are not refactoring bindings."""
from __future__ import annotations

import pytest

from datapug_dbt.dbt_analysis import analyze_file, analyze_native_sql
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug.sql import ColumnDef, SchemaContext, TableDef
from tests.test_dbt_exchange import manifest, node, project, put

pytestmark = pytest.mark.intellisense


CATALOG = SchemaContext(tables=(
    TableDef('raw.records', columns=(ColumnDef('id', 'integer'),)),
    TableDef('summary', columns=(ColumnDef('total', 'bigint'),), kind='view'),
))


def aliases(result):
    return {hint.start: hint for hint in result.hovers if hint.alias}


def test_aliases_bind_to_exact_local_sql_and_renamed_fields():
    cte = '"sales order" AS (\r\n SELECT 1 AS id /* ) */\r\n)'
    body = '(\r\n SELECT "Order".id FROM "sales order" AS "Order"\r\n)'
    sql = f'WITH {cte}\r\nSELECT "Q".* FROM {body} /* ) */ AS "Q"("Key");'
    hints = aliases(analyze_native_sql(sql, 'postgres', CATALOG))
    assert len(hints) == 4
    for pos, hint in hints.items():
        assert sql[pos:hint.end] == hint.alias
        is_cte = hint.alias == '"Order"'
        assert hint.title == ('"Order" → CTE "sales order"' if is_cte else '"Q" → Derived query')
        assert sql[slice(*hint.definition)] == (cte if is_cte else body)
        assert hint.fields == (ColumnDef('id' if is_cte else 'Key', 'integer'),)
        assert not hint.resource_key and not hint.catalog_name


@pytest.mark.parametrize(('dialect', 'fold'), [('postgres', False), ('duckdb', True), ('sqlite', True)])
def test_identifier_case_is_dialect_specific(dialect, fold):
    sql = 'SELECT "X".id, x.id FROM raw.records AS "X"'
    hints = aliases(analyze_native_sql(sql, dialect, CATALOG))
    positions = {sql.index('"X"'), sql.rindex('"X"')}
    if fold:
        positions.add(sql.index('x.id'))
    assert hints.keys() == positions
    assert all(h.alias == '"X"' and h.catalog_name == 'raw.records' for h in hints.values())


def test_shadowing_scalar_correlation_and_statement_boundaries():
    sql = ('SELECT (SELECT a.id), (SELECT a.total FROM summary a), (SELECT a.id FROM other a), '
           '(SELECT a.id FROM a), a.* FROM raw.records a; SELECT a.total FROM summary a; SELECT a.id')
    hints = aliases(analyze_native_sql(sql, 'postgres', CATALOG))
    assert [(h.catalog_name, sql[h.start:h.end]) for h in hints.values()] == [
        ('raw.records', 'a'), ('summary', 'a'), ('summary', 'a'), ('', 'a'), ('', 'a'),
        ('raw.records', 'a'), ('raw.records', 'a'), ('summary', 'a'), ('summary', 'a'),
    ]
    assert hints[sql.index('a.id FROM other')].title == 'a → Unresolved relation other'
    assert hints[sql.index('a.total')].title == 'a → View summary'


def test_only_legal_join_inputs_are_visible_in_on_and_subqueries():
    sql = ('SELECT s.* FROM raw.records r JOIN summary s '
           'ON s.total = r.id AND EXISTS (SELECT late.id) '
           'JOIN raw.records late ON EXISTS (SELECT s.total) AND late.id = r.id')
    hints = aliases(analyze_native_sql(sql, 'postgres', CATALOG))
    assert sql.index('late.id') not in hints
    for phrase in ('s.*', 's.total', 'r.id', 's.total)', 'late.id =', 'r.id'):
        assert sql.index(phrase) in hints
    assert hints[sql.index('late.id =')].catalog_name == 'raw.records'


def test_explicit_lateral_sees_only_preceding_inputs():
    sql = ('SELECT d.k FROM raw.records r JOIN (SELECT r.id) blocked ON true '
           'JOIN LATERAL (SELECT r.id AS i, later.total AS t) d(k, t) ON true JOIN summary later ON true')
    hints = aliases(analyze_native_sql(sql, 'postgres', CATALOG))
    assert sql.index('r.id)') not in hints and sql.index('later.total') not in hints
    assert hints[sql.index('r.id AS')].catalog_name == 'raw.records'
    derived = hints[sql.index('d.k')]
    assert sql[slice(*derived.definition)] == '(SELECT r.id AS i, later.total AS t)'
    assert [c.name for c in derived.fields] == ['k', 't']


def test_ambiguous_names_never_choose_a_definition():
    sql = 'SELECT a.id FROM raw.records a JOIN summary a ON a.id = a.total'
    hints = aliases(analyze_native_sql(sql, 'postgres', CATALOG))
    assert [(sql[h.start:h.end], h.catalog_name) for h in hints.values()] == [('a', 'raw.records'), ('a', 'summary')]
    sql = 'SELECT r.* FROM records r'
    same_leaf = SchemaContext(tables=(TableDef('first.records'), TableDef('second.records')))
    hints = aliases(analyze_native_sql(sql, 'postgres', same_leaf))
    assert len(hints) == 2
    assert all(h.title == 'r → Unresolved relation records' and not h.definition and not h.resource_key
               and not h.catalog_name and not h.fields and h.note for h in hints.values())


def test_literal_dbt_bindings_keep_identity_and_partial_or_external_metadata(tmp_path):
    home = project(tmp_path)
    put(home, 'models/base.sql', 'SELECT 42 AS key')
    put(home, 'models/sources.yml', '''sources:
  - name: landing
    tables:
      - name: records
        columns: [{name: documented, data_type: TEXT}]
''')
    manifest(home, {'model.demo.base': node('base'),
                    'model.remote.external_model': node('external_model', package_name='remote')})
    index = DbtIndex(DbtFiles(home), {})
    sql = ("SELECT m.key, s.documented, ext.*, missing.* FROM {{ ref('base') }} m "
           "JOIN {{ source('landing', 'records') }} s ON true "
           "JOIN {{ ref('remote', 'external_model') }} ext ON true JOIN {{ ref('unavailable') }} missing ON true")
    hints = aliases(analyze_file(index, 'models/draft.sql', sql, 'postgres', SchemaContext()))
    assert len(hints) == 8
    for alias, resource_name, path, fields in (
        ('m', 'base', 'models/base.sql', [('key', 'integer')]),
        ('s', 'records', 'models/sources.yml', [('documented', 'TEXT')]),
        ('ext', 'external_model', '', []),
    ):
        pair = [hint for hint in hints.values() if hint.alias == alias]
        assert len(pair) == 2
        for hint in pair:
            resource = index.resources[hint.resource_key]
            assert (resource.name, resource.path) == (resource_name, path)
            assert hint.title == f'{alias} → dbt {resource.label}'
            assert [(col.name, col.type) for col in hint.fields] == fields
            assert not hint.catalog_name and hint.definition is None
            if alias == 's':
                assert 'known output columns' in hint.note
            if alias == 'ext':
                assert 'No local project definition' in hint.note
    absent = [hint for hint in hints.values() if hint.alias == 'missing']
    assert len(absent) == 2
    assert all("Unresolved dbt ref('unavailable')" in h.title and not h.resource_key and not h.catalog_name for h in absent)

    # Physical names stay catalog-only even in a project with an identically named model.
    physical = 'SELECT b.* FROM base b'
    for schema, known in ((SchemaContext(), False), (SchemaContext(tables=(TableDef('base'),)), True)):
        pair = aliases(analyze_file(index, 'models/draft.sql', physical, 'postgres', schema))
        assert len(pair) == 2
        assert all(not h.resource_key and h.catalog_name == ('base' if known else '') for h in pair.values())


@pytest.mark.parametrize('native', [True, False])
def test_incomplete_statements_offer_only_inspection(native):
    cte = 'kept AS (SELECT 7 AS id)'
    sql = (f'WITH {cte} SELECT k.* FROM kept k; SELECT r.* FROM raw.records r JOIN summary v ON v.; '
           'SELECT s.total FROM summary s; SELECT * FROM')
    result = (analyze_native_sql(sql, 'postgres', CATALOG) if native else
              analyze_file(None, 'models/in_progress.sql', sql, 'postgres', CATALOG))
    hints = aliases(result)
    assert sql[slice(*hints[sql.index('k.*')].definition)] == cte
    assert hints[sql.index('k.*')].fields == (ColumnDef('id', 'integer'),)
    assert hints[sql.index('v.;')].catalog_name == 'summary'
    assert hints[sql.index('s.total')].catalog_name == 'summary'
    assert any(sql[p.start:p.end] == '.' for p in result.diagnostics)
    assert all(p.source == 'SQL' for p in result.diagnostics)
    assert not result.stars and not result.columns and not result.uses and not result.complete


def test_incomplete_qualifier_does_not_invent_a_visible_join_or_output():
    sql = 'SELECT a.* FROM raw.records a JOIN summary s ON future. JOIN summary future ON true'
    result = analyze_native_sql(sql, 'postgres', CATALOG)
    assert sql.index('future.') not in aliases(result)
    assert not result.columns and not result.stars
    assert all('__missing_field' not in h.text for h in result.hovers)


def test_duplicate_ctes_do_not_offer_a_reference_jump():
    sql = 'WITH c AS (SELECT 1 AS n), c AS (SELECT 2 AS v) SELECT q.n FROM c q'
    hints = aliases(analyze_native_sql(sql, 'postgres', CATALOG))
    assert len(hints) == 2
    assert all(h.title == 'q → Unresolved CTE c' and not h.definition and not h.fields for h in hints.values())


@pytest.mark.parametrize('dialect', ['duckdb', 'sqlite'])
def test_catalog_link_preserves_cached_case_in_insensitive_dialects(dialect):
    schema = SchemaContext(tables=(TableDef('"Raw"."My Data"'),))
    sql = 'SELECT q.* FROM raw."MY DATA" Q'
    hints = aliases(analyze_native_sql(sql, dialect, schema))
    assert len(hints) == 2
    assert all(h.alias == 'Q' and h.catalog_name == '"Raw"."My Data"' for h in hints.values())


def test_postgres_bare_catalog_links_require_proven_visibility():
    sql = 'SELECT q.* FROM orders q'
    remote = TableDef('reporting.orders', columns=(ColumnDef('remote', 'integer'),))
    default = TableDef('public.orders', columns=(ColumnDef('local', 'text'),))
    temp = TableDef('"pg_temp_23"."orders"')
    for tables, expected in (((remote,), ''), ((remote, default), default.name), ((remote, temp), temp.name),
                             ((remote, default, temp), '')):
        schema = SchemaContext(tables=tables, default_schema='public')
        hints = aliases(analyze_native_sql(sql, 'postgres', schema))
        assert len(hints) == 2
        assert all(h.catalog_name == expected and not h.resource_key for h in hints.values())
        if not expected:
            assert all(not h.fields for h in hints.values())
    schema = SchemaContext(tables=(remote, default, temp), default_schema='public')
    for relation, expected in (('reporting.orders', remote.name), ('pg_temp.orders', temp.name)):
        qualified = sql.replace('FROM orders', f'FROM {relation}')
        hints = aliases(analyze_native_sql(qualified, 'postgres', schema))
        assert len(hints) == 2 and all(h.catalog_name == expected for h in hints.values())


def test_recursive_forward_cte_never_links_to_homonymous_table():
    sql = ('WITH RECURSIVE first AS (SELECT q.n FROM later q), later(n) AS (SELECT 1) '
           'SELECT * FROM first')
    hints = aliases(analyze_native_sql(sql, 'postgres', SchemaContext(tables=(TableDef('later'),))))
    assert len(hints) == 2
    assert all(sql[slice(*h.definition)] == 'later(n) AS (SELECT 1)' and not h.catalog_name for h in hints.values())
