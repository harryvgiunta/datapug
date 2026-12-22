"""Project documentation derives facts offline and edits effective authored YAML only."""
import pytest
import yaml

from datapug_dbt.dbt_files import DbtFile, DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_project_docs import plan_project_docs
from datapug.sql import ColumnDef, SchemaContext, TableDef
from tests.test_dbt_exchange import project, put


def plan(root, schema=SchemaContext(), overlays=None, dialect='postgres', hints=None):
    files = DbtFiles(root)
    overlays = overlays or {}
    index = DbtIndex(files, overlays, dialect=dialect, include_artifact=False)

    def read(path):
        before = files.read(path, missing=True)
        return DbtFile(overlays.get(path, before.text), before.revision, before.bom)

    advisory = {r.key: hints[r.name] for r in index.resources.values() if hints and r.name in hints}
    drafts, warnings = plan_project_docs(files, index, schema, dialect, read, advisory=advisory)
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
            data_type: integer # obsolete type
            config: {tags: [key]}
          - name: obsolete
      - name: items
        columns: [{name: amount, description: ''}]
models:
  - name: report   # dbt config stays
    config: {materialized: view}
    columns:
      - name: retired
'''.replace('\n', '\r\n')
    put(home, props, '\ufeff' + original)
    put(home, 'transform/core/report.sql', 'select 0 as wrong_disk_column')
    sql = '''with orders as (select * from {{ source('landing', 'orders') }})
select id as order_id, "OrderID", id + 1 as incremented from orders'''
    overlays = {'transform/core/report.sql': sql}
    schema = SchemaContext((TableDef('"Sales"."Order.Inventory"', columns=(
        ColumnDef('id', 'bigint', 'Catalog key'), ColumnDef('OrderID', 'text', 'Imported order reference', ('private',)))),
        TableDef('"Sales".items', columns=(ColumnDef('amount', 'numeric', 'Order amount'),))))
    put(home, 'transform/core/new.sql', "select * from {{ ref('report') }}")
    put(home, 'dbt_packages/vendor/models/hidden.sql', 'select 1 as secret')
    drafts, warnings = plan(home, schema, overlays)
    assert not warnings, warnings
    assert set(drafts) == {props, 'transform/core/new.yml'}
    assert drafts[props].before.text == original and not (home / 'transform/core/new.yml').exists()
    assert drafts[props].before.bom
    text = drafts[props].text
    assert "name: id   # surrogate key\r\n            description: 'Authored description'" in text
    assert 'name: report   # dbt config stays\r\n    config: {materialized: view}' in text
    assert '\n' not in text.replace('\r\n', '') and 'private' not in text
    data = yaml.safe_load(text)
    orders, items = data['sources'][0]['tables']
    key, quoted = orders['columns']
    assert key == {'name': 'id', 'description': 'Authored description', 'data_tests': ['unique'],
                   'data_type': 'bigint', 'config': {'tags': ['key'], 'meta': {}}}
    assert 'data_type: bigint # obsolete type' in text
    assert quoted == {'name': 'OrderID', 'description': 'Imported order reference', 'data_type': 'text',
                      'quote': True, 'config': {'meta': {}}}
    assert items['columns'][0]['description'] == 'Order amount'
    assert 'Authored description' in orders['description'] and 'Imported order reference' in orders['description']
    assert 'Order amount' in items['description'] and 'obsolete' not in orders['description']
    group = data['sources'][0]['description']
    assert all(name in group for name in ('orders', 'items', 'order reference', 'Order amount'))
    output = data['models'][0]['columns']
    assert [c['name'] for c in output] == ['order_id', 'OrderID', 'incremented']
    assert all('description' not in c for c in output[:2])
    assert 'Order.Inventory' in output[2]['description'] and 'id' in output[2]['description']
    downstream = yaml.safe_load(drafts['transform/core/new.yml'].text)['models'][0]['columns']
    assert [c['name'] for c in downstream] == ['order_id', 'OrderID', 'incremented']
    assert all('description' not in c for c in downstream)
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


def test_duplicate_catalog_identity_and_package_paths_never_authorize_removal(tmp_path):
    root = project(tmp_path, extra={'packages-install-path': 'models/vendor'})
    props = 'models/sources.yml'
    original = '''sources: [{name: raw, tables: [{name: t, columns: [{name: keep, description: Authored}]}]}]\n'''
    put(root, props, original)
    put(root, 'models/vendor/p/models/foreign.sql', 'select 1 as must_not_edit')
    table = TableDef('raw.t', columns=(ColumnDef('other', 'text'),))
    drafts, warnings = plan(root, SchemaContext((table, TableDef('"raw"."t"', columns=table.columns))))
    assert warnings and set(drafts) == {props}
    table = yaml.safe_load(drafts[props].text)['sources'][0]['tables'][0]
    assert table['columns'] == [{'name': 'keep', 'description': 'Authored', 'config': {'meta': {}}}]
    assert 'catalog incomplete' in table['description'] and 'other' not in table['description']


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
        {'name': 'ID', 'data_type': 'INTEGER', 'description': 'Key', 'config': {'meta': {}}}]
    assert yaml.safe_load(drafts['models/result.yml'].text)['models'][0]['columns'] == [
        {'name': 'id', 'data_type': 'INTEGER'}]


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


def test_authored_docs_both_meta_spellings_and_advisory_only_sources(tmp_path):
    root = project(tmp_path)
    path = 'models/sources.yml'
    put(root, path, '''sources:
  - name: raw
    description: Curated source group.
    tables:
      - name: raw_values
        description: Curated table.
        columns:
          - name: n # legacy spelling is still supported
            meta: {units: cents}
            description: 'Curated amount'
          - name: city
            config: {meta: {owner: team}, tags: [dimensions]}
          - name: gone
  - name: archived
    tables:
      - name: notes
        columns: [{name: old, data_type: text, description: Retained}]
''')
    schema = SchemaContext((TableDef('raw.raw_values', columns=(ColumnDef('n', 'numeric', 'Not curated'),
                                                              ColumnDef('city', 'text', 'City label'))),
                            TableDef('archived.notes')))
    hints = {'notes': (ColumnDef('old', 'integer', 'Hint'), ColumnDef('extra', 'integer', 'Extra note'))}
    drafts, warnings = plan(root, schema, hints=hints)
    assert warnings and set(drafts) == {path}
    text = drafts[path].text
    raw, archived = yaml.safe_load(text)['sources']
    assert '# legacy spelling is still supported' in text and 'Curated source group.' == raw['description']
    table, = raw['tables']
    assert table['description'] == 'Curated table.'
    assert table['columns'] == [
        {'name': 'n', 'data_type': 'numeric', 'description': 'Curated amount', 'meta': {'units': 'cents'}},
        {'name': 'city', 'data_type': 'text', 'description': 'City label',
         'config': {'meta': {'owner': 'team'}, 'tags': ['dimensions']}}]
    notes, = archived['tables']
    assert 'Retained' in notes['description'] and 'Extra note' in notes['description']
    assert 'catalog incomplete' in archived['description']
    assert notes['columns'] == [
        {'name': 'old', 'data_type': 'text', 'description': 'Retained', 'config': {'meta': {}}},
        {'name': 'extra', 'data_type': 'integer', 'description': 'Extra note', 'config': {'meta': {}}}]
    assert not plan(root, schema, overlays={path: text}, hints=hints)[0]


def test_only_local_new_values_gain_model_descriptions(tmp_path):
    root = project(tmp_path)
    path = 'models/shared.yml'
    put(root, path, '''sources: [{name: raw, tables: [{name: input}]}]
models:
  - name: first
    columns:
      - {name: same, description: 'Editorial context', meta: {legacy: true}}
      - {name: plus_two, description: 'Existing output documentation'}
  - name: last
''')
    put(root, 'models/first.sql', '''with local_fields as (
select id as same, id + 1 as plus_one, id + 2 as plus_two, 42 as fixed from {{ source('raw', 'input') }}
)
select * from local_fields''')
    put(root, 'models/last.sql', "select f.*, plus_one * 2 as doubled from {{ ref('first') }} as f")
    schema = SchemaContext((TableDef('raw.input', columns=(ColumnDef('id', 'integer', 'Key'),)),))
    drafts, warnings = plan(root, schema)
    assert not warnings, warnings
    first, last = yaml.safe_load(drafts[path].text)['models']
    first = {c['name']: c for c in first['columns']}
    assert first['same']['description'] == 'Editorial context' and first['same']['meta'] == {'legacy': True}
    assert first['plus_two']['description'] == 'Existing output documentation'
    assert 'id' in first['plus_one']['description'] and 'Constant' in first['fixed']['description']
    assert [c['name'] for c in last['columns']] == ['same', 'plus_one', 'plus_two', 'fixed', 'doubled']
    assert all('description' not in c for c in last['columns'][:-1])
    assert 'plus_one' in last['columns'][-1]['description']
    assert not plan(root, schema, overlays={path: drafts[path].text})[0]


def test_summaries_keep_templates_in_their_authored_context(tmp_path):
    root = project(tmp_path)
    path = 'models/sources.yml'
    put(root, path, '''sources:
  - name: raw
    tables:
      - name: input
        columns:
          - name: curated
            description: "{{ doc('curated_field') }}"
          - name: existing
''')
    template = "{{ env_var('SENSITIVE') }}"
    schema = SchemaContext((TableDef('raw.input', columns=(ColumnDef('curated', 'text'),
                            ColumnDef('existing', 'text', template), ColumnDef('added', 'text', template))),))
    drafts, warnings = plan(root, schema)
    assert not warnings, warnings
    text = drafts[path].text
    assert template not in text and text.count("{{ doc('curated_field') }}") == 1
    source, = yaml.safe_load(text)['sources']
    table, = source['tables']
    assert table['columns'][0]['description'] == "{{ doc('curated_field') }}"
    assert all(name in table['description'] for name in ('curated', 'existing', 'added'))
    assert all(c['description'].strip() for c in table['columns'])
