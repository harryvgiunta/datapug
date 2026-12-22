"""Source registration is idempotent, project-confined, and produces only drafts."""
from __future__ import annotations

import pytest
import yaml

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_edits import DbtDraft, add_description, save_dbt_drafts
from datapug_dbt.dbt_files import DbtFile, DbtFiles, DbtModel
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_source_edits import MissingSource, plan_source_table, scan_missing_sources
from tests.test_dbt_exchange import project, put


def test_aliases_comments_and_repeated_requests_use_open_text(tmp_path):
    root = project(tmp_path, model_path='transform')
    relative = 'transform/people/properties.yaml'
    file = put(root, relative, 'version: 2\n')
    text = ('# keep notes\nversion: 2\nsources:\n  - name: hr\n    schema: people\n'
            '    description: Caf\u00e9\n    tables:\n      - name: employees  # logical name\n'
            '        identifier: staff\n        columns: [{name: id}]\n'
            'models: [{name: existing}]  # mixed properties\n').replace('\n', '\r\n')
    files = DbtFiles(root)
    open_file = DbtFile(text, files.read(relative).revision, bom=True)

    def read(path):
        return open_file if path == relative else files.read(path, missing=True)

    unchanged, source, table = plan_source_table(files, read, 'people', 'staff')
    assert (source, table) == ('hr', 'employees')
    assert unchanged.before is open_file and unchanged.text == text

    draft, source, table = plan_source_table(files, read, 'people', 'managers')
    assert draft.path == relative and draft.before is open_file
    assert (source, table) == ('hr', 'managers')
    assert draft.text == text.replace('models:', '      - name: managers\r\nmodels:')
    open_file = DbtFile(draft.text, open_file.revision, bom=True)
    repeated, *_ = plan_source_table(files, read, 'people', 'managers')
    assert repeated.text == repeated.before.text == draft.text
    assert file.read_bytes() == b'version: 2\n'


def test_new_file_in_model_path_and_group_in_staged_file(tmp_path):
    root = project(tmp_path, model_path='transform/core')
    put(root, 'models/sources.yml', 'broken: [')  # Outside configured model-paths.
    files = DbtFiles(root)
    pending = {}

    def read(path):
        return pending[path] if path in pending else files.read(path, missing=True)

    draft, source, table = plan_source_table(files, read, 'people', 'staff')
    assert draft.path == 'transform/core/sources.yml' and draft.before == DbtFile('', '')
    assert (source, table) == ('people', 'staff')
    pending[draft.path] = DbtFile(draft.text, '')
    next_draft, *_ = plan_source_table(files, read, 'sales', 'orders')
    assert yaml.safe_load(next_draft.text) == {'version': 2, 'sources': [
        {'name': 'people', 'tables': [{'name': 'staff'}]}, {'name': 'sales', 'tables': [{'name': 'orders'}]}]}
    assert not (root / draft.path).exists()


def test_split_source_requires_unique_destination_and_never_duplicates(tmp_path):
    root = project(tmp_path)
    first, second = 'models/a.yml', 'models/b.yaml'
    put(root, first, 'sources: [{name: people, tables: [{name: staff}]}]\n')
    staged = DbtFile('sources: [{name: people, tables: [{name: offices}, ]}]\n', '')
    files = DbtFiles(root)

    def plan(table, path=None):
        return plan_source_table(files, lambda p: staged if p == second else files.read(p, missing=True),
                                 'people', table, path=path, draft_paths=[second])

    assert plan('offices')[0].text == staged.text
    with pytest.raises(DbtError, match='exact YAML'):
        plan('managers')
    with pytest.raises(DbtError, match='Conflicting'):
        plan('staff', second)
    draft, *_ = plan('managers', second)
    assert yaml.safe_load(draft.text)['sources'][0]['tables'] == [{'name': 'offices'}, {'name': 'managers'}]
    assert draft.before is staged


@pytest.mark.parametrize(('text', 'message'), [
    ('sources: [{name: people, schema: other}]', 'different physical schema'),
    ('sources: [{name: people, tables: [{name: staff, identifier: another}]}]', 'Conflicting'),
    ('sources: [{name: people, tables: [{name: old, identifier: staff}, {name: staff}]}]', 'Multiple'),
    ('sources: [{name: people, tables: [{name: boss, identifier: staff}, {name: boss}]}]', 'Conflicting'),
    ('sources: [{name: people, schema: "{{ var(\'landing\') }}"}]', 'literal'),
    ('sources: [{name: people, config: {enabled: false}}]', 'disabled'),
    ('sources: [', 'Invalid YAML'),
    ('sources: []\nsources: []', 'duplicate keys'),
    ('defaults: &tables [{name: offices}]\nsources: [{name: people, tables: *tables}]', 'alias'),
])
def test_unsafe_bindings_and_edits_fail_closed(tmp_path, text, message):
    root = project(tmp_path)
    yaml_file = put(root, 'models/properties.yaml', text)
    files = DbtFiles(root)
    with pytest.raises(DbtError, match=message):
        plan_source_table(files, lambda p: files.read(p, missing=True), 'people', 'staff')
    assert yaml_file.read_text() == text


def test_exact_yaml_target_respects_model_paths_and_ignore_rules(tmp_path):
    root = project(tmp_path, extra={'target-path': 'models/build'})
    put(root, '.dbtignore', 'models/private/**\n')
    for p in ('models/profiles.yml', 'models/private/sources.yaml', 'models/build/sources.yml'):
        put(root, p, 'invalid: [')
    files = DbtFiles(root)
    seen = []

    def read(path):
        seen.append(path)
        return files.read(path, missing=True)

    path = 'models/hr/properties.yaml'
    draft, *_ = plan_source_table(files, read, 'people', 'staff', path=path)
    assert draft.path == path and seen == [path]
    for bad in ('../outside.yaml', 'dbt_project.yml', 'models/profiles.yml', 'models/private/sources.yaml',
                'models/build/sources.yml', 'tests/new.yml', 'models/jobs.sql'):
        with pytest.raises(DbtError):
            plan_source_table(files, read, 'people', 'staff', path=bad)
    assert seen == [path]


def test_missing_source_requires_unique_writable_owner(tmp_path):
    root = project(tmp_path)
    put(root, 'models/first.yml', 'sources: [{name: people}, {name: disabled, config: {enabled: false}}]\n')
    put(root, 'models/second.yaml', 'sources: [{name: people, schema: backoffice}]\n')
    put(root, 'tests/properties.yml', 'sources: [{name: other, tables: []}]\n')
    put(root, 'models/third.yml', '''sources:
  - name: landing
    schema: "{{ var('landing_schema') }}"
    tables: [{name: previous}]
''')
    files = DbtFiles(root)
    requests = [MissingSource(group, 'staff') for group in ('people', 'disabled', 'other', 'landing', 'new')]
    physical = MissingSource('warehouse', 'staff', physical=True)
    scan = scan_missing_sources(DbtIndex(files, {}), lambda p: files.read(p, missing=True), [*requests, physical], ())
    for blocked in (*requests[:3], physical):
        assert scan.destination(blocked) is None
        with pytest.raises(DbtError):
            scan.draft(blocked)
    draft = scan.draft(requests[3])
    assert draft.path == 'models/third.yml'
    assert yaml.safe_load(draft.text)['sources'] == [{'name': 'landing', 'schema': "{{ var('landing_schema') }}",
                                                     'tables': [{'name': 'previous'}, {'name': 'staff'}]}]
    assert scan.draft(requests[4]).path == 'models/sources.yml'


def test_comment_only_conventional_yaml_is_preserved(tmp_path):
    root = project(tmp_path)
    path = 'models/sources.yaml'
    text = '# reserved for the People team'
    put(root, path, text)
    files = DbtFiles(root)
    draft, *_ = plan_source_table(files, lambda p: files.read(p, missing=True), 'people', 'staff')
    assert draft.path == path and draft.text.startswith(text + '\n')
    assert yaml.safe_load(draft.text)['sources'][0]['tables'] == [{'name': 'staff'}]


@pytest.mark.parametrize(('existing', 'replacement'), [
    ("        description : 'prior' # retained\r", "        description : 'new notes' # retained\r"),
    ('        description: |- # block header\r          old line\r', '        description: new notes # block header\r'),
    ('', '        description: new notes\r'),
], ids=['quoted-scalar', 'block-scalar-with-comment', 'insert-version-description'])
def test_description_patch_preserves_other_bytes(tmp_path, existing, replacement):
    home = project(tmp_path)
    path = 'models/notes.yml'
    prefix = ('\ufeff# Caf\u00e9\rversion: 02\rdefaults: &tags [nightly,  daily]\rmodels:\r'
              '  - name: report\r    versions:\r      - v: 1 # edit this version only\r')
    suffix = '      - {v: 2, description: prior}\rother: *tags # alias\r'
    file = put(home, path, prefix + existing + suffix)
    project_files = DbtFiles(home)
    before = project_files.read(path)
    text = add_description(DbtModel('models/report_v1.sql', 'report', path, version='1'), before, 'new notes')
    save_dbt_drafts(project_files, (DbtDraft(path, before, text),))
    assert file.read_bytes() == (prefix + replacement + suffix).encode('utf-8')


def test_description_shared_with_an_alias_is_not_rewritten():
    text = 'models: [{name: report, description: &doc previous}, {name: other, description: *doc}]\n'
    model = DbtModel('models/report.sql', 'report', 'models/schema.yml')
    with pytest.raises(DbtError, match='alias'):
        add_description(model, DbtFile(text, ''), 'changed')


@pytest.mark.parametrize('draft_marker', [False, True])
def test_nested_source_groups_are_neither_read_nor_writable(tmp_path, draft_marker):
    root = project(tmp_path)
    marker = 'models/nested/dbt_project.yml'
    overlays = {marker: 'name: child\n'} if draft_marker else {}
    if not draft_marker:
        put(root, marker, 'name: child\n')
    put(root, 'models/nested/models/schema.yml', 'sources: [{name: landing, tables: [{name: staff}]}]')
    files = DbtFiles(root)
    index = DbtIndex(files, overlays, include_artifact=False)
    seen = []

    def read(path):
        seen.append(path)
        return files.read(path, missing=True)

    req = MissingSource('landing', 'staff')
    assert scan_missing_sources(index, read, [req], overlays).draft(req).path == 'models/sources.yml'
    assert plan_source_table(files, read, 'landing', 'staff', draft_paths=overlays)[0].path == 'models/sources.yml'
    for nested in ('models/nested/models/schema.yml', 'models/nested/new.yml'):
        with pytest.raises(DbtError):
            scan_missing_sources(index, read, [req], overlays, default=nested)
        with pytest.raises(DbtError):
            plan_source_table(files, read, 'landing', 'staff', path=nested, draft_paths=overlays)
    assert set(seen) == {'models/sources.yml'}
