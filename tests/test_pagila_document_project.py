"""Exercise Document Project from a freshly generated Pagila workspace."""
import asyncio
from contextlib import closing
import sqlite3

import yaml
from textual.widgets import Button, Static, Tree

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_workspace import select
from tests.test_native_tui import async_test
from tests.test_pagila_sqlite_menu import create_with_keyboard


@async_test
async def test_document_generated_pagila_uses_current_database(tmp_path):
    root = tmp_path / 'Pagila SQLite'
    app = DataPugApp(Session(data_dir=tmp_path / 'state'), start_setup=True)
    async with app.run_test(size=(120, 40)) as pilot:
        assert await pilot.click('#guide-example')
        assert await pilot.click('#example-sqlite')
        await create_with_keyboard(app, app.screen, pilot, root)
        assert await pilot.click('#ai-setup-skip')
        await app.workers.wait_for_complete()

        # The schema explorer's startup snapshot predates both changes. The view
        # has the same physical identity as the staging model after a dbt build.
        with closing(sqlite3.connect(root / 'pagila.sqlite3')) as db, db:
            db.execute('alter table film add column restoration_year integer')
            db.execute('create view stg_film as select * from film')

        source_file = root / 'models/sources.yml'
        before = source_file.read_bytes()
        await select(app.query_one('#dbt-tree', Tree), pilot, ('action', 'document-project'))
        form = app.screen
        async with asyncio.timeout(10):
            await app.workers.wait_for_complete()
            await pilot.pause()
        assert form.query_one('#maintenance-totals', Static).is_on_screen
        tree = form.query_one('#maintenance-manifest', Tree)
        assert tree.is_on_screen
        sources, models = tree.root.children
        records = next(node for node in sources.children if 'raw_input.records' in node.label.plain)
        assert any('raw_input.rental' in node.label.plain for node in sources.children)
        assert not any('stg_film' in node.label.plain for node in sources.children)
        staging = next(node for node in models.children if 'stg_film' in node.label.plain)
        assert any('pagila_analytics_row_count' in node.label.plain for node in models.children)
        for node in (records, staging):
            tree.move_cursor(node)
            tree.focus()
            await pilot.press('space')
            assert any('restoration_year' in col.label.plain for col in node.children)
        assert source_file.read_bytes() == before
        assert not form.query_one('#maintenance-apply', Button).disabled
        assert await pilot.click('#maintenance-apply')
        async with asyncio.timeout(10):
            await app.workers.wait_for_complete()
            await pilot.pause()
        assert app.screen is not form

    tables = {table['name']: table for group in yaml.safe_load(source_file.read_bytes())['sources']
              for table in group['tables']}
    assert tables['records']['identifier'] == 'film' and 'rental' in tables
    assert 'stg_film' not in tables
    columns = {col['name']: col for col in tables['records']['columns']}
    assert columns['restoration_year']['description']
    models = yaml.safe_load((root / 'models/properties.yml').read_bytes())['models']
    staging = next(model for model in models if model['name'] == 'stg_film')
    assert any(col['name'] == 'restoration_year' for col in staging['columns'])
