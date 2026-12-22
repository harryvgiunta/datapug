"""Project-owned YAML supplies names and paths, never evaluated variable values."""
import asyncio
import os

import pytest
import yaml
from textual.widgets import TextArea

from datapug_dbt.dbt import DbtCompileRequired, DbtError, DbtProject
from datapug_dbt.dbt_edits import DbtDraft
from datapug_dbt.dbt_files import DbtFile, DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_vars import read_project_vars, save_project_vars
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtVarsScreen
from tests.omp_test_support import offline_manifest
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, workspace


def test_project_and_confirmed_package_scopes_do_not_flatten_dict_variables(tmp_path):
    home = project(tmp_path, extra={'vars': {
        'account-region': 'PRIVATE_TOKEN', 'demo': {'package Flag': 1}, 'dbt_utils': {'day-offset': 4},
        'finance': {'local-limit': 7}, 'upstream': {'stage': 'dev'},
        'opaque': {'secret.field': 3, 'vars': {'not-a-declaration': 1}},
    }, 'on-run-start': ["{{ var('from-hook', env_var('SECRET')) }}"]})
    put(home, 'packages.yml', 'packages: [{package: dbt-labs/dbt_utils}, {local: vendor/finance-app}]')
    put(home, 'dependencies.yml', 'projects: [{name: upstream}]')
    put(home, 'vendor/finance-app/dbt_project.yml', 'name: finance\nvars: {vendor_only: private}')
    put(home, 'vendor/finance-app/data.yaml', 'vars: {foreign: private}')
    index = DbtIndex(DbtFiles(home), {}, include_artifact=False)
    assert index.variables == dict.fromkeys(('account-region', 'package Flag', 'opaque', 'from-hook'), 'dbt_project.yml')
    with pytest.raises(TypeError):
        index.variables['account-region'] = 'PRIVATE_TOKEN'


def test_separate_vars_save_is_parsed_by_pinned_core(tmp_path):
    home = project(tmp_path, extra={'config-version': 2, 'profile': 'demo', 'vars': {}})
    primary = (home / 'dbt_project.yml').read_bytes()
    path = put(home, 'vars.yml', '\ufeff# retain me\r\nvars:\r\n  report: global\r\n  demo:\r\n    report: before\r\n')
    put(home, 'models/example.sql', "{{ config(alias=var('report')) }}select 1 as id")
    files = DbtFiles(home)
    before, text = read_project_vars(files)
    assert before.path == 'vars.yml' and yaml.safe_load(text)['demo']['report'] == 'before'
    save_project_vars(files, before, text.replace('before', 'after_edit'))
    assert (home / 'dbt_project.yml').read_bytes() == primary
    assert path.read_bytes().startswith(b'\xef\xbb\xbf# retain me\r\n')
    assert offline_manifest(tmp_path, home)['nodes']['model.demo.example']['alias'] == 'after_edit'


@pytest.mark.parametrize(('primary', 'secondary', 'owner'), [
    ({'x': 1}, None, 'dbt_project.yml'), ({'x': 1}, 'vars: {}', 'dbt_project.yml'),
    ({}, 'vars: {x: 1}', 'vars.yml'), ({}, '# reserved for variables\n', 'vars.yml'), ({}, None, 'dbt_project.yml'),
])
def test_save_revalidates_owner_and_nonowner_even_when_missing(tmp_path, primary, secondary, owner):
    home = project(tmp_path, extra={'vars': primary})
    if secondary is not None:
        put(home, 'vars.yml', secondary)
    files = DbtFiles(home)
    before, _ = read_project_vars(files)
    assert before.path == owner
    other = 'vars.yml' if owner == 'dbt_project.yml' else 'dbt_project.yml'
    put(home, other, 'name: demo\nvars: {external: 5}\n')
    with pytest.raises(DbtError):
        save_project_vars(files, before, 'replacement: 2')
    assert files.read(owner) == before.owner
    assert 'external' in files.read(other).text


def test_external_owner_write_is_not_overwritten(tmp_path):
    home = project(tmp_path)
    put(home, 'vars.yml', 'vars: {reviewed: 1}')
    files = DbtFiles(home)
    before, _ = read_project_vars(files)
    path = put(home, 'vars.yml', 'vars: {external: 2}')
    with pytest.raises(DbtError):
        save_project_vars(files, before, 'edited: 3')
    assert path.read_text() == 'vars: {external: 2}'


def test_two_nonempty_owners_are_refused_without_values_in_warnings(tmp_path):
    home = project(tmp_path, extra={'vars': {'primary': 'PRIVATE_VALUE'}})
    put(home, 'vars.yml', 'vars: {secondary: PRIVATE_VALUE}')
    files = DbtFiles(home)
    with pytest.raises(DbtError, match='both'):
        read_project_vars(files)
    with pytest.raises(DbtError, match='both'):
        DbtProject(home)
    index = DbtIndex(files, {}, include_artifact=False)
    assert not index.variables and any('both' in w for w in index.warnings)
    assert 'PRIVATE_VALUE' not in repr(index.warnings)


def test_root_file_drafts_and_offline_package_precedence(tmp_path):
    home = project(tmp_path)
    put(home, 'vars.yml', 'vars: {n: 1, demo: {n: 2}, other: {only_there: 3}}')
    put(home, 'packages.yml', 'packages: [{package: dbt-labs/other}]')
    converter = DbtProject(home)
    assert converter.render_query("select {{ var('n') }}, {{ var('only_there', 4) }}", database='') == 'select 2, 4'
    draft = 'vars: {new_name: value, demo: {local_name: 2}, other: {foreign_name: 3}}'
    index = DbtIndex(DbtFiles(home), {'vars.yml': draft}, include_artifact=False)
    assert index.variables == dict.fromkeys(('new_name', 'local_name'), 'vars.yml')
    put(home, 'vars.yml', draft)
    assert converter.artifact_key != DbtProject(home).artifact_key


def test_compiled_sql_predating_vars_file_is_not_reused(tmp_path):
    home = project(tmp_path)
    raw = "select {{ var('n') }}"
    put(home, 'models/model.sql', raw)
    artifact = put(home, 'target/compiled/demo/models/model.sql', 'select 1')
    configuration = put(home, 'vars.yml', 'vars: {n: 2}')
    future = artifact.stat().st_mtime_ns + 2_000_000_000
    os.utime(configuration, ns=(future, future))
    with pytest.raises(DbtCompileRequired, match='predates vars.yml'):
        DbtProject(home).preview_query(raw, database='', path='models/model.sql', compiled_only=True)


def test_editor_synchronizes_the_linked_owner_only(tmp_path):
    home = project(tmp_path)
    primary = (home / 'dbt_project.yml').read_bytes()
    put(home, 'vars.yml', 'vars: {days: 1}')

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(140, 50)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), 'dbt_project.yml')
            # The opener must not flush a dirty non-owner just to open the form.
            original = app.editor.text
            app.editor.load_text(original + '\n# outstanding edit')
            app.action_dbt_vars()
            assert not isinstance(app.screen, DbtVarsScreen)
            assert (home / 'dbt_project.yml').read_bytes() == primary
            app.editor.load_text(original)
            app.open_dbt_file(str(home), 'vars.yml')
            app.action_dbt_vars()
            await pilot.pause()
            assert isinstance(app.screen, DbtVarsScreen)
            editor = app.screen.query_one('#dbt-project-vars', TextArea)
            assert yaml.safe_load(editor.text) == {'days': 1}
            editor.load_text('days: 4')
            # A linked draft can change after review; refuse rather than publishing over it.
            linked = app.editor.text
            app.editor.load_text('vars: {retained_draft: 2}')
            await app.screen.action_save()
            assert isinstance(app.screen, DbtVarsScreen) and editor.text == 'days: 4'
            assert (home / 'vars.yml').read_text() == linked
            app.editor.load_text(linked)
            await app.screen.action_save()
            await pilot.pause()
            assert not isinstance(app.screen, DbtVarsScreen)
            assert app.editor.text == (home / 'vars.yml').read_text()
            assert yaml.safe_load(app.editor.text) == {'vars': {'days': 4}}
            assert (home / 'dbt_project.yml').read_bytes() == primary
            assert app._dbt_file['revision'] == DbtFiles(home).read('vars.yml').revision

    asyncio.run(scenario())


def test_real_yaml_scalars_and_declaration_provenance(tmp_path):
    home = project(tmp_path, extra={'vars': {'same': 'project-value'}})
    put(home, 'models/a.yml', '''version: 2
models: []
notes:
  - "{{ var('dash-name') }} {{ var('same') }} {{ var('duplicate') }}"
  - >-
    {{ var("region.we'st", {"a": [1, 2], "b": var("fallback-name")}) }}
  - "{% if var('branch flag') %}yes{% endif %}"
  - '{{ "var(ignored)" }} {{ object.var("attribute") }} {{ env_var("SECRET") }}'
  - "{{ var('prefix' ~ field) }} {{ var(dynamic) }} {{ var('extra', 1, 2) }}"
  - "{# {{ var('commented') }} #}{% raw %}{{ var('raw') }}{% endraw %}"
  - "select var('sql_identifier'), other_col from t"
# {{ var('comment') }}
''')
    put(home, 'docs/settings.yaml', '''environments:
  - vars:
      'dash-name': DO_NOT_SUGGEST
      'quote: " / dash-': private
      duplicate: {vars: {not_a_name: ignored}}
      same: value
''')
    put(home, 'more/settings.yml', 'vars: {duplicate: value}')
    put(home, 'list.yaml', '''- "{{ var('list-root') }}"''')
    put(home, 'config/vars.yml', 'billing_cycle: monthly\nlookup: {us: east, eu: west}\n')
    put(home, 'models/m.sql', "select {{ var('sql_only') }} as should_not_be_a_variable")
    index = DbtIndex(DbtFiles(home), {}, include_artifact=False)
    assert index.properties_paths == ('models/a.yml',)
    assert index.variables == {
        'same': 'dbt_project.yml', 'dash-name': 'docs/settings.yaml', 'duplicate': 'docs/settings.yaml',
        'quote: " / dash-': 'docs/settings.yaml', "region.we'st": 'models/a.yml',
        'fallback-name': 'models/a.yml', 'branch flag': 'models/a.yml', 'list-root': 'list.yaml',
        'billing_cycle': 'config/vars.yml', 'lookup': 'config/vars.yml',
    }


def test_drafts_override_disk_without_crossing_project_policy(tmp_path):
    home = project(tmp_path, extra={'vars': {'old_project': 3}, 'target-path': 'build-output'})
    put(home, 'configs/one.yaml', 'vars: {old_disk: value}')
    put(home, '.gitignore', 'ignored/\n')
    put(home, 'configs/.gitignore', 'skip*.yaml\n')
    put(home, '.dbtignore', 'private/*.yaml\n')
    blocked = ['.cache/one.yml', 'target/one.yaml', 'dbt_packages/pkg/one.yml', 'node_modules/pkg/a.yml',
               'build-output/report.yaml', 'private/one.yaml', 'ignored/file.yml', 'configs/skip-me.yaml',
               'profiles.yml', 'configs/PROFILES.YAML', 'other/project.yml']
    put(home, 'other/dbt_project.yml', 'name: foreign_project')
    for path in blocked:
        put(home, path, 'vars: {disk_forbidden: secret}')
    drafts = {path: 'vars: {draft_forbidden: secret}' for path in [*blocked, '../outside.yaml']}
    drafts.update({'dbt_project.yml': 'name: draft_home\nvars: {draft_home: {from_project_draft: foo}}',
                   'configs/one.yaml': 'vars: {replacement: private}',
                   'configs/new.yml': '''note: "{{ var('unsaved-reference') }}"'''})
    index = DbtIndex(DbtFiles(home), drafts, include_artifact=False)
    assert index.variables == {'replacement': 'configs/one.yaml', 'unsaved-reference': 'configs/new.yml',
                               'from_project_draft': 'dbt_project.yml'}
    assert not (home / 'configs/new.yml').exists()


def test_symlinked_yaml_is_not_a_variable_source_even_with_a_draft(tmp_path):
    home = project(tmp_path)
    target = put(tmp_path, 'outside.yaml', 'vars: {outside: secret}')
    try:
        (home / 'linked.yaml').symlink_to(target)
    except OSError:
        pytest.skip('creating symlinks requires OS support')
    index = DbtIndex(DbtFiles(home), {'linked.yaml': 'vars: {draft_outside: secret}'}, include_artifact=False)
    assert not index.variables


def test_malformed_files_are_isolated_and_warnings_never_quote_yaml_values(tmp_path):
    home = project(tmp_path)
    put(home, 'dbt_project.yml', 'name: !!bool PRIVATE_ROOT_VALUE')
    put(home, 'broken.yaml', 'vars: {leaky: [PRIVATE_BROKEN_VALUE}')
    put(home, 'models/late.yml', 'vars: {working: PRIVATE_REAL_VALUE}')
    put(home, 'aliases.yaml', 'cycle: &a [*a]')
    index = DbtIndex(DbtFiles(home), {'broken-draft.yaml': 'text: \0PRIVATE_CONTROL'}, include_artifact=False)
    assert index.variables == {'working': 'models/late.yml'}
    assert all(any(path in warning for warning in index.warnings) for path in
               ('dbt_project.yml', 'aliases.yaml', 'broken.yaml', 'broken-draft.yaml'))
    assert 'PRIVATE' not in repr((index.variables, index.warnings))


def test_opened_new_yaml_and_unsaved_draft_refresh_cached_snapshot(tmp_path):
    home = project(tmp_path, extra={'vars': {'base': 1}})

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(140, 52)) as pilot:
            async def expect(*names):
                async with asyncio.timeout(5):
                    while (index := app.dbt_authoring._index) is None or set(index.variables) != set(names):
                        await pilot.pause(0.05)

            await open_home(app, pilot, home)
            await expect('base')
            put(home, 'settings/new.yaml', 'vars: {new_disk: 1}')
            app.open_dbt_file(str(home), 'settings/new.yaml')
            await expect('base', 'new_disk')
            draft = DbtDraft('settings/new-draft.yml', DbtFile('', ''), 'vars: {new_draft: 2}')
            app.open_dbt_file(str(home), draft.path, draft=draft)
            await expect('base', 'new_disk', 'new_draft')
            assert not (home / draft.path).exists()

    asyncio.run(scenario())
