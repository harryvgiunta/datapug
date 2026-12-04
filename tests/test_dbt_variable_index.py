"""Project-owned YAML supplies names and paths, never evaluated variable values."""
import asyncio

import pytest

from pugtui.dbt_edits import DbtDraft
from pugtui.dbt_files import DbtFile, DbtFiles
from pugtui.dbt_index import DbtIndex
from pugtui.tui.app import PugTUIApp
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
    assert index.variables == dict.fromkeys(('account-region', 'package Flag', 'day-offset', 'local-limit',
                                             'stage', 'opaque', 'from-hook'), 'dbt_project.yml')
    with pytest.raises(TypeError):
        index.variables['account-region'] = 'PRIVATE_TOKEN'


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
        app = PugTUIApp(workspace(tmp_path))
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
