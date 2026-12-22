"""Generic test definitions are suggestions, never model nodes or rendered templates."""

import pytest
import yaml
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea

from datapug_dbt.dbt_generic_tests import discover_generic_tests
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug_dbt.tui.yaml_sheet import YamlSheet
from datapug_dbt.yaml_form import YamlFormError
from datapug_dbt.yaml_test_cells import display_test, edit_test
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select
from tests.test_lineage_workspace import _card_label
from tests.test_native_tui import async_test

_CEO = """{% test exclude_ceo_not_null(model, column_name) %}
select * from {{ model }}
where {{ column_name }} is null and employee_id is distinct from {{ var('ceo_employee_id') }}
{% endtest %}"""
_EXCEPT = """{%- test not_null_except(
    model, column_name, exclude_column: string, exclude_value,
    report = false, settings = {'key': [1, 'a,b']}
) -%}
select * from {{ model }} where {{ column_name }} is null
and {{ exclude_column }} is distinct from {{ exclude_value }}
{%- endtest -%}"""
_MODEL = '{% test has_rows(model) %}select * from {{ model }} limit 0{% endtest %}'
_SCHEMA = ('version: 2\nmodels:\n- name: employees\n  columns:\n  - name: manager_id\n'
           '    tests: [not_null]  # preserve\n  - name: manager_email\n')
_PATH = 'models/employees.yml'


def _employees(tmp_path):
    root = project(tmp_path, extra={'vars': {'ceo_employee_id': 1001}})
    put(root, _PATH, _SCHEMA)
    put(root, 'models/employees.sql', 'select 1001 as employee_id, null as manager_id, null as manager_email')
    put(root, 'tests/generic/managers.sql', _CEO)
    put(root, 'macros/quality.sql', _MODEL + '\n' + _EXCEPT)
    put(root, 'dbt_packages/vendor-version/dbt_project.yml', 'name: vendor\n')
    put(root, 'dbt_packages/vendor-version/macros/quality.sql', _MODEL + '\n' + _EXCEPT)
    return root


def test_discovery_uses_draft_roots_ignores_and_only_complete_declarations(tmp_path):
    root = project(tmp_path)
    put(root, 'checks/generic/nested/one.sql', _CEO)
    put(root, 'checks/generic/bad.sql', '{% test unfinished(model, column_name) %}')
    put(root, 'checks/generic/ignored.sql', _MODEL.replace('has_rows', 'ignored'))
    put(root, 'checks/generic/child/dbt_project.yml', 'name: other')
    put(root, 'checks/generic/child/test.sql', _MODEL.replace('has_rows', 'nested'))
    put(root, 'checks/fixtures/not_a_test.sql', _MODEL.replace('has_rows', 'fixture'))
    put(root, 'checks/singular.sql', _MODEL.replace('has_rows', 'singular'))
    put(root, 'tests/generic/old_path.sql', _MODEL.replace('has_rows', 'old_path'))
    put(root, 'lib/replaced.sql', _MODEL.replace('has_rows', 'disk'))
    put(root, 'lib/hidden.sql', _MODEL.replace('has_rows', 'hidden'))
    put(root, 'lib/.gitignore', 'hidden.sql')
    put(root, 'lib/invalid.sql', '{% test bad(model, n=1, x) %}x{% endtest %}')
    put(root, 'lib/ordinary.sql', '{% macro helper(model) %}abc{% endmacro %}')
    put(root, 'lib/raw.sql', '{% raw %}' + _MODEL.replace('has_rows', 'fake') + '{% endraw %}')
    put(root, 'lib/comment.sql', '{# ' + _MODEL.replace('has_rows', 'comment') + ' #}')
    put(root, 'vendor/installed/dbt_project.yml', 'name: quality\ntest-paths: [assertions]\n')
    put(root, 'vendor/installed/assertions/generic/orders.sql', _MODEL)
    put(root, '.gitignore', 'vendor/\n')  # installed packages are separate projects
    drafts = {'dbt_project.yml': 'name: demo\ntest-paths: [checks]\nmacro-paths: [lib]\npackages-install-path: vendor',
              '.dbtignore': 'checks/generic/ignored.sql', 'lib/replaced.sql': _MODEL,
              'lib/new.sql': _EXCEPT, '../external.sql': _MODEL.replace('has_rows', 'external')}
    tests = discover_generic_tests(root, drafts)
    assert set(tests) == {'exclude_ceo_not_null', 'not_null_except', 'has_rows', 'quality.has_rows'}
    assert tests['not_null_except'].required == ('exclude_column', 'exclude_value')
    assert tests['not_null_except'].optional == ('report', 'settings')
    assert not tests['quality.has_rows'].applies_to(True)
    assert tests['exclude_ceo_not_null'].required == ()


def test_discovery_rejects_external_packages_and_conflicting_signatures(tmp_path):
    root = project(tmp_path, extra={'packages-install-path': '../vendor'})
    put(tmp_path, 'vendor/test/dbt_project.yml', 'name: unsafe')
    put(tmp_path, 'vendor/test/macros/test.sql', _MODEL)
    put(root, 'macros/first.sql', _CEO + _MODEL)
    put(root, 'macros/second.sql', _MODEL.replace('(model)', '(model, column_name)'))
    assert set(discover_generic_tests(root, {})) == {'exclude_ceo_not_null'}


def test_discovery_skips_linked_package_and_test_paths(tmp_path):
    root = project(tmp_path)
    source = put(tmp_path, 'external/macros/rules.sql', _MODEL)
    put(tmp_path, 'external/dbt_project.yml', 'name: external')
    put(root, 'macros/valid.sql', _CEO)
    (root / 'dbt_packages').mkdir()
    try:
        (root / 'dbt_packages/external').symlink_to(source.parents[1], target_is_directory=True)
        (root / 'macros/linked.sql').symlink_to(source)
    except OSError:
        pytest.skip('Creating symlinks is unavailable')
    assert set(discover_generic_tests(root, {})) == {'exclude_ceo_not_null'}


def test_details_validate_actual_arguments_and_preserve_legacy_entries(tmp_path):
    root = _employees(tmp_path)
    put(root, 'macros/extra.sql', '{% test keys(model, fields, column_name=none) %}x{% endtest %}')
    tests = discover_generic_tests(root, {})
    with pytest.raises(YamlFormError, match='exclude_value'):
        edit_test('not_null_except', 'exclude_column=employee_id; config.exclude_value=1', tests=tests)
    with pytest.raises(YamlFormError, match='column'):
        edit_test('has_rows', '', tests=tests)
    with pytest.raises(YamlFormError, match='model'):
        edit_test('exclude_ceo_not_null', '', tests=tests, column=False)
    with pytest.raises(YamlFormError):
        edit_test('keys', 'fields=foo; arguments.fields=bar', tests=tests)
    old = ('vendor.not_null_except', '{exclude_column: id, exclude_value: 10}')
    assert edit_test(*display_test(*old), old, tests=tests) == old
    assert yaml.safe_load(edit_test(old[0], 'exclude_value=11', old, tests=tests)[1]) == {
        'exclude_column': 'id', 'exclude_value': 11}
    for column in (True, False):
        pair = edit_test('keys', 'arguments.fields=manager_id, id', tests=tests, column=column)
        assert yaml.safe_load(pair[1]) == {'arguments': {'fields': ['manager_id', 'id']}}
    assert edit_test('other.manual', '', tests=tests) == ('other.manual', '')


def test_relationship_target_does_not_override_column_scope(tmp_path):
    root = project(tmp_path)
    put(root, 'macros/relationships.sql', '{% test relationships(model, column_name, to, field) %}x{% endtest %}')
    tests = discover_generic_tests(root, {})
    pair = edit_test('Relationships', 'employees.employee_id', tests=tests)
    assert display_test(*pair) == ('Relationships', 'employees.employee_id')
    with pytest.raises(YamlFormError, match='model-level'):
        edit_test('Relationships', 'employees.employee_id', tests=tests, column=False)


def _choices(app):
    return [option.id for option in app.query_one('#yaml-choices', OptionList).options]


@async_test
async def test_generic_picker_replaces_builtin_and_refreshes_while_sheet_stays_open(tmp_path, parquet_source):
    root = _employees(tmp_path)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(116, 36)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', _PATH))
        await pilot.press('alt+y', 'enter')
        await app.workers.wait_for_complete()
        assert _choices(app) == ['has_rows', 'vendor.has_rows']
        await pilot.press('escape', 'down', 'enter')
        await app.workers.wait_for_complete()
        assert 'Not null' in _choices(app) and 'exclude_ceo_not_null' in _choices(app)
        assert 'vendor.not_null_except' in _choices(app) and 'has_rows' not in _choices(app)
        await pilot.press(*'ceo', 'down', 'enter')
        assert app.editor.text == _SCHEMA.replace('[not_null]', '[exclude_ceo_not_null]')
        await pilot.press('ctrl+z')
        assert app.editor.text == _SCHEMA
        put(root, 'tests/generic/managers.sql', _CEO.replace('exclude_ceo_not_null', 'updated_rule'))
        sheet = app.query_one(YamlSheet)
        sheet.select_path(('models', 0, 'columns', 1))
        await pilot.press('enter')
        await app.workers.wait_for_complete()
        assert 'updated_rule' in _choices(app) and 'exclude_ceo_not_null' not in _choices(app)
        await pilot.press(*'vendor', 'down', 'enter')
        details = app.query_one('#yaml-value', TextArea)
        assert details.has_focus and 'exclude_value' in str(app.query_one('#yaml-arguments', Static).content)
        details.load_text('exclude_column=employee_id')
        await pilot.press('enter')
        assert app.editor.text == _SCHEMA and app.query_one('#yaml-error').display
        details.load_text('exclude_column=employee_id; arguments.exclude_value="{{ var(\'ceo_employee_id\') }}"; config.severity=warn')
        await pilot.press('enter')
        columns = yaml.safe_load(app.editor.text)['models'][0]['columns']
        assert columns[1]['data_tests'] == [{'vendor.not_null_except': {
            'arguments': {'exclude_column': 'employee_id', 'exclude_value': "{{ var('ceo_employee_id') }}"},
            'config': {'severity': 'warn'}}}]
        assert '# preserve' in app.editor.text and not app.session.history and not (root / 'target').exists()


@async_test
async def test_incomplete_project_arguments_cancel_entire_paste(tmp_path, parquet_source):
    root = _employees(tmp_path)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(95, 31)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', _PATH))
        await pilot.press('alt+y', 'down')
        await app.workers.wait_for_complete()
        app.copy_to_clipboard('exclude_ceo_not_null\t\nnot_null_except\texclude_column=employee_id')
        await pilot.press('ctrl+v')
        assert app.editor.text == _SCHEMA
        app.copy_to_clipboard('exclude_ceo_not_null\t\nnot_null_except\texclude_column=employee_id; exclude_value=1001')
        await pilot.press('ctrl+v')
        first, second = yaml.safe_load(app.editor.text)['models'][0]['columns']
        assert first['tests'] == ['exclude_ceo_not_null']
        assert second['data_tests'][0]['not_null_except']['arguments']['exclude_value'] == 1001


@async_test
async def test_column_dialog_requires_arguments_and_repreviews_before_writing(tmp_path, parquet_source):
    root = _employees(tmp_path)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(132, 44)) as pilot:
        await open_home(app, pilot, root)
        app.action_add_column_test('models/employees.sql', column='manager_email')
        await pilot.pause()
        await app.workers.wait_for_complete()
        dialog = app.screen
        selector = dialog.query_one('#dbt-coltest-type', Select)
        selector.value = 'vendor.not_null_except'
        await pilot.pause()
        apply = dialog.query_one('#dbt-coltest-apply', Button)
        await pilot.click('#dbt-coltest-preview')
        assert apply.disabled and 'exclude_value' in str(dialog.query_one('#dbt-message', Static).content)
        arg = dialog.query_one('#dbt-coltest-arg', Input)
        arg.value = 'exclude_column=employee_id; exclude_value=1'
        arg.focus()
        await pilot.press('enter')
        assert not apply.disabled, dialog.query_one('#dbt-message', Static).content
        assert (root / _PATH).read_text() == _SCHEMA
        arg.value = 'exclude_column=employee_id; exclude_value=1001'
        await pilot.pause()
        assert apply.disabled
        await pilot.press('enter')
        await pilot.click(apply)
        model = yaml.safe_load((root / _PATH).read_text())['models'][0]
        assert model['columns'][1]['data_tests'] == [{'vendor.not_null_except': {
            'arguments': {'exclude_column': 'employee_id', 'exclude_value': 1001}}}]
        assert not app.session.history and not (root / 'target').exists()


async def _employee_columns(app, pilot, root):
    await open_home(app, pilot, root)
    app.open_dbt_file(str(root), 'models/employees.sql')
    await pilot.press('alt+l')
    await feedback_ready(app, pilot)
    await pilot.press('c')
    return app.lineage.canvas


async def _click_visible_option(pilot, menu, label):
    for row in range(menu.scrollable_content_region.height):
        line = menu.render_line(row).text
        if label in line:
            assert await pilot.click(menu, offset=(menu.gutter.left + line.index(label), menu.gutter.top + row))
            return
    pytest.fail(f'{label} is not visible in the menu')


@pytest.mark.parametrize('choice', ['unique', 'valid_19'])
@async_test
async def test_lineage_column_menu_saves_only_on_hovered_column(tmp_path, parquet_source, choice):
    root = _employees(tmp_path)
    rules = [f'valid_{i:02}' for i in range(20)]
    put(root, 'tests/generic/checks.sql', '\n'.join(_CEO.replace('exclude_ceo_not_null', name) for name in rules))
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(95, 31)) as pilot:
        canvas = await _employee_columns(app, pilot, root)
        key, view = canvas.focused_key, canvas.view
        width = canvas.graph_layout.boxes[key].width
        assert _card_label(canvas, key, 'Add Test') is None
        assert await pilot.click(view, offset=_card_label(canvas, key, 'manager_id'))
        assert canvas.trace is not None and canvas.selected_column == 'manager_id'

        x, y = _card_label(canvas, key, 'manager_email')
        assert '⋮' not in view.render_line(y).text
        assert await pilot.hover(view, offset=(x, y))
        more = view.render_line(y).text.index('⋮', x)
        assert await pilot.click(view, offset=(more, y))
        menu = app.screen.query_one('#lineage-column-actions', OptionList)
        await _click_visible_option(pilot, menu, 'Add Test…')
        await app.workers.wait_for_complete()
        await pilot.pause()
        names = {word.removesuffix('…') for option in menu.options for word in str(option.prompt).split()}
        assert {'not_null', 'unique', 'accepted_values', 'relationships', 'exclude_ceo_not_null',
                'not_null_except', 'vendor.not_null_except', *rules} <= names
        assert not {'has_rows', 'vendor.has_rows'} & names
        assert menu.has_focus and app.screen.region.contains_region(menu.region) and menu.max_scroll_y > 0
        assert canvas.graph_layout.boxes[key].width == width
        if choice == rules[-1]:
            await pilot.press('end')
            assert menu.scroll_y > 0
        await _click_visible_option(pilot, menu, choice)
        await feedback_ready(app, pilot)
        assert view.has_focus and app.lineage.visible
        assert yaml.safe_load((root / _PATH).read_text())['models'][0]['columns'] == [
            {'name': 'manager_id', 'tests': ['not_null']}, {'name': 'manager_email', 'data_tests': [choice]}]
        assert not app.runs.records and not app.session.history and not (root / 'target').exists()


async def _keyboard_test_menu(app, pilot):
    await pilot.press('a', 'enter')
    await app.workers.wait_for_complete()
    await pilot.pause()
    return app.screen.query_one('#lineage-column-actions', OptionList)


@async_test
async def test_lineage_column_menu_refuses_yaml_changed_after_open(tmp_path, parquet_source):
    root = _employees(tmp_path)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(132, 44)) as pilot:
        await _employee_columns(app, pilot, root)
        menu = await _keyboard_test_menu(app, pilot)
        external = _SCHEMA + '    description: Added in another editor\n'
        schema = put(root, _PATH, external)
        await _click_visible_option(pilot, menu, 'unique')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert schema.read_text() == external
        assert not app.runs.records and not app.session.history


@async_test
async def test_lineage_accepted_values_previews_and_saves_quoted_csv(tmp_path, parquet_source):
    root = _employees(tmp_path)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(132, 44)) as pilot:
        await _employee_columns(app, pilot, root)
        await pilot.press('down')
        menu = await _keyboard_test_menu(app, pilot)
        await _click_visible_option(pilot, menu, 'accepted_values')
        arg = app.screen.query_one('#dbt-coltest-arg', Input)
        apply = app.screen.query_one('#dbt-coltest-apply', Button)
        arg.value = 'pending, "this, value'
        await pilot.press('enter')
        assert apply.disabled
        arg.value = 'pending, "this, value", "say ""hi""", 1, true'
        await pilot.press('enter')
        assert not apply.disabled, app.screen.query_one('#dbt-message', Static).content
        assert (root / _PATH).read_text() == _SCHEMA
        await pilot.click(apply)
        column = yaml.safe_load((root / _PATH).read_text())['models'][0]['columns'][1]
        assert column['data_tests'] == [{'accepted_values': {
            'values': ['pending', 'this, value', 'say "hi"', '1', 'true']}}]


@pytest.mark.parametrize('kind', ['accepted_values', 'vendor.not_null_except'])
@async_test
async def test_lineage_keyboard_column_menu_prefills_required_details(tmp_path, parquet_source, kind):
    root = _employees(tmp_path)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(132, 44)) as pilot:
        canvas = await _employee_columns(app, pilot, root)
        await pilot.press('down')
        _, row = _card_label(canvas, canvas.focused_key, 'manager_email')
        assert '⋮' in canvas.view.render_line(row).text
        menu = await _keyboard_test_menu(app, pilot)
        await pilot.press('escape')
        assert menu.has_focus and 'Add Test…' in str(menu.highlighted_option.prompt)
        await pilot.press('escape')
        assert canvas.view.has_focus and canvas.selected_column == 'manager_email'
        menu = await _keyboard_test_menu(app, pilot)
        index = next(i for i, option in enumerate(menu.options) if kind in str(option.prompt))
        await pilot.press('home', *(['down'] * index), 'enter')
        await app.workers.wait_for_complete()
        assert app.screen.query_one('#dbt-coltest-column', Input).value == 'manager_email'
        assert app.screen.query_one('#dbt-coltest-type', Select).value == kind
        assert app.screen.query_one('#dbt-coltest-arg', Input).has_focus
        assert app.screen.query_one('#dbt-coltest-apply', Button).disabled
        await pilot.press('escape')
        assert canvas.view.has_focus and (root / _PATH).read_text() == _SCHEMA
        assert not app.runs.records and not app.session.history
