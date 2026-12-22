"""Drive the live Document Project screen while its real planner is still working."""
import asyncio
from threading import Event

import pytest
import yaml
from textual.widgets import Button, Static, TextArea, Tree

from datapug_dbt.tui import dbt_maintenance as maintenance
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, workspace
from tests.test_native_tui import async_test


class _Gate:
    def __init__(self):
        self.entered, self.release = Event(), Event()

    def pause_once(self):
        if not self.entered.is_set():
            self.entered.set()
            if not self.release.wait(10):
                raise RuntimeError('Test did not release the documentation worker')

    async def reached(self):
        assert await asyncio.to_thread(self.entered.wait, 5)


def _viewport(tree):
    return '\n'.join(tree.render_line(y).text.rstrip() for y in range(tree.content_size.height))


async def _until_visible(pilot, tree, text):
    async with asyncio.timeout(3):
        while text not in _viewport(tree):
            await pilot.pause(.02)


@async_test
async def test_document_action_populates_manifest_with_live_scheduler(tmp_path):
    root = project(tmp_path)
    put(root, 'models/report.sql', 'select 1 as calculated_value')
    app = DataPugApp(workspace(tmp_path))

    async def open_document(pilot):
        explorer = await open_home(app, pilot, root)
        await select(explorer, pilot, ('action', 'document-project'))
        await app.workers.wait_for_complete()
        await pilot.pause()
        form = app.screen
        assert 'report' in _viewport(form.query_one('#maintenance-manifest', Tree))
        assert not form.query_one('#maintenance-apply', Button).disabled
        assert not (root / 'models/report.yml').exists()
        app.exit()

    # run_test doesn't install the eager task factory used by the terminal app.
    await app.run_async(headless=True, size=(110, 36), auto_pilot=open_document)


@async_test
async def test_live_manifest_stays_interactive_and_previews_both_kinds(tmp_path, parquet_source, monkeypatch):
    root = project(tmp_path)
    original = '''version: 2
sources:
  - name: local
    schema: main
    tables:
      - name: input
        identifier: data
        columns:
          - {name: id, description: Keep me}
          - {name: obsolete, description: Retired}
'''
    props = put(root, 'models/sources.yml', original)
    put(root, 'models/report.sql', "select id, 1 as calculated_value from {{ source('local', 'input') }}")
    output = root / 'models/report.yml'
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))
    reading, pending, checked = _Gate(), _Gate(), _Gate()
    read_schema, build = maintenance.current_doc_schema, maintenance.build_maintenance_plan

    def paused_schema(*args):
        reading.pause_once()
        return read_schema(*args)

    def paused_plan(*args, progress, **kwargs):
        def forward(event):
            progress(event)
            for row in event.tables:
                if row.kind == 'source':
                    for column in row.columns:
                        if column.name == 'label':
                            if column.status == 'pending':
                                pending.pause_once()
                            elif row.status == column.status == 'checked':
                                checked.pause_once()
        return build(*args, progress=forward, **kwargs)

    monkeypatch.setattr(maintenance, 'current_doc_schema', paused_schema)
    monkeypatch.setattr(maintenance, 'build_maintenance_plan', paused_plan)
    async with app.run_test(size=(110, 36)) as pilot:
        explorer = await open_home(app, pilot, root)
        try:
            await select(explorer, pilot, ('action', 'document-project'))
            await reading.reached()
            form = app.screen
            tree = form.query_one('#maintenance-manifest', Tree)
            apply = form.query_one('#maintenance-apply', Button)
            assert tree.is_on_screen and apply.disabled
            assert 'current source schema' in str(form.query_one('#maintenance-summary', Static).content)
            assert 'Sources' in _viewport(tree) and 'Models' in _viewport(tree)
            reading.release.set()

            await pending.reached()
            await _until_visible(pilot, tree, 'input')
            sources, models = tree.root.children
            assert 'report' in ' '.join(n.label.plain for n in models.children)
            source = next(n for n in sources.children if 'input' in n.label.plain)
            assert not source.is_expanded and apply.disabled
            tree.move_cursor(source)
            tree.focus()
            await pilot.press('space')
            await _until_visible(pilot, tree, 'label  Pending')
            await pilot.press('space')
            assert 'label  Pending' not in _viewport(tree)
            await pilot.press('space')
            pending.release.set()

            await checked.reached()
            await _until_visible(pilot, tree, '✓ label')
            assert source.is_expanded and apply.disabled
            assert props.read_text() == original and not output.exists()
            checked.release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
        finally:
            for gate in (reading, pending, checked):
                gate.release.set()

        source_totals, model_totals = str(form.query_one('#maintenance-totals', Static).content).splitlines()
        assert source_totals.startswith('Sources:') and '1 column removed' in source_totals
        assert '1 column added' in source_totals and '1 column description added' in source_totals
        assert model_totals.startswith('Models:') and '2 columns added' in model_totals
        model = next(n for n in models.children if 'report' in n.label.plain)
        tree.move_cursor(model)
        tree.focus()
        await pilot.press('space')
        await _until_visible(pilot, tree, 'id  Undocumented')
        assert await pilot.click('#maintenance-view')
        review = form.query_one('#maintenance-review', TextArea)
        assert review.is_on_screen and 'models/sources.yml' in review.text
        assert await pilot.click('#maintenance-next')
        assert '+++' in review.text and '---' in review.text
        assert await pilot.click('#maintenance-view')
        assert tree.is_on_screen and source.is_expanded and '✓ label' in _viewport(tree)
        assert props.read_text() == original and not output.exists()
        assert await pilot.click('#maintenance-apply')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen is not form
        columns = yaml.safe_load(props.read_text())['sources'][0]['tables'][0]['columns']
        assert [c['name'] for c in columns] == ['id', 'label'] and columns[1]['description']
        model_columns = yaml.safe_load(output.read_text())['models'][0]['columns']
        assert [c['name'] for c in model_columns] == ['id', 'calculated_value']
        assert not model_columns[0].get('description') and model_columns[1]['description']


@pytest.mark.parametrize('rechecking', [False, True], ids=['preview', 'apply'])
@async_test
async def test_dismiss_during_work_never_publishes(tmp_path, monkeypatch, rechecking):
    root = project(tmp_path)
    put(root, 'models/report.sql', 'select 1 as calculated_value')
    app = DataPugApp(workspace(tmp_path))
    build = maintenance.build_maintenance_plan
    gate, finished = _Gate(), Event()

    def paused_plan(*args, progress, **kwargs):
        def forward(event):
            progress(event)
            gate.pause_once()
        try:
            return build(*args, progress=forward, **kwargs)
        finally:
            finished.set()

    async with app.run_test(size=(100, 32)) as pilot:
        explorer = await open_home(app, pilot, root)
        if not rechecking:
            monkeypatch.setattr(maintenance, 'build_maintenance_plan', paused_plan)
        try:
            await select(explorer, pilot, ('action', 'document-project'))
            form = app.screen
            if rechecking:
                await app.workers.wait_for_complete()
                monkeypatch.setattr(maintenance, 'build_maintenance_plan', paused_plan)
                assert await pilot.click('#maintenance-apply')
            await gate.reached()
            assert form.query_one('#maintenance-apply', Button).disabled
            if rechecking:
                assert await pilot.click('#dbt-close')
            else:
                await pilot.press('escape')
            assert app.screen is not form
        finally:
            gate.release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        await pilot.pause()
        assert not (root / 'models/report.yml').exists()
