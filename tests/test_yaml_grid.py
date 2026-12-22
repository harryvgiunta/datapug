"""End-to-end spreadsheet operations on real linked drafts."""
import asyncio

import yaml
from textual import events
from textual.widgets import Input, OptionList, TextArea

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug_dbt.tui.yaml_form import YamlForm
from datapug_dbt.tui.yaml_sheet import YamlSheet
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select
from tests.test_native_tui import async_test


async def _wait_for_save(pilot, file, before):
    # Row completion and workspace autosave run on separate idle timers.
    async with asyncio.timeout(5):
        while file.read_text() == before:
            await pilot.pause(.02)


@async_test
async def test_project_settings_edit_at_cell_and_jump_to_model_tests(tmp_path, parquet_source):
    root = project(tmp_path, extra={'models': {'demo': {'marts': {'+materialized': 'table'}}}})
    put(root, 'models/orders.sql', 'select 1 as id')
    put(root, 'models/orders.yml', 'models: [{name: orders, columns: [{name: id}]}]')
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(124, 37)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', 'dbt_project.yml'))
        before = app.editor.text
        await pilot.press('alt+y')
        sheet = app.query_one(YamlSheet)
        setting = ('models', 'demo', 'marts', '+materialized')
        sheet.select_path(setting)
        await pilot.pause()
        assert sheet.current_field == setting
        assert [str(v) for v in sheet.get_row_at(sheet.cursor_row)] == ['Models / demo / marts', 'Materialization', 'table']
        await pilot.press('f2')
        cell = sheet.cell_box(sheet.cursor_coordinate)
        value = app.query_one('#yaml-value', TextArea)
        assert value.has_focus and value.region.y == cell.y and value.region.x == cell.x
        await pilot.press('escape', 'v', 'i', 'e', 'w', 'enter')
        assert yaml.safe_load(app.editor.text)['models']['demo']['marts']['+materialized'] == 'view'
        await pilot.press('ctrl+z')
        assert sheet.has_focus and app.editor.text == before
        await pilot.press('ctrl+y')
        assert yaml.safe_load(app.editor.text)['models']['demo']['marts']['+materialized'] == 'view'
        await pilot.press('alt+t')
        assert app.screen.query_one('#dbt-models', OptionList).has_focus
        await pilot.press('enter', 'down', 'enter')
        assert sheet.tests and sheet.current_field == ('models', 0, 'columns', 0)
        assert app.query_one('#yaml-key', Input).has_focus
        assert app.query_one('#yaml-choices', OptionList).is_on_screen
        await pilot.press('down', 'enter')
        assert yaml.safe_load(app.editor.text)['models'][0]['columns'][0]['data_tests'] == ['not_null']
        assert not app.session.history and not (root / 'target').exists()


@async_test
async def test_spreadsheet_paste_rejects_partial_changes_and_undo_restores_block(tmp_path, parquet_source):
    root = project(tmp_path)
    path = 'models/orders.yml'
    before = 'models:\n- name: orders\n  columns:\n  - name: id  # keep\n  - name: status\n'
    put(root, path, before)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(101, 36)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', path))
        await pilot.press('alt+y', 'down')
        sheet = app.query_one(YamlSheet)
        sheet.post_message(events.Paste('Unique\t\r\nRelationships\tmissing_field\r\n'))
        await pilot.pause()
        assert app.editor.text == before
        sheet.post_message(events.Paste('Unique\t\r\nAccepted values\tpaid, void\r\n'))
        await pilot.pause()
        first, second = yaml.safe_load(app.editor.text)['models'][0]['columns']
        assert first['data_tests'] == ['unique'] and '# keep' in app.editor.text
        assert second['data_tests'] == [{'accepted_values': {'arguments': {'values': ['paid', 'void']}}}]
        await pilot.press('ctrl+c')
        assert app.clipboard == 'Unique'
        await pilot.press('ctrl+z')
        assert app.editor.text == before and sheet.has_focus
        await pilot.press('ctrl+v')
        assert yaml.safe_load(app.editor.text)['models'][0]['columns'][0]['data_tests'] == ['unique']
        assert not app.session.history


@async_test
async def test_blank_rows_suggest_targets_and_commit_one_complete_test(tmp_path, parquet_source):
    root = project(tmp_path)
    path = 'models/orders.yml'
    before = ('# keep\nmodels:\n- name: users\n  columns: [{name: user_id}]\n- name: orders\n'
              '  columns: [{name: status, tests: [unique]}]  # legacy\n')
    file = put(root, path, before)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(140, 46)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', path))
        await pilot.press('alt+y')
        form = app.query_one(YamlForm)
        sheet = form.sheet
        assert sheet.row_count >= sheet.scrollable_content_region.height - 1
        sheet.move_cursor(row=4, column=0)
        await pilot.press('delete', 'o', 'r')
        choices = app.query_one('#yaml-choices', OptionList)
        assert not app.query_one('#yaml-removal').display
        assert [option.id for option in choices.options] == ['orders']
        await pilot.press('down', 'enter')
        assert app.query_one('#yaml-column', Input).has_focus
        assert [option.id for option in choices.options] == ['status']
        await pilot.press('down', 'enter', *'acce')
        assert [option.id for option in choices.options] == ['Accepted values']
        await pilot.press('down', 'enter')
        details = app.query_one('#yaml-value', TextArea)
        assert details.has_focus and form.dirty
        assert [str(cell) for cell in sheet.get_row_at(4)] == ['orders', 'status', 'Accepted values', '']
        await pilot.press(*'paid,', 'enter')
        assert details.has_focus and app.query_one('#yaml-error').display
        assert file.read_text() == app.editor.text == before
        await pilot.press(*'void', 'enter')
        await _wait_for_save(pilot, file, before)
        assert sheet.has_focus and not form.dirty
        assert sheet.test_path == ('models', 1, 'columns', 0, 'tests', 1)
        expected = yaml.safe_load(before)
        expected['models'][1]['columns'][0]['tests'].append({'accepted_values': {'arguments': {'values': ['paid', 'void']}}})
        assert yaml.safe_load(file.read_text()) == expected
        assert file.read_text() == app.editor.text and '# legacy' in app.editor.text
        await pilot.press('ctrl+z')
        assert app.editor.text == before


@async_test
async def test_new_column_and_free_text_wait_for_idle_then_save_together(tmp_path, parquet_source):
    root = project(tmp_path)
    path = 'models/orders.yml'
    before = 'models: [{name: orders, description: "keep"}]\n'
    file = put(root, path, before)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(120, 40)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', path))
        await pilot.press('alt+y', 'down', 'left', *'new_col', 'tab')
        form = app.query_one(YamlForm)
        form._ROW_IDLE = 0.5
        await pilot.press(*'not_n')  # Valid identifier, but still a prefix of a built-in.
        await pilot.pause(form._ROW_IDLE + app._WORKSPACE_SAVE_INTERVAL + 0.1)
        assert app.editor.text == file.read_text() == before and form.dirty
        key = app.query_one('#yaml-key', Input)
        key.value = 'vendor.free_text'
        await pilot.press('tab')
        details = app.query_one('#yaml-value', TextArea)
        details.load_text('arguments.limit=')
        await pilot.pause(form._ROW_IDLE + app._WORKSPACE_SAVE_INTERVAL + 0.1)
        assert app.editor.text == file.read_text() == before and details.has_focus
        details.load_text('arguments.limit=17; config.severity=warn')
        await _wait_for_save(pilot, file, before)
        assert form.sheet.has_focus and not form.dirty
        assert file.read_text() == app.editor.text
        model, = yaml.safe_load(file.read_text())['models']
        assert model == {'name': 'orders', 'description': 'keep', 'columns': [{'name': 'new_col', 'data_tests': [
            {'vendor.free_text': {'arguments': {'limit': 17}, 'config': {'severity': 'warn'}}}]}]}
        await pilot.press('ctrl+z')
        assert app.editor.text == before
        await pilot.press('ctrl+y')
        assert yaml.safe_load(app.editor.text)['models'] == [model]
        assert not app.session.history and not (root / 'target').exists()


@async_test
async def test_unfinished_row_guards_navigation_and_cancel_revokes_idle_save(tmp_path, parquet_source):
    root = project(tmp_path)
    before = 'models: [{name: orders, columns: [{name: id}]}]\n'
    first = put(root, 'models/first.yml', before)
    second = put(root, 'models/second.yml', before)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(120, 40)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', 'models/first.yml'))
        page = app._document_identity
        await pilot.press('alt+y', 'down', 'down', 'left', *'id', 'tab', *'relationships', 'enter')
        form = app.query_one(YamlForm)
        details = app.query_one('#yaml-value', TextArea)
        details.load_text('users.')
        app.open_dbt_file(str(root), 'models/second.yml')
        await pilot.pause()
        assert app._document_identity == page and form.dirty and details.text == 'users.'
        assert app.editor.text == before and details.has_focus
        form._ROW_IDLE = 0.8
        details.load_text('users.id')
        await pilot.pause()
        await pilot.press('escape')
        app.open_dbt_file(str(root), 'models/second.yml')
        await pilot.press('alt+y')
        await pilot.pause(form._ROW_IDLE + app._WORKSPACE_SAVE_INTERVAL + 0.1)
        assert app._document_identity != page and form.sheet.has_focus and not form.dirty
        assert first.read_text() == second.read_text() == app.editor.text == before
        await pilot.press('down', 'down', *'has_rows', 'alt+y')
        assert app.editor.has_focus and yaml.safe_load(app.editor.text)['models'][0]['data_tests'] == ['has_rows']
        await _wait_for_save(pilot, second, before)
        assert second.read_text() == app.editor.text and first.read_text() == before


@async_test
async def test_new_row_paste_is_atomic_including_required_project_arguments(tmp_path, parquet_source):
    root = project(tmp_path)
    path = 'models/orders.yml'
    before = 'models: [{name: orders}]\n'
    put(root, path, before)
    put(root, 'macros/rules.sql', '{% test within(model, column_name, maximum) %}x{% endtest %}')
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'state'))
    async with app.run_test(size=(120, 40)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', path))
        await pilot.press('alt+y', 'down', 'left', 'left')
        await app.workers.wait_for_complete()
        sheet = app.query_one(YamlSheet)
        block = 'orders\ttotal\tUnique\t\norders\ttotal\twithin\t'
        sheet.post_message(events.Paste(block))
        await pilot.pause()
        assert app.editor.text == before
        sheet.post_message(events.Paste(block + 'maximum=42'))
        await pilot.pause()
        column, = yaml.safe_load(app.editor.text)['models'][0]['columns']
        assert column == {'name': 'total', 'data_tests': ['unique', {'within': {'arguments': {'maximum': 42}}}]}
        await pilot.press('ctrl+z')
        assert app.editor.text == before
