"""End-to-end spreadsheet operations on real linked drafts."""
import yaml
from textual import events
from textual.widgets import Input, OptionList, TextArea

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.yaml_sheet import YamlSheet
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select
from tests.test_native_tui import async_test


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
