"""Boundary and real dbt discovery tests for created singular and fixture-based tests."""
import asyncio
from pathlib import Path

import pytest
import yaml
from textual.widgets import Button, OptionList

from datapug.ai.dbt_artifact import artifact_attachment, check_artifact_references
from datapug.dbt import DbtError
from datapug.dbt_create import ArtifactFolder, create_project_file, singular_test_destination
from datapug.dbt_files import DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.dbt_profiles import DbtTargetSettings, postgres_profile_output
from datapug.dbt_run import prepare_dbt_run
from datapug.dbt_unit_tests import render_unit_test, unit_test_anchor, unit_test_at_cursor, unit_test_path, unit_test_selector
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtRunScreen
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_dbt_postgres_workflow import developer_database
from tests.test_dbt_workspace import open_home, select
from tests.test_native_tui import async_test


@pytest.mark.parametrize('reserved', ['generic', 'fixtures'])
def test_test_paths_are_classified_at_the_final_destination(tmp_path, reserved):
    root = project(tmp_path, extra={'test-paths': ['project/checks', 'more']})
    files = DbtFiles(root)
    for folder, name in [('more', f'{reserved}/bad'), (f'project/checks/{reserved}/nested', 'bad')]:
        with pytest.raises(DbtError, match='does not discover'):
            create_project_file(files, name, 'select 1', model=False, folder=ArtifactFolder('test', Path(folder)))
    for supplied in (f'{reserved}/bad', f'more/{reserved}/nested/bad.sql'):
        with pytest.raises(DbtError, match='does not discover'):
            singular_test_destination(files, supplied)
    path = singular_test_destination(files, f'legitimate/{reserved}/ok.sql')
    assert path == f'project/checks/legitimate/{reserved}/ok.sql'
    assert not (root / 'more').exists() and not (root / 'project/checks').exists()


def test_attachment_uses_drafts_scopes_and_rejects_wrong_model(tmp_path):
    root = project(tmp_path)
    put(root, 'models/orders.sql', 'select 1 as id')
    put(root, 'models/one/ambiguous.sql', 'select 1')
    put(root, 'models/two/ambiguous.sql', 'select 2')
    props = 'models/sources.yml'
    put(root, props, 'sources: [{name: landing, tables: [{name: incoming, columns: [{name: old}]}]}]')
    project_files = DbtFiles(root)
    index = DbtIndex(project_files, {props: 'sources: [{name: landing, tables: [{name: incoming, columns: [{name: new_id, data_type: integer}]}]}]'})
    target = index.resolve('source', ('landing', 'incoming'), {})
    attachment = artifact_attachment(index, target.key, share_columns=True)
    assert attachment.unique_id == 'source.demo.landing.incoming' and attachment.columns == (('new_id', 'integer'),)
    assert artifact_attachment(index, target.key, share_columns=False).columns == ()
    assert artifact_attachment(DbtIndex(project_files, {}), target.key, share_columns=True) != attachment
    model = index.resolve('ref', ('orders',), {})
    assert artifact_attachment(index, model.key, share_columns=True).call == "ref('demo', 'orders')"
    check_artifact_references(index, '{{ ' + attachment.call + ' }}', target.key)
    for name in ('absent', 'ambiguous'):
        with pytest.raises(DbtError, match='Line 2: missing or ambiguous'):
            check_artifact_references(index, "select *\nfrom {{ ref('" + name + "') }}", target.key)
    with pytest.raises(DbtError, match='does not reference'):
        check_artifact_references(index, "select * from {{ ref('orders') }}", target.key)


@pytest.mark.parametrize('given', [
    [{'input': "ref(var('x'))", 'rows': []}], [{'input': "ref('x')", 'rows': ['not a row']}],
    [{'input': "ref('x')", 'rows': []}, {'input': 'ref("x")', 'rows': []}],
    [{'input': "7 }} {{ ref('x')", 'rows': []}],
])
def test_fixture_form_rejects_invalid_inputs(given):
    with pytest.raises(DbtError):
        render_unit_test('model', 'example', given, {'rows': []})


def test_named_yaml_navigation_is_model_specific_and_unambiguous():
    text = '''version: 2
unit_tests:
  - name: same
    model: first
    given: []
    expect: {rows: []}
  - model: second
    name: same
    given: []
    expect: {rows: []}
'''
    node = yaml.compose(text)
    assert unit_test_anchor(node, 'first', 'same') == 2
    assert unit_test_anchor(node, 'second', 'same') == 7
    assert unit_test_at_cursor(text, 'models/tests.yml', 6).row == 7
    with pytest.raises(DbtError, match='cursor'):
        unit_test_at_cursor(text, 'models/tests.yml', 0)
    assert unit_test_anchor(yaml.compose(text.replace('second', 'first')), 'first', 'same') is None


def fixture_project(tmp_path, output, profiles):
    root = project(tmp_path, model_path='warehouse/core', extra={'profile': 'demo', 'version': '1.0.0',
                                                                'config-version': 2, 'test-paths': ['checks/sql']})
    put(profiles, 'profiles.yml', yaml.safe_dump({'demo': {'target': 'dev', 'outputs': {'dev': output}}}))
    put(root, 'warehouse/core/orders.sql', 'select -1 as id')
    put(root, 'warehouse/core/report.sql', "select id from {{ ref('orders') }}")
    put(root, 'warehouse/core/other.sql', "select id from {{ ref('orders') }}")
    files = DbtFiles(root)
    sql = "select * from {{ ref('report') }} where id < 0"
    create_project_file(files, 'checks/nonnegative', sql, model=False, folder=ArtifactFolder('test', Path('checks/sql')))
    given = [{'input': "ref('orders')", 'rows': [{'id': 7}]}]
    for model in ('report', 'other'):
        path = unit_test_path(f'warehouse/core/{model}.sql', 'copies')
        body = render_unit_test(model, 'copies', given, {'rows': [{'id': 8}]})
        create_project_file(files, path, body, model=False)
    path = unit_test_path('warehouse/core/report.sql', 'copies')
    entry = unit_test_at_cursor(files.read(path).text, path, 2)
    selector = unit_test_selector('demo', path, entry)
    settings = DbtTargetSettings(str(profiles / 'profiles.yml'))
    def plan(command, select, exclude=''):
        return prepare_dbt_run(str(root), '', '', settings, command, select=select, exclude=exclude)
    return plan, selector, path, entry


def test_real_dbt_ls_discovers_both_created_test_kinds(tmp_path):
    plan, selector, _, _ = fixture_project(tmp_path, {'type': 'postgres', 'host': '127.0.0.1', 'port': 9, 'user': 'dev',
                                                      'password': 'local', 'dbname': 'offline', 'schema': 'dev', 'threads': 1},
                                          tmp_path / 'profiles')
    run = plan('test', selector + ' path:checks/sql/checks/nonnegative.sql')
    nodes, count = asyncio.run(run.list_nodes())
    assert count == 2 and set(nodes) == {'unit_test.demo.report.copies', 'test.demo.nonnegative'}
    assert not run.artifact_dir.exists()


@pytest.mark.postgres
@async_test
async def test_real_dbt_build_rejects_invalid_row_and_single_unit_test_jumps_to_yaml(tmp_path, developer_database):
    source, _, profiles = developer_database
    plan, _, path, entry = fixture_project(tmp_path, postgres_profile_output('demo'), profiles)
    build = await plan('build', 'package:demo', exclude='test_type:unit').execute()
    assert build.exit_code == 1
    assert any(n.unique_id == 'test.demo.nonnegative' and n.status == 'fail' for n in build.nodes)
    session = Session({source.id: source}, data_dir=tmp_path / 'workspace')
    app = DataPugApp(session)
    async with app.run_test(size=(130, 50)) as pilot:
        tree = await open_home(app, pilot, tmp_path / 'project')
        await select(tree, pilot, ('file', path))
        app.editor.move_cursor((entry.row + 1, 0))
        await select(tree, pilot, ('action', 'run-unit-test'))
        review = app.screen
        preview = review.query_one('#unit-preview', Button)
        async with asyncio.timeout(5):
            while not preview.is_on_screen or preview.region.width == 0 or review.region.width == 0:
                await pilot.pause(.02)
        assert preview.has_focus and review.get_widget_at(*preview.region.offset)[0] is preview
        assert app.screen.query_one('#unit-run', Button).disabled
        assert await pilot.click('#unit-preview')
        await app.workers.wait_for_complete()
        assert not app.screen.query_one('#unit-run', Button).disabled
        run_button = review.query_one('#unit-run', Button)
        assert run_button.has_focus and review.get_widget_at(*run_button.region.offset)[0] is run_button
        assert await pilot.click('#unit-run')
        async with asyncio.timeout(60):
            while not isinstance(app.screen, DbtRunScreen) or app.screen._selection is None:
                await pilot.pause(.05)
        result = app.screen._selection.result
        assert result is not None and result.exit_code == 1, app.screen._selection.message
        assert [(n.unique_id, n.status, n.path, n.row) for n in result.nodes] == [
            ('unit_test.demo.report.copies', 'fail', path, entry.row)]
        app.screen.query_one('#dbt-run-nodes', OptionList).focus()
        await pilot.press('enter')
        assert app._dbt_file['path'] == path and app.editor.cursor_location[0] == entry.row
