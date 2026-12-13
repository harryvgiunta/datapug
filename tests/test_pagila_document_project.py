"""Exercise Document Project from a freshly generated Pagila workspace."""
import asyncio
import json
from contextlib import closing
import sqlite3

import httpx
import pytest
import yaml
from textual.widgets import Button, Static, Tree

from datapug.ai import client
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_workspace import select
from tests.test_native_tui import async_test
from tests.test_pagila_sqlite_menu import create_with_keyboard


@pytest.mark.parametrize('use_provider', (False, True), ids=('offline', 'configured-provider'))
@async_test
async def test_document_generated_pagila_uses_current_database(tmp_path, monkeypatch, use_provider, pagila_starter):
    root = tmp_path / 'Pagila SQLite'
    app = DataPugApp(Session(data_dir=tmp_path / 'state'), start_setup=True)
    async with app.run_test(size=(120, 40)) as pilot:
        assert await pilot.click('#guide-example')
        assert await pilot.click('#example-sqlite')
        await create_with_keyboard(app, app.screen, pilot, root)
        assert await pilot.click('#ai-setup-skip')
        await app.workers.wait_for_complete()
        calls = []
        if use_provider:
            def answer(request):
                body = json.loads(request.content)
                assert body['model'] == 'pagila-docs' and not body.get('tools')
                packet = json.loads(body['messages'][-1]['content'])
                calls.append(packet)
                return stream_response(completed(json.dumps({
                    'name': packet['name'],
                    'description': 'AI table: ' + packet['name'] if packet['needs_description'] else '',
                    'columns': [{'name': c['name'], 'description': 'AI column: ' + c['name']}
                                for c in packet['columns'] if c['needs_description']],
                })))

            monkeypatch.setattr(client, 'create_client', lambda _: httpx.AsyncClient(transport=httpx.MockTransport(answer)))
            app.session.update_settings(ai=client.AIConfig(base_url='http://localhost:9999/v1', model='pagila-docs'),
                                        ai_allow_schema_refreshes=True, remember_ai_key=False)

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
        if use_provider:
            assert not calls
            assert await pilot.click('#maintenance-ai-describe')
            async with asyncio.timeout(10):
                await app.workers.wait_for_complete()
                await pilot.pause()
        preview_calls = len(calls)
        assert await pilot.click('#maintenance-apply')
        async with asyncio.timeout(10):
            await app.workers.wait_for_complete()
            await pilot.pause()
        assert app.screen is not form
        assert len(calls) == preview_calls

    tables = {table['name']: table for group in yaml.safe_load(source_file.read_bytes())['sources']
              for table in group['tables']}
    assert tables['records']['identifier'] == 'film' and 'rental' in tables
    assert 'stg_film' not in tables
    columns = {col['name']: col for col in tables['records']['columns']}
    assert columns['restoration_year']['description']
    models = yaml.safe_load((root / 'models/properties.yml').read_bytes())['models']
    staging = next(model for model in models if model['name'] == 'stg_film')
    assert any(col['name'] == 'restoration_year' for col in staging['columns'])
    if use_provider:
        assert {p['kind'] for p in calls} == {'source', 'model'}
        assert tables['rental']['description'].startswith('AI table: ')
        assert columns['restoration_year']['description'] == 'AI column: restoration_year'
        assert next(c for c in staging['columns'] if c['name'] == 'restoration_year')['description'] == 'AI column: restoration_year'
