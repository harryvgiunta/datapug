import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing

import pytest

from datapug_dbt import dbt_run
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_profiles import DbtTargetSettings


@pytest.fixture
def project(tmp_path):
    (tmp_path / 'dbt_project.yml').write_text("name: demo\nversion: '1.0.0'\nconfig-version: 2\nprofile: demo\n")
    profile = {'type': 'postgres', 'threads': 1, 'host': '127.0.0.1', 'port': 9,
               'user': 'unused', 'password': 'unused', 'dbname': 'unused', 'schema': 'analytics'}
    (tmp_path / 'profiles.yml').write_text(json.dumps({'demo': {'target': 'dev', 'outputs': {'dev': profile}}}))
    (tmp_path / 'models').mkdir()
    for name in ('alpha', 'bravo', 'other'):
        (tmp_path / 'models' / f'{name}.sql').write_text(f"select '{name}' as name\n")
    return tmp_path, DbtTargetSettings(str(tmp_path / 'profiles.yml'))


@pytest.mark.skipif(os.name != 'nt', reason='Click expands filesystem globs for Windows console launchers')
def test_environment_runtime_keeps_dbt_wildcards_literal(project, monkeypatch):
    root, settings = project
    (root / 'alpha-not-a-model.txt').touch()
    monkeypatch.setenv('DBT_INTROSPECT', 'false')
    monkeypatch.setenv('DBT_POPULATE_CACHE', 'false')
    plan = dbt_run.prepare_chat_dbt_run(str(root), settings, 'compile', scope='selection',
                                        selection='alpha*', runtime_path=sys.prefix)
    result = asyncio.run(plan.execute())
    assert result.exit_code == 0, result.message
    assert [row.unique_id for row in result.nodes] == ['model.demo.alpha'], result.message


def test_group_compile_reports_only_selected_models(project, monkeypatch):
    root, settings = project
    monkeypatch.setenv('DBT_INTROSPECT', 'false')
    monkeypatch.setenv('DBT_POPULATE_CACHE', 'false')
    plan = dbt_run.prepare_chat_dbt_run(str(root), settings, 'compile', scope='selection', selection='alpha bravo')
    result = asyncio.run(plan.execute())
    assert result.exit_code == 0, result.message
    assert {row.unique_id for row in result.nodes} == {'model.demo.alpha', 'model.demo.bravo'}, result.message
    assert result.artifact_revision and not result.compiled_sql


def test_current_python_compile_uses_node_report_not_sql(project):
    root, settings = project
    path = 'models/score.py'
    (root / path).write_text('def model(dbt, session):\n    return dbt.ref("alpha")\n')
    run = dbt_run.prepare_chat_dbt_run(str(root), settings, 'compile', scope='current', current_path=path)
    assert run.verb == 'compile' and run.args[run.args.index('--select') + 1:] == ('package:demo,path:models/score.py',)
    with pytest.raises(DbtError, match='only for SQL models'):
        dbt_run.prepare_dbt_run(str(root), path, run.source_revision, settings, 'compile')


@pytest.mark.parametrize('command', ['run', 'build', 'compile', 'test'])
@pytest.mark.parametrize('scope,options,expected', [
    ('current', {'current_path': 'models/alpha.sql'}, ('package:demo,path:models/alpha.sql',)),
    ('selection', {'selection': 'alpha'}, ('alpha',)),
    ('selection', {'selection': '+tag:daily  bravo+'}, ('+tag:daily', 'bravo+')),
    ('project', {}, ('fqn:*',)),
])
def test_model_actions_bind_exact_arguments(project, scope, options, expected, command):
    root, settings = project
    plan = dbt_run.prepare_chat_dbt_run(str(root), settings, command, scope=scope, **options)
    assert plan.args[plan.args.index('--select') + 1:] == expected
    assert plan.args[plan.args.index('--project-dir') - 1:plan.args.index('--project-dir') + 2] == (
        command, '--project-dir', str(root))
    assert plan.target.name == 'dev' and plan.target.profiles_dir == root


@pytest.mark.parametrize('command,scope,options', [
    ('build', '', {}), ('run', 'all', {}), ('compile', 'selection', {'selection': '  '}),
    ('test', 'current', {}), ('compile', 'selection', {'selection': 'alpha --target prod'}),
    ('run', 'selection', {'selection': '-s'}), ('test', 'selection', {'selection': 'alpha;echo'}),
    ('build', 'project', {'selection': 'alpha'}), ('run', 'project', {'current_path': 'models/alpha.sql'}),
    ('debug', 'selection', {'selection': 'alpha'}), ('debug', 'current', {'current_path': 'models/alpha.sql'}),
    ('run', 'current', {'current_path': 'dbt_project.yml'}), ('run', 'current', {'current_path': '../other.sql'}),
    ('run', 'current', {'current_path': 'models/alpha.sql', 'selection': 'alpha'}),
    ('deps', 'project', {}), ('run --full-refresh', 'project', {}),
])
def test_invalid_actions_do_not_create_a_plan(project, command, scope, options):
    root, settings = project
    with pytest.raises(DbtError):
        dbt_run.prepare_chat_dbt_run(str(root), settings, command, scope=scope, **options)


def test_debug_binds_target_without_selecting_models(project):
    root, settings = project
    plan = dbt_run.prepare_chat_dbt_run(str(root), settings, 'debug', scope='project')
    assert plan.verb == 'debug' and plan.args[plan.args.index('--target') + 1] == 'dev'
    assert '--select' not in plan.args and '--selector' not in plan.args
    (root / 'profiles.yml').unlink()
    with pytest.raises(DbtError):
        dbt_run.prepare_chat_dbt_run(str(root), settings, 'debug', scope='project')


@pytest.mark.parametrize('scope,options', [('current', {'current_path': 'models/alpha.sql'}),
                                           ('selection', {'selection': 'alpha bravo'}), ('project', {})])
def test_saved_input_change_prevents_launch(project, scope, options):
    root, settings = project
    run = dbt_run.prepare_chat_dbt_run(str(root), settings, 'build', scope=scope, **options)
    (root / 'models/alpha.sql').write_text('select 42 as answer')
    with pytest.raises(DbtError, match='changed'):
        asyncio.run(run.execute())
    assert not run.artifact_dir.exists() and not run.log_dir.exists()


@pytest.mark.skipif(os.getenv('DATAPUG_TEST_SQLITE_DBT') != '1', reason='Requires the cached pinned SQLite uv tool')
def test_explicit_project_build_ignores_narrow_default_selector(project, monkeypatch):
    root, settings = project
    monkeypatch.setenv('UV_OFFLINE', '1')
    profile = {'type': 'sqlite', 'threads': 1, 'database': 'main', 'schema': 'main',
               'schemas_and_paths': {'main': str(root / 'test.db')}, 'schema_directory': str(root)}
    (root / 'profiles.yml').write_text(json.dumps({'demo': {'target': 'dev', 'outputs': {'dev': profile}}}))
    (root / 'selectors.yml').write_text('selectors:\n- name: limited\n  definition: alpha\n  default: true\n')
    plan = dbt_run.prepare_chat_dbt_run(str(root), settings, 'build', scope='project')
    result = asyncio.run(plan.execute())
    assert result.exit_code == 0, result.message
    assert {row.unique_id for row in result.nodes} == {'model.demo.alpha', 'model.demo.bravo', 'model.demo.other'}
    with closing(sqlite3.connect(root / 'test.db')) as connection:
        assert connection.execute('select alpha.name, bravo.name, other.name from alpha, bravo, other').fetchone() == (
            'alpha', 'bravo', 'other')
