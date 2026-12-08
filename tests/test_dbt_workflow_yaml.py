"""Pure, bounded workflow merges preserve authored dbt properties."""
from copy import deepcopy

import pytest
import yaml

from datapug.dbt import DbtError
from datapug.dbt_workflow_yaml import merge_model_properties, merge_source_columns


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_source_preserves_other_entries_comments_and_metadata(newline):
    text = '''version: 2
# source header
sources:
  - name: raw
    description: 'Authored source'
    freshness: {warn_after: {count: 12, period: hour}}
    tables:
      - name: orders
        identifier: ORDERS
        columns:
          - name: id # stable identifier
            description: |-
              Keep this description.
            data_type: bigint
            meta: {owner: ops}
            tags: [key]
            tests: [unique] # important
      - name: untouched
        columns: [{name: id, description: 'Keep spacing'}]
  - name: elsewhere
    tables: [{name: orders, columns: [{name: other}]}]
'''.replace('\n', newline)
    columns = [{'name': 'id', 'description': 'Do not replace', 'data_type': 'integer',
                'data_tests': ['unique', 'not_null']}, {'name': 'total', 'data_type': 'numeric'}]
    original = deepcopy(columns)
    merged = merge_source_columns(text, 'raw', 'orders', columns)
    expected = yaml.safe_load(text)
    target = expected['sources'][0]['tables'][0]['columns']
    target[0]['tests'].append('not_null')
    target.append({'name': 'total', 'data_type': 'numeric'})
    assert yaml.safe_load(merged) == expected
    assert "description: |-" + newline + '              Keep this description.' in merged
    assert 'tests: [unique, "not_null"] # important' in merged
    assert merged[merged.index('      - name: untouched'):] == text[text.index('      - name: untouched'):]
    assert 'freshness: {warn_after: {count: 12, period: hour}}' in merged
    assert 'meta: {owner: ops}' in merged and 'tags: [key]' in merged
    assert merge_source_columns(merged, 'raw', 'orders', columns) == merged
    assert columns == original
    if newline == '\r\n':
        assert '\n' not in merged.replace('\r\n', '')


@pytest.mark.parametrize('blank', ['', '# authored comment', '# authored comment\r\n'])
def test_direct_blank_source_and_model_creation(blank):
    columns = [{'name': 'status', 'data_tests': [{'accepted_values': {'arguments': {'values': ['paid', 'open']}}}]}]
    source = merge_source_columns(blank, 'raw', 'orders', columns)
    model = merge_model_properties(blank, 'orders', columns)
    assert source.startswith(blank) and model.startswith(blank)
    assert yaml.safe_load(source) == {'version': 2, 'sources': [{'name': 'raw', 'tables': [{'name': 'orders', 'columns': columns}]}]}
    assert yaml.safe_load(model) == {'version': 2, 'models': [{'name': 'orders', 'columns': columns}]}
    assert merge_source_columns(source, 'raw', 'orders', columns) == source
    assert merge_model_properties(model, 'orders', columns) == model


@pytest.mark.parametrize('text', [
    'version: 2\nmodels: []\nsources: []\n',
    '{version: 2, models: [], sources: []}',
    'version: 2\nmodels: [{name: other}]\nsources: [{name: other, tables: []}]\n',
])
def test_creates_missing_entries_without_touching_other_sections(text):
    source = merge_source_columns(text, 'raw', 'orders', [{'name': 'id'}])
    before = yaml.safe_load(text)
    after = yaml.safe_load(source)
    assert after['models'] == before['models']
    assert after['sources'][:-1] == before['sources']
    model = merge_model_properties(source, 'orders', [{'name': 'id'}])
    assert yaml.safe_load(model)['sources'] == after['sources']
    assert yaml.safe_load(model)['models'][:-1] == before['models']


def test_adds_table_to_existing_source_and_column_to_empty_flow_collection():
    text = 'sources: [{name: raw, description: "keep", tables: [{name: old, columns: []}]}]\n'
    merged = merge_source_columns(text, 'raw', 'new', [{'name': 'id'}])
    assert 'name: old, columns: []' in merged and 'description: "keep"' in merged
    merged = merge_source_columns(merged, 'raw', 'old', [{'name': 'x', 'description': ''}])
    assert yaml.safe_load(merged)['sources'][0]['tables'][0]['columns'] == [{'name': 'x', 'description': ''}]


@pytest.mark.parametrize('style', ['tests', 'data_tests'])
def test_tests_are_add_only_and_argument_styles_are_idempotent(style):
    text = f'''version: 2
models:
- name: orders
  description: Never replace me
  columns:
  - name: id
    {style}:
    - unique: {{}} # authored spelling
    - relationships:
        to: "ref('customers')"
        field: id
        config: {{severity: warn}}
  - name: state
    {style}: [{{accepted_values: {{values: [paid, open], quote: true}}}}]
'''
    incoming = [{'name': 'id', 'tests': ['unique', {'relationships': {'arguments': {'to': "ref('customers')", 'field': 'id'},
                                                                            'config': {'severity': 'warn'}}}, 'not_null']},
                {'name': 'state', 'tests': [{'accepted_values': {'arguments': {'values': ['paid', 'open'], 'quote': True}}}]}]
    result = merge_model_properties(text, 'orders', incoming)
    parsed = yaml.safe_load(result)['models'][0]
    assert parsed['description'] == 'Never replace me'
    assert len(parsed['columns'][0][style]) == 3
    assert parsed['columns'][0][style][-1] == 'not_null'
    assert len(parsed['columns'][1][style]) == 1
    assert '- unique: {} # authored spelling' in result
    assert merge_model_properties(result, 'orders', incoming) == result
    assert merge_model_properties(result, 'orders', [{'name': 'id', 'tests': []}]) == result


def test_multiple_nested_additions_keep_indentation_and_document_end():
    text = '''---
version: 2
models:
    - name: orders
      columns:
          - name: id
            description: authored
          - name: state
            data_tests:
                - not_null
# preserve footer
...
'''
    columns = [{'name': 'id', 'data_type': 'bigint', 'tests': ['unique']},
               {'name': 'state', 'description': 'State', 'tests': [{'accepted_values': {'values': ['open']}}]},
               {'name': 'new', 'description': 'New'}]
    result = merge_model_properties(text, 'orders', columns)
    assert '            description: authored' in result
    assert '                - not_null' in result
    assert '# preserve footer\n' in result and result.endswith('...\n')
    parsed = yaml.safe_load(result)['models'][0]['columns']
    assert parsed[0]['data_type'] == 'bigint' and parsed[0]['tests'] == ['unique']
    assert parsed[1]['description'] == 'State' and len(parsed[1]['data_tests']) == 2
    assert parsed[2] == columns[2]
    assert merge_model_properties(result, 'orders', columns) == result


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_column_rename_keeps_metadata_and_only_rewrites_bound_self_relationships(newline):
    text = '''version: 2
models:
  - name: orders
    tests:
      - unique:
          arguments: {column_name: old}
    columns:
      - name: 'old' # authored identity
        description: "Keep old description"
        tags: [old]
        meta: {old: old}
        tests: [unique]
      - name: parent
        data_tests:
          - relationships:
              arguments:
                to: "{{ ref('orders') }}"
                field: 'old' # bound self field
          - relationships: {to: "ref('external')", field: old}
          - relationships: {to: "source('raw', 'orders')", field: old}
          - relationships: {to: "ref('package', 'orders')", field: old}
  - name: unrelated
    columns: [{name: old, tests: [not_null]}]
'''.replace('\n', newline)
    result = merge_model_properties(text, 'orders', [{'name': 'new', 'tests': ['unique', 'not_null']}], renames={'old': 'new'})
    model = yaml.safe_load(result)['models'][0]
    assert model['columns'][0] == {'name': 'new', 'description': 'Keep old description', 'tags': ['old'],
                                   'meta': {'old': 'old'}, 'tests': ['unique', 'not_null']}
    assert model['tests'][0]['unique']['arguments']['column_name'] == 'new'
    relations = model['columns'][1]['data_tests']
    assert relations[0]['relationships']['arguments']['field'] == 'new'
    assert all(value['relationships']['field'] == 'old' for value in relations[1:])
    assert "name: 'new' # authored identity" in result
    assert "field: 'new' # bound self field" in result
    assert result[result.index('  - name: unrelated'):] == text[text.index('  - name: unrelated'):]
    assert merge_model_properties(result, 'orders', [{'name': 'new', 'tests': ['unique', 'not_null']}]) == result


@pytest.mark.parametrize('flow', [False, True])
@pytest.mark.parametrize('drops', [('a',), ('b',), ('c',), ('a', 'c'), ('a', 'b', 'c')])
def test_explicit_drops_handle_first_middle_last_and_all_members(flow, drops):
    data = {'version': 2, 'models': [{'name': 'orders', 'columns': [{'name': name, 'description': name} for name in 'abc']},
                                    {'name': 'unrelated', 'columns': [{'name': 'a'}]}]}
    text = yaml.safe_dump(data, sort_keys=False, default_flow_style=flow)
    result = merge_model_properties(text, 'orders', [], drops=drops)
    expected = deepcopy(data)
    expected['models'][0]['columns'] = [value for value in expected['models'][0]['columns'] if value['name'] not in drops]
    assert yaml.safe_load(result) == expected


@pytest.mark.parametrize('flow', [False, True])
def test_drop_removes_bound_stale_tests_and_can_replace_entire_collections(flow):
    data = {'models': [{'name': 'orders', 'tests': [{'not_null': {'column_name': 'old'}}], 'columns': [
        {'name': 'old', 'tests': ['unique']},
        {'name': 'parent', 'tests': [{'relationships': {'to': "ref('orders')", 'field': 'old'}}]},
    ]}]}
    text = yaml.safe_dump(data, sort_keys=False, default_flow_style=flow)
    result = merge_model_properties(text, 'orders', [{'name': 'parent', 'tests': ['not_null']}, {'name': 'added'}], drops=['old'])
    model = yaml.safe_load(result)['models'][0]
    assert model['tests'] == []
    assert model['columns'] == [{'name': 'parent', 'tests': ['not_null']}, {'name': 'added'}]
    result = merge_model_properties(result, 'orders', [{'name': 'only_new'}], drops=['parent', 'added'])
    assert yaml.safe_load(result)['models'][0]['columns'] == [{'name': 'only_new'}]


def test_flow_trailing_commas_and_comments_survive_drops_and_additions():
    text = '''models: [{name: orders, columns: [
  {name: a}, # keep boundary comment
  {name: b},
  {name: c},
]}] # file footer
'''
    result = merge_model_properties(text, 'orders', [{'name': 'd'}], drops=['b', 'c'])
    assert yaml.safe_load(result)['models'][0]['columns'] == [{'name': 'a'}, {'name': 'd'}]
    assert '# keep boundary comment' in result and result.endswith('# file footer\n')


def test_block_drop_preserves_standalone_comments_and_other_models():
    text = '''models:
- name: orders
  columns:
  - name: old
    description: |-
      Removed description.
  # comment before retained column
  - name: kept
    tests: [unique]
# independent model
- name: other
  columns: [{name: old}]
'''
    result = merge_model_properties(text, 'orders', [], drops=['old'])
    assert '# comment before retained column\n  - name: kept' in result
    assert result[result.index('# independent model'):] == text[text.index('# independent model'):]


@pytest.mark.parametrize('text', [
    'models: [{name: orders}, {name: orders}]',
    'models: [{name: orders, columns: [{name: id}, {name: id}]}]',
    'models: [{name: orders, columns: [{name: id, name: other}]}]',
    'models: [{name: orders, columns: null}]',
    'models: [{name: orders, columns: [id]}]',
    'models: [{name: orders, columns: [{name: id, tests: unique}]}]',
    'models: [{name: orders, columns: [{name: id, tests: [], data_tests: []}]}]',
    'models: [',
    'models: {}',
    'version: true\nmodels: []',
    'version: 1\nmodels: []',
    '[]',
    'models: []\n---\nmodels: []',
])
def test_rejects_ambiguous_or_malformed_model_documents(text):
    with pytest.raises(DbtError):
        merge_model_properties(text, 'orders', [{'name': 'id', 'tests': ['not_null']}])


@pytest.mark.parametrize('text', [
    'sources: [{name: raw}, {name: raw}]',
    'sources: [{name: raw, tables: [{name: orders}, {name: orders}]}]',
    'sources: [{name: raw, tables: [{name: orders, columns: [{name: id}, {name: id}]}]}]',
    'sources: [{name: raw, tables: null}]',
])
def test_rejects_duplicate_source_table_and_column_names(text):
    with pytest.raises(DbtError):
        merge_source_columns(text, 'raw', 'orders', [{'name': 'id'}])


@pytest.mark.parametrize('text', [
    'shared: &columns [{name: id}]\nmodels: [{name: orders, columns: *columns}]',
    'models: [{name: orders, columns: &columns [{name: id}]}]\nshared: *columns',
    'models: [{name: orders, columns: [{name: id, description: &d keep}]}]\nother: *d',
    'shared: &column {name: id}\nmodels: [{name: orders, columns: [*column]}]',
    'shared: &column {description: keep}\nmodels: [{name: orders, columns: [{<<: *column, name: id}]}]',
    'models: &models [{name: orders}]\nother: *models',
    'shared: &recursive [*recursive]\nmodels: [{name: orders}]',
])
def test_rejects_aliases_and_shared_nodes_in_touched_regions(text):
    with pytest.raises(DbtError):
        merge_model_properties(text, 'orders', [{'name': 'id', 'tests': ['not_null']}])


def test_unrelated_aliases_and_custom_tests_are_not_rewritten():
    text = '''shared: &m {owner: ops}
models:
- name: other
  meta: *m
- name: orders
  columns:
  - name: id
    tests: [{package.custom: {config: {severity: warn}, threshold: 3}}]
'''
    result = merge_model_properties(text, 'orders', [{'name': 'id', 'tests': ['not_null']}])
    assert result.startswith(text[:text.index('- name: orders')])
    assert 'tests: [{package.custom: {config: {severity: warn}, threshold: 3}}, "not_null"]' in result


@pytest.mark.parametrize('test', [
    'relationships', 'accepted_values', {'unique': 'invalid'}, {'not_null': []},
    {'unique': {}, 'not_null': {}}, {'relationships': {'to': "ref('x')"}},
    {'relationships': {'to': False, 'field': 'id'}},
    {'relationships': {'to': "ref('x')", 'field': 42}},
    {'accepted_values': {'values': 'open'}}, {'accepted_values': {'values': []}},
    {'accepted_values': {'values': [{'unknown': True}]}},
    {'accepted_values': {'values': ['open'], 'quote': 'yes'}},
    {'not_null': {'arguments': []}}, {'unique': {'config': 'warn'}},
    {'not_null': {'column_name': 'id', 'arguments': {'column_name': 'other'}}},
])
def test_rejects_malformed_common_generic_tests(test):
    with pytest.raises(DbtError):
        merge_model_properties('', 'orders', [{'name': 'id', 'tests': [test]}])


@pytest.mark.parametrize('columns', [
    [{'name': 'id'}, {'name': 'id'}], [{'name': 'id', 'meta': {}}],
    [{'name': ''}], [{'name': 'id', 'description': 1}], [{'name': 'id', 'data_type': []}],
    [{'name': 'id', 'tests': [], 'data_tests': []}], [{'name': 'id', 'tests': 'unique'}],
    [{'name': 'id', 'tests': [{'accepted_values': {'values': [float('inf')]}}]}],
    [{'name': str(i)} for i in range(513)], 'id',
])
def test_rejects_invalid_column_inputs_without_mutating_them(columns):
    with pytest.raises(DbtError):
        merge_source_columns('', 'raw', 'orders', columns)


@pytest.mark.parametrize('renames,drops,incoming', [
    ({'missing': 'new'}, [], []), ({'a': 'b'}, [], []), ({'a': 'a'}, [], []),
    ({'a': 'x', 'b': 'x'}, [], []), ({'a': 'x'}, ['a'], []), ({'a': 'x'}, ['x'], []),
    ({'a': 'x'}, [], [{'name': 'a'}]), ({}, ['missing'], []), ({}, ['a', 'a'], []),
    ({}, ['a'], [{'name': 'a'}]), ({'a': 'b', 'b': 'x'}, [], []),
])
def test_rejects_ambiguous_or_conflicting_renames_and_drops(renames, drops, incoming):
    with pytest.raises(DbtError):
        merge_model_properties('models: [{name: orders, columns: [{name: a}, {name: b}]}]',
                               'orders', incoming, renames=renames, drops=drops)


def test_rejects_deep_and_shared_inputs_before_recursing():
    column = {'name': 'id'}
    with pytest.raises(DbtError):
        merge_model_properties('', 'orders', [column, column])
    deep = 'value'
    for _ in range(50):
        deep = '[' + deep + ']'
    with pytest.raises(DbtError):
        merge_model_properties('unrelated: ' + deep + '\nmodels: []', 'orders', [])


def test_adds_before_a_dropped_block_entry_without_overlapping_edits():
    text = '''models:
  - name: orders
    columns:
      - name: kept
      - name: dropped
        description: Remove this.
'''
    result = merge_model_properties(text, 'orders', [{'name': 'kept', 'description': 'Keep this.', 'tests': ['unique']}],
                                    drops=['dropped'])
    assert yaml.safe_load(result)['models'][0]['columns'] == [{'name': 'kept', 'description': 'Keep this.', 'tests': ['unique']}]


def test_accepted_values_distinguish_boolean_from_integer():
    text = 'models: [{name: orders, columns: [{name: flag, tests: [{accepted_values: {values: [1]}}]}]}]'
    incoming = [{'name': 'flag', 'tests': [{'accepted_values': {'values': [True]}}]}]
    result = merge_model_properties(text, 'orders', incoming)
    tests = yaml.safe_load(result)['models'][0]['columns'][0]['tests']
    assert len(tests) == 2
    assert type(tests[0]['accepted_values']['values'][0]) is int
    assert tests[1]['accepted_values']['values'] == [True]
    assert merge_model_properties(result, 'orders', incoming) == result


def test_source_alias_rejection_and_noop_preservation():
    aliased = 'shared: &columns [{name: id}]\nsources: [{name: raw, tables: [{name: orders, columns: *columns}]}]'
    with pytest.raises(DbtError):
        merge_source_columns(aliased, 'raw', 'orders', [{'name': 'id'}])
    text = 'version: 2\r\nsources: [{name: raw, tables: [{name: orders, columns: [{name: id}]}]}] # keep\r\n'
    assert merge_source_columns(text, 'raw', 'orders', [{'name': 'id'}]) == text