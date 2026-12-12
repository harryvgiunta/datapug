"""Exercise Document Project over the real planner and HTTP client, including cancellation."""
import asyncio
import json

import httpx
import pytest
import yaml
from textual.widgets import Button, Static, TextArea

from datapug.ai import client
from datapug.tui.app import DataPugApp
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, workspace
from tests.test_native_tui import async_test


_CONFIG = client.AIConfig('https://docs.invalid/v1', 'doc-writer', 'private-api-token')


def _mock_http(monkeypatch, handler):
    monkeypatch.setattr(client, 'create_client', lambda _: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def _app(tmp_path, *, provider=True, share=True):
    session = workspace(tmp_path)
    session.update_settings(ai=_CONFIG if provider else None, remember_ai_key=False if provider else None,
                            ai_allow_schema_refreshes=share)
    return DataPugApp(session)


@pytest.mark.parametrize('stale', [False, True], ids=['apply-reviewed-output', 'changed-projection'])
@async_test
async def test_document_preview_calls_provider_but_apply_never_does(tmp_path, monkeypatch, stale):
    root = project(tmp_path)
    sql = put(root, 'models/report.sql', "select 1 as units, 'private-value-in-model-sql' as note\n")
    original = ('# keep this comment\nversion: 2\nmodels:\n  - name: report\n    columns:\n'
                '      - name: note\n        description: Private authored meaning\n')
    props = put(root, 'models/report.yml', original)
    requests = []

    def respond(request):
        requests.append(request.content)
        packet = json.loads(json.loads(request.content)['messages'][-1]['content'])
        answer = {'name': packet['name'], 'description': 'Tracks reported quantities.' if packet['needs_description'] else '',
                  'columns': [{'name': col['name'], 'description': 'Number of units reported.'}
                              for col in packet['columns'] if col['needs_description']]}
        return stream_response(completed(json.dumps(answer)))

    _mock_http(monkeypatch, respond)
    app = _app(tmp_path)
    async with app.run_test(size=(118, 36)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('action', 'document-project'))
        await app.workers.wait_for_complete()
        form = app.screen
        # Opening Document Project runs only the deterministic scan — never auto-calling AI.
        assert len(requests) == 0
        assert not form.query_one('#maintenance-ai-describe', Button).disabled
        assert await pilot.click('#maintenance-ai-describe')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert 'AI descriptions' in str(form.query_one('#maintenance-title', Static).content)
        assert len(requests) == 1
        body = requests[0]
        assert all(value not in body for value in (b'private-value-in-model-sql', b'Private authored meaning',
                                                    b'private-api-token', str(root).encode()))
        reviewed, = form.plan.drafts
        assert await pilot.click('#maintenance-next')
        diff = form.query_one('#maintenance-review', TextArea).text
        assert 'Tracks reported quantities.' in diff and 'Number of units reported.' in diff
        assert props.read_text() == original
        if stale:
            sql.write_bytes(b'select 2 as different_units\n')
        assert await pilot.click('#maintenance-apply')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(requests) == 1
        if stale:
            assert app.screen is form and 'changed' in str(form.query_one('#dbt-message', Static).content)
            assert form.query_one('#maintenance-apply', Button).disabled and props.read_text() == original
        else:
            assert app.screen is not form and props.read_bytes() == reviewed.text.encode()
            declaration, = yaml.safe_load(props.read_bytes())['models']
            assert declaration['description'] == 'Tracks reported quantities.'
            assert {c['name']: c['description'] for c in declaration['columns']} == {
                'units': 'Number of units reported.', 'note': 'Private authored meaning'}


@pytest.mark.parametrize('interrupt', ['cancel', 'permission-regranted', 'provider-changed'])
@async_test
async def test_document_interrupt_cancels_in_flight_http(tmp_path, monkeypatch, interrupt):
    root = project(tmp_path)
    put(root, 'models/report.sql', 'select 1 as units')
    app = _app(tmp_path)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked(_request):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    _mock_http(monkeypatch, blocked)
    async with app.run_test(size=(118, 36)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('action', 'document-project'))
        await app.workers.wait_for_complete()
        form = app.screen
        assert not started.is_set()
        assert await pilot.click('#maintenance-ai-describe')
        await asyncio.wait_for(started.wait(), 4)
        assert 'Requesting AI descriptions' in str(form.query_one('#maintenance-summary', Static).content)
        assert form.query_one('#maintenance-apply', Button).disabled
        if interrupt == 'cancel':
            assert await pilot.click('#dbt-close')
        elif interrupt == 'permission-regranted':
            app.session.update_settings(ai_allow_schema_refreshes=False)
            app.session.update_settings(ai_allow_schema_refreshes=True)
        else:
            app.session.update_settings(ai=client.AIConfig('https://other.invalid/v1', 'other-model'))
        await asyncio.wait_for(cancelled.wait(), 4)
        await app.workers.wait_for_complete()
        await pilot.pause()
        if interrupt == 'cancel':
            assert app.screen is not form
        else:
            assert app.screen is form and 'changed' in str(form.query_one('#dbt-message', Static).content)
            assert form.query_one('#maintenance-apply', Button).disabled
        assert not (root / 'models/report.yml').exists()


@pytest.mark.parametrize(('provider', 'share', 'reason'), [(False, True, 'provider'), (True, False, 'sharing')])
@async_test
async def test_document_offline_reasons_never_dispatch(tmp_path, monkeypatch, provider, share, reason):
    root = project(tmp_path)
    put(root, 'models/report.sql', 'select 1 as units')
    _mock_http(monkeypatch, lambda _: pytest.fail('Offline documentation contacted the provider'))
    app = _app(tmp_path, provider=provider, share=share)
    async with app.run_test(size=(118, 36)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('action', 'document-project'))
        await app.workers.wait_for_complete()
        form = app.screen
        title = str(form.query_one('#maintenance-title', Static).content)
        assert 'Offline' in title and reason in title
        assert form.query_one('#maintenance-ai-describe', Button).disabled
        assert not form.query_one('#maintenance-apply', Button).disabled
        assert await pilot.click('#maintenance-apply')
        await app.workers.wait_for_complete()
        model, = yaml.safe_load((root / 'models/report.yml').read_bytes())['models']
        assert model['columns'][0]['name'] == 'units'


@async_test
async def test_document_http_failure_exposes_no_response_body_or_partial_plan(tmp_path, monkeypatch):
    root = project(tmp_path)
    put(root, 'models/report.sql', 'select 1 as units')
    _mock_http(monkeypatch, lambda _: httpx.Response(401, text='sensitive diagnostic from provider'))
    app = _app(tmp_path)
    async with app.run_test(size=(118, 36)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('action', 'document-project'))
        await app.workers.wait_for_complete()
        form = app.screen
        assert await pilot.click('#maintenance-ai-describe')
        await app.workers.wait_for_complete()
        await pilot.pause()
        message = str(form.query_one('#dbt-message', Static).content)
        assert '401' in message and 'sensitive diagnostic' not in message and 'private-api-token' not in message
        assert not (root / 'models/report.yml').exists()
