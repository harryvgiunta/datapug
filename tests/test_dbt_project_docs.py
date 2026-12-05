"""Project documentation derives facts offline and edits effective authored YAML only."""
import pytest
import yaml

from datapug.dbt_files import DbtFile, DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.dbt_project_docs import plan_project_docs
from datapug.sql import ColumnDef, SchemaContext, TableDef
from tests.test_dbt_exchange import project, put


def plan(root, schema=SchemaContext(), overlays=None, dialect='postgres'):
    files = DbtFiles(root)
    overlays = overlays or {}
    index = DbtIndex(files, overlays, dialect=dialect, include_artifact=False)

    def read(path):
        before = files.read(path, missing=True)
        return DbtFile(overlays.get(path, before.text), before.revision, before.bom)

    drafts, warnings = plan_project_docs(files, index, schema, dialect, read)
    return {d.path: d for d in drafts}, warnings


def test_catalog_comments_project_lineage_and_lossless_review(tmp_path):
    home = project(tmp_path, model_path='transform/core')
    props = 'transform/core/properties.yml'
    original = '''# ownership stays exactly here
version: 2
sources:
  - name: landing
    schema: Sales
    tables:
      - name: orders
        identifier: Order.Inventory
        columns:
          - name: id   # surrogate key
            description: 'Authored description'
            data_tests: [unique]
          - name: obsolete
      - name: items
        columns: [{name: amount, description: ''}]
models:
  - name: report   # dbt config stays
    config: {materialized: view}
    columns:
      - name: retired
'''.replace('\n', '\r\n')
    put(home, props, original)
    put(home, 'transform/core/report.sql', 'select 0 as wrong_disk_column')
    sql = '''with orders as (select * from {{ source('landing', 'orders') }})
select id as order_id, "OrderID", id + 1 as incremented from orders'''
    overlays = {'transform/core/report.sql': sql}
    schema = SchemaContext((TableDef('"Sales"."Order.Inventory"', columns=(
        ColumnDef('id', 'bigint', 'Catalog key'), ColumnDef('OrderID', 'text', 'Imported order reference', ('private',)))),
        TableDef('"Sales".items', columns=(ColumnDef('amount', 'numeric', 'Order amount'),))))
    put(home, 'transform/core/new.sql', "select order_id from {{ ref('report') }}")
    put(home, 'dbt_packages/vendor/models/hidden.sql', 'select 1 as secret')
    drafts, warnings = plan(home, schema, overlays)
    assert not warnings, warnings
    assert set(drafts) == {props, 'transform/core/new.yml'}
    assert drafts[props].before.text == original and not (home / 'transform/core/new.yml').exists()
    text = drafts[props].text
    assert "name: id   # surrogate key\r\n            description: 'Authored description'" in text
    assert 'name: report   # dbt config stays\r\n    config: {materialized: view}' in text
    assert '\n' not in text.replace('\r\n', '') and 'private' not in text
    data = yaml.safe_load(text)
    orders, items = data['sources'][0]['tables']
    key, quoted = orders['columns']
    assert key == {'name': 'id', 'description': 'Authored description', 'data_tests': ['unique'], 'data_type': 'bigint'}
    assert quoted == {'name': 'OrderID', 'description': 'Imported order reference', 'data_type': 'text', 'quote': True}
    assert items['columns'][0]['description'] == 'Order amount'
    output = data['models'][0]['columns']
    assert [c['name'] for c in output] == ['order_id', 'OrderID', 'incremented']
    assert output[0]['description'] == 'Authored description'
    assert output[1]['description'] == 'Imported order reference'
    assert 'Order.Inventory' in output[2]['description'] and 'id' in output[2]['description']
    assert yaml.safe_load(drafts['transform/core/new.yml'].text)['models'][0]['columns'][0]['name'] == 'order_id'
    again, warnings = plan(home, schema, overlays | {p: d.text for p, d in drafts.items()})
    assert not again and not warnings


@pytest.mark.parametrize('sql, expected_new', [
    ("select *, 1 as visible from {{ source('raw', 'input') }}", ['visible']),
    ("select * from {{ source('raw', 'input') }}", []),
    ("select {{ make_columns() }} from {{ source('raw', 'input') }}", []),
    ('select 1 as a; drop table somewhere', []),
    ('select 1 as a, 2 as a', []),
])
def test_partial_shapes_do_not_authorize_removal(tmp_path, sql, expected_new):
    root = project(tmp_path)
    props = 'models/shared.yml'
    put(root, 'models/result.sql', sql)
    put(root, props, '''sources:
  - name: raw
    tables: [{name: input, columns: [{name: suggested}]}]
models:
  - name: result
    columns: [{name: keep_me, description: Authored, meta: {x: 1}}]
''')
    # Same leaf, different schema is not authority, even if it is the only catalog table.
    schema = SchemaContext((TableDef('other.input', columns=(ColumnDef('wrong', 'int'),)),))
    drafts, warnings = plan(root, schema)
    assert warnings
    text = drafts[props].text
    doc = yaml.safe_load(text)
    assert [c['name'] for c in doc['sources'][0]['tables'][0]['columns']] == ['suggested']
    columns = doc['models'][0]['columns']
    assert columns[0] == {'name': 'keep_me', 'description': 'Authored', 'meta': {'x': 1}}
    assert [c['name'] for c in columns[1:]] == expected_new


def test_version_metadata_and_selectors_stay_in_their_own_version(tmp_path):
    root = project(tmp_path)
    props = 'models/versioned.yaml'
    put(root, 'models/old.sql', 'select 1 as id, 2 as first_only')
    put(root, 'models/current.sql', 'select 1 as id, 2 as second_only')
    put(root, props, '''models:
  - name: records
    latest_version: 2
    columns: [{name: id, description: Shared}, {name: gone}]
    versions:
      - v: 1
        defined_in: old
        columns: [{include: '*'}, {name: old_typo}]
      - v: 2
        defined_in: current
''')
    drafts, warnings = plan(root)
    assert not warnings
    draft = drafts[props]
    model = yaml.safe_load(draft.text)['models'][0]
    assert model['columns'] == [{'name': 'id', 'description': 'Shared', 'data_type': 'integer'}]
    first, second = model['versions']
    assert first['columns'][0] == {'include': '*'}
    assert [c['name'] for c in first['columns'][1:]] == ['first_only']
    assert [c['name'] for c in second['columns']] == ['second_only']
    assert not plan(root, overlays={props: draft.text})[0]


def test_duplicate_catalog_identity_and_package_paths_never_authorize_review(tmp_path):
    root = project(tmp_path, extra={'packages-install-path': 'models/vendor'})
    props = 'models/sources.yml'
    original = '''sources: [{name: raw, tables: [{name: t, columns: [{name: keep, description: Authored}]}]}]\n'''
    put(root, props, original)
    put(root, 'models/vendor/p/models/foreign.sql', 'select 1 as must_not_edit')
    table = TableDef('raw.t', columns=(ColumnDef('other', 'text'),))
    drafts, warnings = plan(root, SchemaContext((table, TableDef('"raw"."t"', columns=table.columns))))
    assert not drafts and warnings


def test_unknown_unqualified_physical_star_cannot_match_unique_leaf(tmp_path):
    root = project(tmp_path)
    props = 'models/report.yml'
    put(root, 'models/report.sql', 'select * from accounts')
    put(root, props, 'models: [{name: report, columns: [{name: keep, description: Original}]}]')
    schema = SchemaContext((TableDef('other.accounts', columns=(ColumnDef('no_match', 'text'),)),), default_schema='public')
    drafts, warnings = plan(root, schema)
    assert warnings and not drafts


@pytest.mark.parametrize(('dialect', 'namespace'), [('sqlite', 'main'), ('duckdb', 'analytics')])
def test_default_qualified_source_uses_local_catalog_and_case_insensitive_columns(tmp_path, dialect, namespace):
    root = project(tmp_path)
    props = 'models/objects.yml'
    put(root, props, f'sources: [{{name: imported, schema: {namespace}, tables: [{{name: DATA, columns: [{{name: ID}}]}}]}}]')
    put(root, 'models/result.sql', "select * from {{ source('imported', 'DATA') }}")
    schema = SchemaContext((TableDef('data', columns=(ColumnDef('id', 'INTEGER', 'Key'),)),), default_schema=namespace)
    drafts, warnings = plan(root, schema, dialect=dialect)
    assert not warnings
    assert yaml.safe_load(drafts[props].text)['sources'][0]['tables'][0]['columns'] == [
        {'name': 'ID', 'data_type': 'INTEGER', 'description': 'Key'}]
    assert yaml.safe_load(drafts['models/result.yml'].text)['models'][0]['columns'][0]['description'] == 'Key'


def test_malformed_properties_block_new_declaration_not_bound_work(tmp_path):
    root = project(tmp_path)
    put(root, 'models/broken.yml', 'models: [{name: fresh\n')
    put(root, 'models/fresh.sql', 'select 1 as id')
    put(root, 'models/other.sql', 'select 1 as id')
    put(root, 'models/known.yml', 'models: [{name: other}]')
    drafts, warnings = plan(root)
    assert set(drafts) == {'models/known.yml'}
    assert warnings and not (root / 'models/fresh.yml').exists()


def test_unresolvable_shared_yaml_alias_is_never_modified(tmp_path):
    root = project(tmp_path)
    put(root, 'models/orders.sql', 'select 1 as new_id')
    put(root, 'models/linked.yml', '''models:
  - name: orders
    columns: &shared [{name: old}]
meta: {archive: *shared}
''')
    drafts, warnings = plan(root)
    assert not drafts and warnings


@pytest.mark.parametrize('stem', ['dbt_project', 'packages', 'vars'])
def test_root_metadata_is_never_a_properties_destination(tmp_path, stem):
    root = project(tmp_path, extra={'model-paths': ['.'], 'models': {'demo': {'+schema': 'reports'}}})
    config = (root / 'dbt_project.yml').read_bytes()
    put(root, stem + '.sql', 'select 42 as answer')
    drafts, _ = plan(root)
    assert list(drafts) == [stem + '.properties.yml']
    assert yaml.safe_load(drafts[stem + '.properties.yml'].text)['models'][0]['name'] == stem
    assert (root / 'dbt_project.yml').read_bytes() == config
