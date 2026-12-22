"""Reviewing one dbt YAML node must never accept its diff hunk's other nodes."""

from itertools import permutations

import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt.yaml_review import EntryKey, apply_entry, changed_entries

ORDERS = ('source', 'raw', 'orders')
USERS = ('source', 'raw', 'users')
MODEL = ('model', '', 'orders')
HEADER = "version: 2\nsources:\n  - name: 'raw'\n    tables:\n"
A = '      - name: orders\n'
B = '      - name: users\n'


def _both_ways(before: str, after: str, first: EntryKey, second: EntryKey, only_first: str, only_second: str):
    assert changed_entries(before, after) == {first, second}
    for key, other, partial in ((first, second, only_first), (second, first, only_second)):
        assert apply_entry(before, after, key) == partial
        assert changed_entries(partial, after) == {other}
        assert apply_entry(partial, after, other) == after
        with pytest.raises(DbtError):
            apply_entry(partial, after, key)


@pytest.mark.parametrize('eol', ['\n', '\r\n', '\r'])
@pytest.mark.parametrize('trailing', [True, False])
def test_adjacent_additions_in_one_hunk(eol, trailing):
    def text(items):
        value = HEADER + '      - name: existing  # keep\n' + items
        return (value if trailing else value[:-1]).replace('\n', eol)

    _both_ways(text(''), text(A + B), ORDERS, USERS, text(A), text(B))


def test_modify_two_adjacent_tables_with_nested_columns_and_multiline_values():
    old_a = A + '        columns: [{name: id, tests: [unique]}]\n'
    new_a = A + (
        '        columns:\n          - name: "id" # keep quotes\n'
        '            data_tests:\n              - accepted_values:\n'
        "                  arguments: {values: [1, '02']}\n"
        '        description: |+ # docs\n          # literal data\n          - name: not_a_table\n\n'
    )
    old_b = B + '        identifier: old # table\n'
    new_b = B + "        identifier: 'new' # changed\n"
    tail = '    schema: warehouse\n# leave me alone\nmodels: []\n'
    _both_ways(HEADER + old_a + old_b + tail, HEADER + new_a + new_b + tail, ORDERS, USERS,
               HEADER + new_a + old_b + tail, HEADER + old_a + new_b + tail)


def test_qualified_table_only_not_shared_or_unrelated_edits():
    other = "  - name: replica\n    tables:\n" + A
    before = HEADER + A + other + 'models:\n  - name: orders\n'
    after = before.replace('version: 2', 'version: 3').replace("'raw'", "'raw'\n    schema: changed")
    after = after.replace(A, A + '        description: revised\n').replace('  - name: orders\n', '  - name: "orders"\n')
    assert changed_entries(before, after) == {ORDERS, ('source', 'replica', 'orders'), MODEL}
    assert apply_entry(before, after, ORDERS) == before.replace(A, '      - name: "orders"\n        description: revised\n', 1)
    assert apply_entry(before, after, MODEL) == HEADER + A + other + 'models:\n  - name: "orders"\n'
    with pytest.raises(DbtError):
        apply_entry(before, after, ('source', '', 'orders'))


def test_new_file_and_new_group_keep_only_selected_scaffolding():
    base = '---\n# Properties\nversion: 2\n'
    source = "\nsources:\n  - name: raw\n    database: '{{ target.database }}'\n    tables:\n"
    end = '    schema: main\n...\n'
    _both_ways('', base + source + A + B + end, ORDERS, USERS,
               base + source + A + end, base + source + B + end)
    existing = HEADER.replace('raw', 'other') + A
    addition = "\n  - name: raw\n    schema: main\n    tables:\n"
    _both_ways(existing, existing + addition + A + B, ORDERS, USERS,
               existing + addition + A, existing + addition + B)


def test_new_file_multiple_sections_and_sources_all_acceptance_orders():
    other = ('source', 'backup', 'orders')
    after = ('version: 2\nmodels:\n- name: orders\n\nsources:\n  - name: raw\n    tables:\n' + A + B
             + '\n  - name: backup\n    tables:\n' + A).rstrip().replace('\n', '\r\n')
    for order in permutations((ORDERS, USERS, MODEL, other)):
        current = ''
        for i, key in enumerate(order):
            assert changed_entries(current, after) == set(order[i:])
            current = apply_entry(current, after, key)
        assert current == after


def test_new_file_does_not_copy_unrelated_root_fields():
    after = 'version: 2\nvars: {private: true}\nmodels:\n- name: orders\nmacros:\n- name: do_work\n'
    assert apply_entry('', after, MODEL) == 'version: 2\nmodels:\n- name: orders\n'


def test_insert_before_existing_sibling_without_stealing_its_comment():
    tail = '      # already reviewed\n      - name: existing # unchanged\n# footer\n'
    _both_ways(HEADER + tail, HEADER + A + B + tail, ORDERS, USERS, HEADER + A + tail, HEADER + B + tail)


def test_insert_after_shared_header_and_before_first_table():
    header = HEADER + '      # all tables below\n'
    last = '      - name: existing\n'
    _both_ways(header + last, header + A + B + last, ORDERS, USERS, header + A + last, header + B + last)


def test_add_missing_tables_in_existing_source_without_changing_shared_fields():
    start = "sources:\n  - name: 'raw'\n"
    before = start + '    schema: original\n'
    after = start + '    tables:\n' + A + B + '    schema: changed\n'
    assert apply_entry(before, after, USERS) == start + '    tables:\n' + B + '    schema: original\n'


def test_mixed_modification_and_addition_at_end_of_file():
    old = A.rstrip()
    revised = A + '        description: revised\n'
    _both_ways(HEADER + old, HEADER + revised + B.rstrip(), ORDERS, USERS,
               HEADER + revised.rstrip(), HEADER + A + B.rstrip())


def test_new_sections_with_no_version_and_comment_only_baseline():
    header = '# Properties\n'
    models = 'models:\n  - name: orders\n'
    sources = HEADER.removeprefix('version: 2\n') + A
    for before in ('', header):
        _both_ways(before, header + models + '\n' + sources, MODEL, ORDERS,
                   header + models, header + '\n' + sources)


def test_insert_before_first_section_cannot_split_shared_comment_line():
    header = '# Keep the existing header\n'
    sources = HEADER.removeprefix('version: 2\n') + A
    models = 'models:\n  - name: orders\n'
    before = (header + sources).replace('\n', '\r\n')
    target = '# New header\n' + models + '\n' + sources
    assert apply_entry(before, target, MODEL) == (header + models + sources).replace('\n', '\r\n')


def test_shadow_crlf_baseline_finishes_in_editor_lf_only_after_last_entry():
    base = HEADER + '      - name: unchanged\n        description: |\n          keep me\n'
    before = base.replace('\n', '\r\n')
    assert not changed_entries(before, base)
    assert changed_entries(before, base + A) == {ORDERS}
    assert apply_entry(before, base + A, ORDERS) == base + A
    _both_ways(before, base + A + B, ORDERS, USERS,
               before + A.replace('\n', '\r\n'), before + B.replace('\n', '\r\n'))


def test_shadow_crlf_never_finishes_over_other_pending_changes():
    before = ('# Original\n' + HEADER + A).replace('\n', '\r\n')
    after = '# Changed\n' + HEADER.replace('version: 2', 'version: 3') + A + B
    assert changed_entries(before, after) == {USERS}
    assert apply_entry(before, after, USERS) == before + B.replace('\n', '\r\n')


def test_adjacent_safe_removals_keep_neighbors_and_empty_placeholder():
    tail = '      # retained\n      - name: existing # unchanged\n'
    _both_ways(HEADER + A + B + tail, HEADER + tail, ORDERS, USERS, HEADER + B + tail, HEADER + A + tail)
    empty = HEADER.rstrip() + ' []\n'
    _both_ways(HEADER + A + B, empty, ORDERS, USERS, HEADER + B, HEADER + A)
    _both_ways(empty, HEADER + A + B, ORDERS, USERS, HEADER + A, HEADER + B)


@pytest.mark.parametrize(('section', 'kind'), [('models', 'model'), ('seeds', 'seed'), ('snapshots', 'snapshot'),
                                               ('analyses', 'analysis'), ('tests', 'test'), ('data_tests', 'test'),
                                               ('unit_tests', 'unit_test'), ('exposures', 'exposure')])
def test_named_properties_match_resource_kinds(section, kind):
    before = f'{section}:\n- name: orders\n  description: old\n- name: users\n'
    after = before.replace('old', '"# new"')
    key = (kind, '', 'orders')
    assert changed_entries(before, after) == {key}
    assert apply_entry(before, after, key) == after


@pytest.mark.parametrize('unsafe', [
    'broken: [', '---\nmodels: []\n---\nmodels: []', 'models: [ {name: orders} ]',
    'version: {unrelated: data}\nmodels:\n- name: orders', 'models:\n  - name: orders\r\n',
    'models: {name: orders}', 'models:\n- name: orders\n- name: orders',
    'models:\n- name: orders\n  name: users', 'models:\n- name: orders\n  config: {x: 1, x: 2}',
    'models:\n- name: orders\n  columns: [{name: id}, {name: id}]',
    'models:\n- &item {name: orders}\n- *item', "models:\n- name: '{{ dynamic }}'",
    'models:\n- name: orders\n- missing: name', 'models:\n- name: true',
    HEADER + A + A, HEADER + A + "  - name: raw\n    tables:\n" + B,
    'tests:\n- name: orders\ndata_tests:\n- name: orders',
])
def test_ambiguous_or_unsupported_never_falls_back_to_whole_file(unsafe):
    for before, after in (('', unsafe), (unsafe, 'models:\n- name: orders\n')):
        assert not changed_entries(before, after)
        for key in (ORDERS, MODEL):
            with pytest.raises(DbtError):
                apply_entry(before, after, key)


@pytest.mark.parametrize('after', [HEADER + B + A, (HEADER + A + B).replace('      -', '        -'),
                                   'version: 2\n', HEADER + A + B, HEADER.replace('tables:', 'tables: # shared') + A + B])
def test_unsafe_structure_and_unmatched_changes_are_not_selectable(after):
    before = HEADER + A + B
    assert not changed_entries(before, after)
    with pytest.raises(DbtError):
        apply_entry(before, after, ORDERS)
