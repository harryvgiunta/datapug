"""Cached lineage selection and directional provenance over real offline projects."""
from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

from datapug.dbt_analysis import ColumnDefinition, ColumnLineage, ColumnOrigin, DbtAnalysis, analyze_file
from datapug.dbt_files import DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.dbt_lineage import LineageGraph, compact_type, layer_badge, parse_selector
from datapug.sql import ColumnDef, SchemaContext, TableDef
from tests.test_dbt_exchange import manifest, node, project, put


def indexed(tmp_path, models, *, properties='', files=None):
    root = project(tmp_path)
    for name, sql in models.items():
        put(root, f'models/{name}.sql', sql)
    if properties:
        put(root, 'models/schema.yml', properties)
    for path, text in (files or {}).items():
        put(root, path, text)
    return DbtIndex(DbtFiles(root), {})


def key(index, name):
    resource = index.resolve('ref', (name,), {})
    assert resource is not None
    return resource.key


def analyzed(index, schema=SchemaContext()):
    return {resource.key: analyze_file(index, resource.path, index.read(resource.path), 'postgres', schema)
            for resource in index.resources.values() if resource.kind == 'model' and resource.path}


def keys(index, *names):
    return frozenset(key(index, name) for name in names)


def diamond(tmp_path):
    return indexed(tmp_path, {
        'a': 'select 1 as value',
        'b': "select value from {{ ref('a') }}",
        'c': "select value from {{ ref('a') }}",
        'd': "select b.value + c.value as value from {{ ref('b') }} b cross join {{ ref('c') }} c",
        'e': "select value as result from {{ ref('d') }}",
        'sibling': "select value from {{ ref('a') }}",
        'other': 'select 2 as value',
        'joiner': "select d.value + o.value as total from {{ ref('d') }} d cross join {{ ref('other') }} o",
    })


@pytest.mark.parametrize(('text', 'name', 'up', 'down', 'all_nodes'), [
    ('orders', 'orders', 0, 0, False),
    ('+orders', 'orders', None, 0, False),
    ('orders+', 'orders', 0, None, False),
    ('+orders+', 'orders', None, None, False),
    ('2+orders+1', 'orders', 2, 1, False),
    ('0+demo.orders+0', 'demo.orders', 0, 0, False),
    ('model.demo.orders.v2', 'model.demo.orders.v2', 0, 0, False),
    (' All ', '', 0, 0, True),
])
def test_parse_selector(text, name, up, down, all_nodes):
    parsed = parse_selector(text)
    assert (parsed.name, parsed.upstream, parsed.downstream, parsed.all) == (name, up, down, all_nodes)


@pytest.mark.parametrize('selector', [
    '', '+', '++orders', 'orders++', 'orders+1+2', '-1+orders', 'orders+two',
    'a b', 'a,b', 'tag:daily', 'a.*', '.orders', 'a..b', 'All+', '+All', 'a' * 1025,
])
def test_invalid_selectors_are_bounded_errors(selector):
    with pytest.raises(ValueError) as error:
        parse_selector(selector)
    assert len(str(error.value)) < 200


def test_selector_depths_follow_both_diamond_paths_without_turning_around(tmp_path):
    index = diamond(tmp_path)
    graph = LineageGraph(index, {}, (key(index, 'd'),))
    assert graph.select('d') == keys(index, 'd')
    assert graph.select('1+d') == keys(index, 'b', 'c', 'd')
    assert graph.select('2+d+1') == keys(index, 'a', 'b', 'c', 'd', 'e', 'joiner')
    assert graph.select('+d') == keys(index, 'a', 'b', 'c', 'd')
    assert graph.select('d+') == keys(index, 'd', 'e', 'joiner')
    assert graph.select('+d+') == keys(index, 'a', 'b', 'c', 'd', 'e', 'joiner')
    assert graph.select('0+d+0') == keys(index, 'd')
    assert graph.select('demo.d') == graph.select(key(index, 'd')) == keys(index, 'd')
    assert graph.select('+' + key(index, 'd') + '+') == graph.select('+d+')
    assert graph.select('2+' + key(index, 'd') + '+1') == graph.select('2+d+1')
    assert graph.select('model.demo.d') == keys(index, 'd')
    with pytest.raises(ValueError):
        graph.select(key(index, 'd').replace('models/', 'missing/'))
    assert graph.select('All') == keys(index, 'a', 'b', 'c', 'd', 'e', 'sibling', 'other', 'joiner')
    assert frozenset(graph.neighbors(key(index, 'd'), 'upstream')) == keys(index, 'b', 'c')
    assert graph.roots == (key(index, 'd'),)
    with pytest.raises(ValueError, match='No resource matches'):
        graph.select('missing')


def test_trace_is_origins_union_blast_radius_not_weak_component(tmp_path):
    index = diamond(tmp_path)
    graph = LineageGraph(index, analyzed(index))
    trace = graph.trace('b', 'value')
    assert trace.columns == frozenset({
        (key(index, 'a'), 'value'), (key(index, 'b'), 'value'), (key(index, 'd'), 'value'),
        (key(index, 'e'), 'result'), (key(index, 'joiner'), 'total'),
    })
    assert {(edge.source_model, edge.target_model) for edge in trace.edges} == {
        (key(index, 'a'), key(index, 'b')), (key(index, 'b'), key(index, 'd')),
        (key(index, 'd'), key(index, 'e')), (key(index, 'd'), key(index, 'joiner')),
    }
    joined = graph.trace('d', 'value')
    assert joined.columns == trace.columns | {(key(index, 'c'), 'value')}
    assert {(edge.source_model, edge.target_model) for edge in joined.edges} == {
        (key(index, 'a'), key(index, 'b')), (key(index, 'a'), key(index, 'c')),
        (key(index, 'b'), key(index, 'd')), (key(index, 'c'), key(index, 'd')),
        (key(index, 'd'), key(index, 'e')), (key(index, 'd'), key(index, 'joiner')),
    }
    assert {edge.transformation for edge in graph.column_edges if edge.target_model == key(index, 'd')} == {
        'derived/expression'}
    assert {edge.transformation for edge in graph.column_edges if edge.target_model == key(index, 'e')} == {'renamed'}
    with pytest.raises(ValueError, match='Unknown lineage column'):
        graph.trace('d', 'absent')


def test_cycles_keep_all_edges_and_terminate_in_both_graphs(tmp_path):
    index = indexed(tmp_path, {
        'a': "select value from {{ ref('b') }}",
        'b': "select value from {{ ref('a') }}",
        'c': "select value from {{ ref('a') }}",
    })
    # Explicit cached evidence isolates graph traversal from recursive SQL limits.
    evidence = {}
    for target, source in [('a', 'b'), ('b', 'a'), ('c', 'a')]:
        evidence[key(index, target)] = DbtAnalysis(columns=(ColumnLineage(
            ColumnDef('value', ''), (ColumnOrigin(key(index, source), source, 'value'),)),), complete=True)
    graph = LineageGraph(index, evidence)
    assert graph.select('+a+') == keys(index, 'a', 'b', 'c')
    trace = graph.trace('a', 'value')
    assert trace.columns == frozenset((key(index, name), 'value') for name in ('a', 'b', 'c'))
    assert {(edge.source_model, edge.target_model) for edge in trace.edges} == {
        (key(index, 'b'), key(index, 'a')), (key(index, 'a'), key(index, 'b')),
        (key(index, 'a'), key(index, 'c')),
    }


def test_tests_are_metadata_not_structural_ancestry(tmp_path):
    index = indexed(tmp_path, {'orders': 'select 1 as id', 'customers': 'select 1 as id'}, properties='''
version: 2
models:
  - name: orders
    columns:
      - name: id
        data_tests:
          - not_null
          - relationships:
              arguments:
                to: ref('customers')
                field: id
  - name: customers
unit_tests:
  - name: order_shape
    model: orders
    given: []
    expect:
      rows: [{id: 1}]
''', files={'tests/order_check.sql': "select o.id from {{ ref('orders') }} o cross join {{ ref('customers') }} c"})
    graph = LineageGraph(index, analyzed(index))
    orders, customers = key(index, 'orders'), key(index, 'customers')
    order_tests = {test.key for test in index.tests[orders]}
    customer_tests = {test.key for test in index.tests.get(customers, ())}
    relation = next(test for test in index.tests[orders] if test.type == 'relationships')
    singular = next(resource.key for resource in index.resources.values() if resource.path == 'tests/order_check.sql')
    unit = next(resource.key for resource in index.resources.values() if resource.name == 'order_shape')
    assert relation.key in order_tests and relation.key not in customer_tests
    assert singular in order_tests & customer_tests
    assert unit in order_tests and unit not in customer_tests
    assert graph.select('All') == {orders, customers}
    assert graph.select('+orders+', tests=True) == {orders} | order_tests
    assert customers not in graph.select('+orders+', tests=True)
    assert graph.select('customers+', tests=True) == {customers} | customer_tests
    assert graph.select('All', tests=True) == {orders, customers} | set(graph.test_nodes)
    assert graph.select('+' + singular + '+', tests=True) == {singular}
    assert graph.upstream[orders] == graph.downstream[orders] == ()
    assert graph.neighbors(singular, 'upstream') == ()
    assert relation.key in index.resources and customers in index.upstream[relation.key]
    assert (orders, relation.key) in graph.test_edges and (customers, relation.key) not in graph.test_edges
    assert graph.nodes[orders].tests == index.tests[orders]
    column = next(column for column in graph.nodes[orders].columns if column.name == 'id')
    assert relation in column.tests
    with pytest.raises(ValueError):
        graph.select(singular)


def test_sources_and_exposures_filter_scope_without_rewriting_edges(tmp_path):
    index = indexed(tmp_path, {
        'orders': "select id from {{ source('landing', 'orders') }}",
    }, properties='''
version: 2
sources:
  - name: landing
    schema: raw
    tables:
      - name: orders
        columns: [{name: id, data_type: integer}]
exposures:
  - name: dashboard
    type: dashboard
    owner: {name: Analyst}
    depends_on: ["ref('orders')"]
''')
    graph = LineageGraph(index, analyzed(index))
    model = key(index, 'orders')
    source_key = index.resolve('source', ('landing', 'orders'), {}).key
    exposure = next(resource.key for resource in index.resources.values() if resource.kind == 'exposure')
    assert graph.select('landing.orders') == {source_key}
    assert graph.select('demo.landing.orders') == {source_key}
    assert graph.select('+model.demo.orders+') == {source_key, model, exposure}
    assert graph.select('+model.demo.orders+', sources=False, exposures=False) == {model}
    assert graph.select('All', sources=False) == {model, exposure}
    assert set(graph.model_edges) == {(source_key, model), (model, exposure)}
    assert graph.upstream[model] == (source_key,)


def test_duplicate_display_names_require_literal_qualified_identity(tmp_path):
    root = project(tmp_path)
    put(root, 'models/anchor.sql', 'select 1 as id')
    manifest(root, {
        'model.demo.anchor': node('anchor'),
        'model.one.orders': node('orders', package_name='one'),
        'model.two.orders': node('orders', package_name='two'),
    })
    index = DbtIndex(DbtFiles(root), {})
    graph = LineageGraph(index, {})
    with pytest.raises(ValueError, match='Ambiguous'):
        graph.select('orders')
    assert graph.select('one.orders') == {'model.one.orders'}
    assert graph.select('model.two.orders') == {'model.two.orders'}


def test_local_versioned_models_have_unambiguous_qualified_selectors(tmp_path):
    index = indexed(tmp_path, {'previous': 'select 1 as id', 'current': 'select 2 as id'}, properties='''
version: 2
models:
  - name: orders
    latest_version: 2
    versions:
      - {v: 1, defined_in: previous}
      - {v: 2, defined_in: current}
''')
    graph = LineageGraph(index, {})
    versions = {resource.version: resource.key for resource in index.resources.values() if resource.name == 'orders'}
    assert set(versions) == {'1', '2'}
    assert graph.select('model.demo.orders.v1') == graph.select('demo.orders.v1') == {versions['1']}
    assert graph.select('orders.v2') == {versions['2']}
    for version_key in versions.values():
        assert graph.select(version_key) == {version_key}
        assert graph.select('+' + version_key + '+') == {version_key}
    with pytest.raises(ValueError, match='Ambiguous'):
        graph.select('orders')


def test_tooltips_use_qualified_relations_not_opaque_index_keys(tmp_path):
    index = indexed(tmp_path, {'orders': 'select 1 as id'})
    item = LineageGraph(index, {}).node(key(index, 'orders'))
    assert item.full_name == 'demo.orders'
    qualified = replace(item, database='warehouse', schema='analytics')
    assert qualified.full_name == 'warehouse.analytics.orders'
    relation = '"warehouse"."analytics"."actual_alias"'
    assert replace(qualified, relation=relation).full_name == relation


def test_metadata_unknown_types_and_definition_positions_are_cached(tmp_path, monkeypatch):
    sql = '-- heading\r\nselect\r\n  missing as chosen\r\nfrom unknown_relation'
    index = indexed(tmp_path, {'custom': sql}, properties='''
version: 2
models:
  - name: custom
    config:
      meta: {layer: curated}
    columns:
      - {name: declared, data_type: text}
      - {name: chosen}
''')
    resource = index.resources[key(index, 'custom')]
    results = analyzed(index)
    definition = next(item.definition for item in results[resource.key].columns if item.column.name == 'chosen')
    assert definition is not None

    def no_project_read(*args, **kwargs):
        pytest.fail('LineageGraph must not read the project')

    monkeypatch.setattr(index.project, 'read', no_project_read)
    graph = LineageGraph(index, results, dirty_paths=frozenset({'models/custom.sql'}))
    item = graph.nodes[resource.key]
    assert (item.display_name, item.layer, item.schema, item.database) == (
        resource.display_name, resource.layer, resource.schema, resource.database)
    assert item.layer == 'curated' and item.kind == 'model'
    assert item.dirty and item.path == 'models/custom.sql' and item.row == resource.row
    assert item.full_name == 'demo.custom'
    columns = {column.name: column for column in item.columns}
    assert columns['declared'].type == 'text'
    assert columns['chosen'].type == ''
    assert columns['chosen'].offset == definition.start and columns['chosen'].line == 3
    assert not graph.column_edges
    with pytest.raises(FrozenInstanceError):
        columns['chosen'].type = 'integer'
    with pytest.raises(FrozenInstanceError):
        item.layer = 'staging'
    with pytest.raises(TypeError):
        graph.nodes[resource.key] = item


def test_physical_catalog_origins_have_distinct_source_nodes_without_authored_paths(tmp_path):
    index = indexed(tmp_path, {'native': 'select l.id + r.id as total from left_raw.items l cross join right_raw.items r'})
    schema = SchemaContext(tables=(
        TableDef('left_raw.items', columns=(ColumnDef('id', 'integer'),)),
        TableDef('right_raw.items', columns=(ColumnDef('id', 'integer'),)),
    ))
    graph = LineageGraph(index, analyzed(index, schema))
    target = key(index, 'native')
    physical = {key: node for key, node in graph.nodes.items() if key not in index.resources}
    assert {node.schema for node in physical.values()} == {'left_raw', 'right_raw'}
    assert all(node.kind == 'source' and not node.path for node in physical.values())
    assert all(node.columns[0].name == 'id' and node.columns[0].type == '' for node in physical.values())
    assert graph.trace('native', 'total').columns == {(target, 'total')} | {(key, 'id') for key in physical}
    assert set(graph.model_edges) == {(key, target) for key in physical}
    assert graph.select('+native', sources=False) == {target}
    for physical_key in physical:
        assert graph.select(physical_key) == {physical_key}
        assert physical_key not in index.resources


def test_ambiguous_outputs_and_unknown_origin_keys_never_fabricate_edges(tmp_path):
    index = indexed(tmp_path, {'a': 'select 1 as id, 2 as id', 'b': "select id from {{ ref('a') }}"})
    a, b = key(index, 'a'), key(index, 'b')
    results = {
        a: DbtAnalysis(columns=(ColumnLineage(ColumnDef('id', 'integer'), ()),
                                ColumnLineage(ColumnDef('id', 'text'), ())), complete=True),
        b: DbtAnalysis(columns=(ColumnLineage(ColumnDef('id', ''), (
            ColumnOrigin(a, 'a', 'id'), ColumnOrigin('model.absent.x', 'x', 'id'),
            ColumnOrigin('', 'not a relation', 'id'),
        )),), complete=False),
    }
    graph = LineageGraph(index, results)
    assert graph.limited
    assert graph.column_edges == () and set(graph.nodes) == {a, b}
    assert graph.nodes[a].columns[0].type == ''
    assert graph.trace('b', 'id').columns == {(b, 'id')}


def test_limits_preserve_known_metadata_and_report_partial_graph(tmp_path, monkeypatch):
    index = diamond(tmp_path)
    results = analyzed(index)
    monkeypatch.setattr('datapug.dbt_lineage._MAX_COLUMN_EDGES', 2)
    graph = LineageGraph(index, results)
    assert graph.limited and len(graph.column_edges) == 2
    assert {column.name for column in graph.nodes[key(index, 'joiner')].columns} == {'total'}
    assert LineageGraph(index, {}, limited=True).limited
    monkeypatch.setattr('datapug.dbt_lineage._MAX_COLUMNS', 1)
    result = DbtAnalysis(columns=(ColumnLineage(ColumnDef('first', ''), ()),
                                  ColumnLineage(ColumnDef('second', ''), ())), complete=True)
    bounded = LineageGraph(index, {key(index, 'a'): result})
    assert bounded.limited and [column.name for column in bounded.nodes[key(index, 'a')].columns] == ['first']


def test_definition_line_and_partial_flag_do_not_require_complete_projection(tmp_path):
    sql = 'select\n  unknown_value as result'
    index = indexed(tmp_path, {'partial': sql})
    target = key(index, 'partial')
    start = sql.index('unknown_value')
    field = ColumnLineage(ColumnDef('result', ''), (), definition=ColumnDefinition(start, len(sql)))
    complete = DbtAnalysis(columns=(field,), complete=True)
    graph = LineageGraph(index, {target: replace(complete, complete=False)})
    assert graph.limited
    column = graph.nodes[target].columns[0]
    assert (column.type, column.line, column.offset) == ('', 2, start)
    assert graph.trace('partial', 'result').columns == {(target, 'result')}


def test_column_limit_cannot_hide_duplicate_origin_names(tmp_path, monkeypatch):
    index = indexed(tmp_path, {'a': 'select 1 as id, 2 as id', 'b': "select id from {{ ref('a') }}"})
    a, b = key(index, 'a'), key(index, 'b')
    results = {
        a: DbtAnalysis(columns=(ColumnLineage(ColumnDef('id', 'integer'), ()),
                                ColumnLineage(ColumnDef('id', 'integer'), ())), complete=True),
        b: DbtAnalysis(columns=(ColumnLineage(ColumnDef('id', ''), (
            ColumnOrigin(a, 'a', 'id'),)),), complete=True),
    }
    monkeypatch.setattr('datapug.dbt_lineage._MAX_COLUMNS', 1)
    graph = LineageGraph(index, results)
    assert graph.limited and not graph.column_edges
    assert graph.trace('b', 'id').columns == {(b, 'id')}


@pytest.mark.parametrize(('layer', 'badge'), [
    ('staging', 'STG'), ('intermediate', 'INT'), ('mart', 'MART'), ('source', 'SRC'),
    ('seed', 'SEED'), ('snapshot', 'SNAP'), ('exposure', 'EXP'), ('metric', 'MET'),
    ('test', 'TEST'), ('model', 'SQL'), ('custom', 'SQL'),
])
def test_layer_badge(layer, badge):
    assert layer_badge(layer) == badge


@pytest.mark.parametrize(('type_name', 'badge'), [
    ('', '?'), ('custom_domain', '?'), ('integer[]', '?'), ('DATE', 'date'),
    ('timestamp with time zone', 'date'), ('bigint', 'int'), ('varchar(30)', 'str'),
    ('numeric(18, 2)', 'num'), ('double precision', 'num'), ('boolean', 'bool'),
])
def test_compact_type_keeps_unknowns_unknown(type_name, badge):
    assert compact_type(type_name) == badge
