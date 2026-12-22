"""Live source discovery must never turn physical model outputs into new source declarations."""
import json

import pytest

from datapug_dbt._dbt_doc_discovery import discover_sources
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_profiles import DbtTarget
from datapug.sql import PgVisibility, SchemaContext, TableDef
from tests.test_dbt_exchange import project, put


def discover(root, names, *, ns='build', target=None, dialect='postgres'):
    files = DbtFiles(root)
    index = DbtIndex(files, {}, dialect=dialect, include_artifact=False)
    catalog = SchemaContext(tuple(TableDef(n) for n in names), default_schema=ns,
                            pg_visibility=PgVisibility(database='warehouse') if dialect == 'postgres' else None)
    return discover_sources(index, catalog, lambda p: files.read(p, missing=True), target_schema=ns, target=target)


def test_project_inline_and_yaml_aliases_exclude_only_their_physical_schema(tmp_path):
    root = project(tmp_path, model_path='transform', extra={'models': {'demo': {'mart': {'+schema': 'mart'}}}})
    put(root, 'transform/mart/orders.sql', "{{ config(alias='Order.Fact') }}\nselect 1 as id")
    put(root, 'transform/mart/totals.sql', 'select 1 as total')
    put(root, 'transform/properties.yml', '''models:
  - name: totals
    config: {alias: daily_totals}
sources:
  - name: inputs
    database: warehouse
    schema: raw
    tables: [{name: logical, identifier: existing}]
  - name: shared
    schema: build_mart
    tables: []
''')
    found, notes = discover(root, ['build_mart."Order.Fact"', 'build_mart.daily_totals', 'build_mart.inbound',
                                   'raw."Order.Fact"', 'raw.daily_totals', 'raw.existing', 'raw.logical', 'other.inbound'])
    assert {(r.source, r.name, r.path) for r in found} == {
        ('inputs', 'Order.Fact', 'transform/properties.yml'), ('inputs', 'daily_totals', 'transform/properties.yml'),
        ('shared', 'inbound', 'transform/properties.yml'),
    }
    assert all(not r.new_group for r in found)


def test_first_source_group_only_draws_from_target_and_ignores_seeds_and_models(tmp_path):
    root = project(tmp_path, model_path='transform')
    put(root, 'transform/calc.sql', 'select 1 as id')
    put(root, 'seeds/rates.csv', 'rate\n1\n')
    put(root, 'transform/temp_calc.sql', "{{ config(materialized='ephemeral') }}select 2 as id")
    found, notes = discover(root, ['build.calc', 'build.rates', 'build.temp_calc', 'build.orders', 'private.payroll'])
    assert {(r.source, r.name, r.new_group, r.path) for r in found} == {
        ('build', 'orders', True, 'transform/sources.yml'), ('build', 'temp_calc', True, 'transform/sources.yml'),
    }
    assert not notes


def test_dynamic_alias_only_blocks_possible_outputs_in_its_own_schema(tmp_path):
    root = project(tmp_path)
    put(root, 'models/derived.sql', "{{ config(alias=var('published_as')) }}select 1 as id")
    put(root, 'models/inputs.yml', 'sources: [{name: build, tables: []}, {name: raw, tables: []}]')
    found, notes = discover(root, ['build.orders', 'raw.orders'])
    assert [(r.schema, r.name) for r in found] == [('raw', 'orders')]
    assert notes


def test_duplicate_destinations_or_catalog_bindings_do_not_create_a_source(tmp_path):
    root = project(tmp_path)
    put(root, 'models/one.yml', '''sources:
  - {name: landing, schema: raw, tables: []}
  - {name: imported, schema: raw, tables: []}
  - {name: staging, tables: []}
  - {name: remote, schema: remote_only, database: elsewhere, tables: []}
''')
    found, notes = discover(root, ['raw.orders', 'staging.orders', 'staging."orders"', 'remote_only.orders'])
    assert not found
    assert notes


def test_versioned_model_outputs_use_version_alias_not_filename(tmp_path):
    root = project(tmp_path)
    put(root, 'models/old.sql', 'select 1 as id')
    put(root, 'models/current.sql', 'select 2 as id')
    put(root, 'models/models.yml', '''models:
  - name: ledger
    versions:
      - {v: 1, defined_in: old, config: {alias: legacy}}
      - {v: 2, defined_in: current}
''')
    found, notes = discover(root, ['build.ledger_v2', 'build.legacy', 'build.old', 'build.current'])
    assert [r.name for r in found] == ['current', 'old']
    assert not notes


def test_disabled_unindexed_model_may_still_own_a_live_table(tmp_path):
    root = project(tmp_path)
    put(root, 'models/retired.sql', "{{ config(alias='old_output') }}select 1")
    put(root, 'models/props.yml', 'models: [{name: retired, config: {enabled: false}}]')
    found, notes = discover(root, ['build.old_output'])
    assert not found
    assert any('disabled' in note for note in notes)


def test_custom_schema_macro_does_not_turn_model_into_source(tmp_path):
    root = project(tmp_path)
    put(root, 'macros/naming.sql', "{% macro generate_schema_name(custom_schema_name, node) %}raw{% endmacro %}")
    put(root, 'models/report.sql', 'select 1 as id')
    put(root, 'models/inputs.yml', 'sources: [{name: raw, tables: []}]')
    found, notes = discover(root, ['raw.report', 'raw.input'])
    assert [r.name for r in found] == ['input']
    assert notes


def test_verified_artifact_only_vetoes_outputs_it_does_not_invent_sources(tmp_path):
    root = project(tmp_path)
    target = DbtTarget('demo', tmp_path, 'dev', 'postgres', 'warehouse', b'', 'build')
    meta = {'project_name': 'demo', 'adapter_type': 'postgres', 'invocation_id': 'invocation'}
    put(root, 'target/dev/manifest.json', json.dumps({'metadata': meta, 'nodes': {
        'model.demo.old_name': {'resource_type': 'model', 'database': 'warehouse', 'relation_name': 'build.archived_alias'},
        'model.vendor.orders': {'resource_type': 'model', 'database': 'remote', 'relation_name': 'remote.build.orders'},
    }, 'sources': {'source.demo.guess': {'relation_name': 'build.no_longer_in_database'}}}))
    put(root, 'target/dev/run_results.json', json.dumps({'metadata': meta, 'args': {
        'profile': 'demo', 'target': 'dev', 'profiles_dir': str(tmp_path),
    }}))
    found, notes = discover(root, ['build.archived_alias', 'build.orders'], target=target)
    assert [r.name for r in found] == ['orders']
    assert not notes


@pytest.mark.parametrize('name', ['"main"."Published"', 'published'])
def test_sqlite_ascii_case_alias_binding_includes_bare_main_tables(tmp_path, name):
    root = project(tmp_path)
    put(root, 'models/calculation.sql', "{{ config(alias='pUbLiShEd') }} select 1")
    found, notes = discover(root, [name, '"main"."Raw.Input"'], dialect='sqlite', ns='main')
    assert [r.name for r in found] == ['Raw.Input']
    assert not notes
