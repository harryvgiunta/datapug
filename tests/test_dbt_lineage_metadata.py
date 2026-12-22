"""Offline, owner-scoped test and resource metadata for lineage presentation."""
from collections import Counter
from dataclasses import FrozenInstanceError
import json

import pytest
import yaml

from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from tests.test_dbt_exchange import node, project, put


def _index(home, drafts=None, *, artifact=False):
    return DbtIndex(DbtFiles(home), drafts or {}, include_artifact=artifact)


def _manifest(home, nodes, **collections):
    put(home, 'target/manifest.json', json.dumps({
        'metadata': {'project_name': 'demo'}, 'nodes': nodes, **collections,
    }))


def test_many_column_tests_keep_structured_types_locations_and_owners(tmp_path):
    home = project(tmp_path)
    put(home, 'models/orders.sql', 'select 1 as id')
    put(home, 'models/customers.sql', 'select 1 as id')
    properties = {
        'models': [{
            'name': 'orders',
            'data_tests': [{'dbt_utils.unique_combination_of_columns': {
                'name': 'human readable check', 'arguments': {'combination_of_columns': ['c0', 'c1']},
            }}],
            'columns': [{'name': f'c{i}', 'data_tests': ['not_null', 'unique']} for i in range(8)] + [{
                'name': 'customer_id', 'tests': [{'dbt.relationships': {
                    'name': 'not a parsable generated label',
                    'arguments': {'to': "ref('customers')", 'field': 'id'},
                }}],
            }],
        }],
        'sources': [{'name': 'landing', 'tables': [{
            'name': 'customers', 'columns': [{'name': 'id', 'tests': ['not_null']}],
        }]}],
        'unit_tests': [{
            'name': 'orders_example', 'model': 'orders',
            'given': [{'input': "ref('customers')", 'rows': []}], 'expect': {'rows': []},
        }],
    }
    text = yaml.safe_dump(properties, sort_keys=False)
    put(home, 'models/schema.yml', text)
    put(home, 'tests/consistent.sql', "select * from {{ ref('orders') }} except select * from {{ ref('customers') }}")
    index = _index(home)
    orders = index.resolve('ref', ('orders',), {})
    customers = index.resolve('ref', ('customers',), {})
    source = index.resolve('source', ('landing', 'customers'), {})
    tests = index.tests[orders.key]
    assert Counter((test.type, test.column) for test in tests) == Counter([
        *((kind, f'c{i}') for i in range(8) for kind in ('not_null', 'unique')),
        ('dbt_utils.unique_combination_of_columns', ''), ('dbt.relationships', 'customer_id'),
        ('singular', ''), ('unit', ''),
    ])
    assert [(test.type, test.column) for test in index.tests[customers.key]] == [('singular', '')]
    assert [(test.type, test.column) for test in index.tests[source.key]] == [('not_null', 'id')]
    relationship = next(test for test in tests if test.type == 'dbt.relationships')
    assert set(index.upstream[relationship.key]) == {orders.key, customers.key}
    unit = next(test for test in tests if test.type == 'unit')
    assert set(index.upstream[unit.key]) == {orders.key, customers.key}
    assert index.resources[unit.key].kind == 'unit_test'
    assert index.resources[unit.key].layer == 'test'
    for test in tests:
        assert test.status == 'unknown'
        assert index.resources[test.key].path == test.path
        if test.type not in {'singular', 'unit'}:
            assert test.type in text.splitlines()[test.row]
    with pytest.raises(FrozenInstanceError):
        relationship.column = 'other'
    with pytest.raises(TypeError):
        index.tests[orders.key] = ()


def test_same_line_tests_with_different_arguments_are_distinct(tmp_path):
    home = project(tmp_path)
    put(home, 'models/orders.sql', 'select 1 as id')
    put(home, 'models/schema.yml', """models:
  - name: orders
    columns:
      - name: id
        tests: [{accepted_values: {values: [1]}}, {accepted_values: {values: [2]}}]
""")
    index = _index(home)
    owner = index.resolve('ref', ('orders',), {})
    first, second = index.tests[owner.key]
    assert first.type == second.type == 'accepted_values'
    assert first.column == second.column == 'id'
    assert first.key != second.key
    assert first.row == second.row


def test_versions_inherit_and_override_tests_without_duplicate_columns(tmp_path):
    home = project(tmp_path)
    for version in (1, 2, 3):
        put(home, f'models/orders_v{version}.sql', 'select 1 as id, 2 as obsolete')
    put(home, 'models/fixture.sql', 'select 1 as id')
    put(home, 'models/schema.yml', """models:
  - name: orders
    latest_version: 3
    tests: [dbt_utils.equal_rowcount]
    columns:
      - name: id
        tests: [not_null]
      - name: obsolete
        tests: [unique]
    versions:
      - v: 1
        columns:
          - include: '*'
            exclude: [obsolete]
      - v: 2
        tests: [unique]
        columns:
          - include: '*'
            exclude: [obsolete]
          - name: id
            tests: [accepted_values]
      - v: 3
unit_tests:
  - name: example
    model: orders
    versions: {include: [1, 3]}
    given:
      - input: ref('fixture')
        rows: []
    expect: {rows: []}
""")
    index = _index(home)
    expected = {
        1: {('dbt_utils.equal_rowcount', ''), ('not_null', 'id'), ('unit', '')},
        2: {('unique', ''), ('accepted_values', 'id')},
        3: {('dbt_utils.equal_rowcount', ''), ('not_null', 'id'), ('unique', 'obsolete'), ('unit', '')},
    }
    for version, values in expected.items():
        owner = index.resolve('ref', ('orders',), {'v': version})
        assert Counter((test.type, test.column) for test in index.tests[owner.key]) == Counter(values)
    fixture = index.resolve('ref', ('fixture',), {})
    assert fixture.key not in index.tests


def test_manifest_does_not_duplicate_local_tests_or_restore_stale_edges(tmp_path):
    home = project(tmp_path)
    put(home, 'models/orders.sql', 'select 1 as id')
    put(home, 'models/old.sql', 'select 1 as id')
    put(home, 'models/schema.yml', 'models: [{name: orders, columns: [{name: id, tests: [not_null]}]}]')
    _manifest(home, {
        'model.demo.orders': node('orders', schema='analytics', database='warehouse',
                                  config={'materialized': 'incremental'},
                                  meta={'layer': 'mart'}, depends_on={'nodes': ['model.demo.old']}),
        'model.demo.old': node('old'),
        'model.demo.deleted': node('deleted'),
        'test.demo.not_null_orders_id.hash': node('not_null_orders_id', resource_type='test',
            attached_node='model.demo.orders', column_name='id',
            test_metadata={'name': 'not_null', 'kwargs': {'model': "{{ ref('orders') }}"}},
            depends_on={'nodes': ['model.demo.orders']}),
    })
    index = _index(home, artifact=True)
    orders = index.resolve('ref', ('orders',), {})
    test, = index.tests[orders.key]
    assert (test.type, test.column, test.status) == ('not_null', 'id', 'unknown')
    assert len([resource for resource in index.resources.values() if resource.kind == 'test']) == 1
    assert not index.upstream[orders.key]
    assert index.resolve('ref', ('deleted',), {}) is None
    assert (orders.layer, orders.schema, orders.database) == ('mart', 'analytics', 'warehouse')
    assert orders.artifact_materialized == 'incremental'
    assert orders.relation == ''  # Advisory metadata must not alter execution relation binding.


def test_manifest_external_test_ownership_uses_metadata_not_names_or_all_edges(tmp_path):
    home = project(tmp_path)
    nodes = {
        'model.pkg.orders': node('orders', package_name='pkg', schema='analytics', database='warehouse'),
        'model.pkg.customers': node('customers', package_name='pkg'),
        'test.pkg.arbitrary.hash': node('arbitrary', resource_type='test', package_name='pkg',
            attached_node='model.pkg.orders', column_name='customer_id',
            test_metadata={'name': 'relationships', 'namespace': 'dbt', 'kwargs': {}},
            depends_on={'nodes': ['model.pkg.orders', 'model.pkg.customers']}),
        'test.pkg.without_attached.hash': node('without_attached', resource_type='test', package_name='pkg',
            test_metadata={'name': 'not_null', 'kwargs': {
                'model': "{{ get_where_subquery(ref('pkg', 'orders')) }}", 'column_name': 'id',
            }}, depends_on={'nodes': ['model.pkg.orders']}),
        'test.pkg.sql_check': node('sql_check', resource_type='test', package_name='pkg',
            depends_on={'nodes': ['model.pkg.orders', 'model.pkg.customers']}),
        'test.pkg.unowned.hash': node('unowned', resource_type='test', package_name='pkg',
            test_metadata={'name': 'relationships', 'kwargs': {'to': "{{ ref('pkg', 'customers') }}"}},
            depends_on={'nodes': ['model.pkg.orders', 'model.pkg.customers']}),
    }
    _manifest(home, nodes, unit_tests={
        'unit_test.pkg.orders.example': node('example', resource_type='unit_test', package_name='pkg', model='orders',
            depends_on={'nodes': ['model.pkg.orders', 'model.pkg.customers']}),
    })
    index = _index(home, artifact=True)
    orders = index.resolve('ref', ('pkg', 'orders'), {})
    customers = index.resolve('ref', ('pkg', 'customers'), {})
    assert {(test.type, test.column) for test in index.tests[orders.key]} == {
        ('dbt.relationships', 'customer_id'), ('not_null', 'id'), ('singular', ''), ('unit', ''),
    }
    assert [(test.type, test.column) for test in index.tests[customers.key]] == [('singular', '')]
    for tests in index.tests.values():
        assert all(test.path == '' and test.status == 'unknown' for test in tests)
    assert 'test.pkg.unowned.hash' in index.resources
    assert set(index.upstream['test.pkg.unowned.hash']) == {orders.key, customers.key}


@pytest.mark.parametrize(('path', 'layer'), [
    ('models/stg_orders.sql', 'staging'),
    ('models/int_orders.sql', 'intermediate'),
    ('models/fct_orders.sql', 'mart'),
    ('models/dim_orders.sql', 'mart'),
    ('models/staging/orders.sql', 'staging'),
    ('models/intermediate/orders.sql', 'intermediate'),
    ('models/marts/orders.sql', 'mart'),
    ('models/orders.sql', 'model'),
])
def test_model_layer_heuristics_leave_kind_and_display_name_intact(tmp_path, path, layer):
    home = project(tmp_path)
    put(home, path, 'select 1 as id')
    index = _index(home)
    resource, = index.for_path(path)
    assert resource.kind == 'model'
    assert resource.layer == layer
    assert resource.display_name == resource.name
    assert 'demo.' not in resource.display_name
    assert resource.schema == resource.database == ''


def test_literal_layer_precedence_and_source_physical_names(tmp_path):
    home = project(tmp_path, extra={'models': {'demo': {'+meta': {'layer': 'intermediate'}}}})
    put(home, 'models/stg_orders.sql', "{{ config(meta={'layer': 'mart'}) }} select 1 as id")
    put(home, 'models/stg_yaml.sql', 'select 1 as id')
    put(home, 'models/stg_project.sql', 'select 1 as id')
    put(home, 'models/schema.yml', """models:
  - name: stg_orders
    meta: {layer: staging}
  - name: stg_yaml
    config:
      meta: {layer: mart}
sources:
  - name: landing
    schema: Raw Data
    database: Warehouse
    tables:
      - name: orders
        identifier: Physical Orders
""")
    _manifest(home, {
        'model.demo.stg_orders': node('stg_orders', meta={'layer': 'source'}),
        'model.demo.stg_yaml': node('stg_yaml', meta={'layer': 'source'}),
    })
    index = _index(home, artifact=True)
    assert index.resolve('ref', ('stg_orders',), {}).layer == 'mart'
    assert index.resolve('ref', ('stg_yaml',), {}).layer == 'mart'
    assert index.resolve('ref', ('stg_project',), {}).layer == 'intermediate'
    resource = index.resolve('source', ('landing', 'orders'), {})
    assert (resource.display_name, resource.schema, resource.database, resource.layer) == (
        'orders', 'Raw Data', 'Warehouse', 'source',
    )
    assert resource.relation == '"Warehouse"."Raw Data"."Physical Orders"'


def test_external_layer_and_relation_metadata_remain_separate_from_labels(tmp_path):
    home = project(tmp_path)
    _manifest(home, {
        'model.pkg.orders': node('orders', '"warehouse"."reporting"."renamed_orders"', package_name='pkg',
                                  original_file_path='models/marts/orders.sql'),
        'model.pkg.stg_explicit': node('stg_explicit', package_name='pkg', config={'meta': {'layer': 'mart'}}),
        'model.pkg.dynamic': node('dynamic', relation="{{ generate_relation() }}", package_name='pkg',
                                   meta={'layer': "{{ var('layer') }}"}, schema="{{ target.schema }}"),
    }, semantic_models={
        'semantic_model.pkg.revenue': node('revenue', package_name='pkg', resource_type='semantic_model'),
    })
    index = _index(home, artifact=True)
    resource = index.resolve('ref', ('pkg', 'orders'), {})
    assert (resource.display_name, resource.layer, resource.schema, resource.database) == (
        'orders', 'mart', 'reporting', 'warehouse',
    )
    assert index.resolve('ref', ('pkg', 'stg_explicit'), {}).layer == 'mart'
    dynamic = index.resolve('ref', ('pkg', 'dynamic'), {})
    assert (dynamic.layer, dynamic.schema, dynamic.database) == ('model', '', '')
    semantic = index.resources['semantic_model.pkg.revenue']
    assert (semantic.kind, semantic.layer) == ('semantic_model', 'metric')


def test_non_model_resource_layers_do_not_change_resource_kinds(tmp_path):
    home = project(tmp_path)
    put(home, 'seeds/countries.csv', 'id,name\n1,one\n')
    put(home, 'models/orders.sql', 'select 1 as id')
    put(home, 'models/consumers.yml', """snapshots:
  - name: historical_orders
    relation: ref('orders')
exposures:
  - name: dashboard
    depends_on: [ref('orders')]
semantic_models:
  - name: semantic_orders
    model: ref('orders')
metrics:
  - name: revenue
    model: ref('orders')
""")
    index = _index(home)
    resources = {resource.name: resource for resource in index.resources.values()}
    assert {name: (resources[name].kind, resources[name].layer) for name in (
        'countries', 'historical_orders', 'dashboard', 'semantic_orders', 'revenue',
    )} == {
        'countries': ('seed', 'seed'), 'historical_orders': ('snapshot', 'snapshot'),
        'dashboard': ('exposure', 'exposure'), 'semantic_orders': ('semantic_model', 'metric'),
        'revenue': ('metric', 'metric'),
    }
