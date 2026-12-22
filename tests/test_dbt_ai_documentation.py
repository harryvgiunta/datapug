"""Documentation only publishes an entire validated response for the requested names."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from datapug.ai.client import AIError
from datapug_dbt.ai.dbt_documentation import (
    DocumentationColumn, DocumentationRequest, DocumentationResult, describe_table,
)
from tests.test_ai_client import CONFIG, SECRET, completed, delta, event, stream_response, transport  # noqa: F401


REQUEST = DocumentationRequest('source', 'ledger', '"Raw"."ledger"', (
    DocumentationColumn('account', 'uuid', False),
    DocumentationColumn('balance', 'numeric(8,2)'),
    DocumentationColumn('state', "ENUM('private literal')"),
))


def packet(request):
    return json.loads(json.loads(request.content)['messages'][-1]['content'])


def answer(data):
    # Return reverse order: descriptions must follow the names, not the positions.
    return {'name': data['name'], 'description': 'Stores account balances.' if data['needs_description'] else '',
            'columns': [{'name': c['name'], 'description': f"Describes {c['name']}."}
                        for c in reversed(data['columns']) if c['needs_description']]}


def response(data):
    return stream_response(completed(json.dumps(data)))


def test_documents_only_missing_fields_and_sends_only_metadata(transport):
    sent = transport(lambda req: response(answer(packet(req))))
    usage = []
    result = asyncio.run(describe_table(CONFIG, REQUEST, on_usage=lambda stage, counts: usage.append(stage)))
    assert result == DocumentationResult('Stores account balances.', (
        ('balance', 'Describes balance.'), ('state', 'Describes state.')))
    request, = sent
    assert str(request.url) == 'https://provider.invalid/v1/chat/completions'
    assert request.headers['Authorization'] == f'Bearer {SECRET}'
    assert 'tools' not in json.loads(request.content)
    assert SECRET.encode() not in request.content and b'private literal' not in request.content
    assert packet(request) == {'kind': 'source', 'name': 'ledger', 'relation': '"Raw"."ledger"',
        'needs_description': True, 'columns': [
            {'name': 'account', 'data_type': 'uuid', 'needs_description': False},
            {'name': 'balance', 'data_type': 'numeric(8,2)', 'needs_description': True},
            {'name': 'state', 'data_type': '', 'needs_description': True}]}
    assert usage == ['request', 'usage']


def test_wide_table_covers_every_requested_column_and_requests_table_only_once(transport):
    sent = transport(lambda req: response(answer(packet(req))))
    columns = tuple(DocumentationColumn(f'col_{i}', 'text', i % 4 != 0) for i in range(95))
    result = asyncio.run(describe_table(CONFIG, replace(REQUEST, columns=columns)))
    assert result.columns == tuple((c.name, f'Describes {c.name}.') for c in columns if c.needs_description)
    assert result.description == 'Stores account balances.'
    assert len(sent) > 1 and sum(packet(req)['needs_description'] for req in sent) == 1
    assert [col['name'] for req in sent for col in packet(req)['columns']] == [c.name for c in columns]


def test_table_without_columns_and_nothing_left_to_document(transport):
    sent = transport(lambda req: response(answer(packet(req))))
    empty = replace(REQUEST, columns=())
    assert asyncio.run(describe_table(CONFIG, empty)) == DocumentationResult('Stores account balances.', ())
    assert asyncio.run(describe_table(CONFIG, replace(empty, needs_description=False))) == DocumentationResult('', ())
    assert len(sent) == 1 and packet(sent[0])['columns'] == []


@pytest.mark.parametrize('bad', [
    'Not JSON: private-error-detail',
    '{"name":"private-error-detail","name":"ledger","description":"Safe.","columns":[]}',
    {'name': 'other', 'description': 'private-error-detail', 'columns': []},
    {'name': 'ledger', 'description': 'private-error-detail', 'columns': [], 'sql': ''},
    {'name': 'ledger', 'description': 'private-error-detail {{ ref("x") }}', 'columns': []},
    {'name': 'ledger', 'description': '{% raw %} private-error-detail', 'columns': []},
    {'name': 'ledger', 'description': '{# private-error-detail', 'columns': []},
    {'name': 'ledger', 'description': '<img src="private-error-detail">', 'columns': []},
    {'name': 'ledger', 'description': 'private-error-detail\x1b[2J', 'columns': []},
    {'name': 'ledger', 'description': '\u202eprivate-error-detail', 'columns': []},
    {'name': 'ledger', 'description': '  ', 'columns': []},
    {'name': 'ledger', 'description': 'x' * 1025, 'columns': []},
])
def test_protocol_and_unsafe_prose_errors_do_not_expose_provider_text(transport, bad):
    transport(lambda req: stream_response(completed(bad if isinstance(bad, str) else json.dumps(bad))))
    with pytest.raises(AIError, match='invalid documentation') as exc:
        asyncio.run(describe_table(CONFIG, replace(REQUEST, columns=())))
    assert 'private-error-detail' not in str(exc.value)


@pytest.mark.parametrize('bad_names', [('account', 'balance'), ('balance',), ('balance', 'balance'),
                                       ('balance', 'State'), ('balance', 'state', 'extra')])
def test_columns_must_match_requested_names_exactly(transport, bad_names):
    transport(lambda req: response({'name': 'ledger', 'description': 'Account balances.', 'columns': [
        {'name': name, 'description': 'Private provider detail.'} for name in bad_names]}))
    with pytest.raises(AIError, match='invalid documentation'):
        asyncio.run(describe_table(CONFIG, REQUEST))


def test_late_batch_schema_error_rejects_whole_table(transport):
    def handle(req):
        result = answer(packet(req))
        if not packet(req)['needs_description']:
            result['description'] = 'An unsolicited replacement table description.'
        return response(result)

    sent = transport(handle)
    with pytest.raises(AIError, match='invalid documentation'):
        asyncio.run(describe_table(CONFIG, replace(REQUEST, columns=tuple(
            DocumentationColumn(f'c{i}') for i in range(60)))))
    assert len(sent) == 2


def test_escaped_credentials_are_checked_after_json_decoding(transport):
    text = json.dumps({'name': 'ledger', 'description': SECRET, 'columns': []}).replace(SECRET, ''.join(
        f'\\u{ord(c):04x}' for c in SECRET))
    transport(lambda req: stream_response(completed(text)))
    with pytest.raises(AIError, match='credential') as exc:
        asyncio.run(describe_table(CONFIG, replace(REQUEST, columns=())))
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize('last', [DocumentationColumn('name; SELECT private'),
                                 DocumentationColumn('{# private'), DocumentationColumn('c0'),
                                 DocumentationColumn('last', CONFIG.api_key)])
def test_invalid_late_metadata_is_never_dispatched(transport, last):
    sent = transport(lambda req: response(answer(packet(req))))
    with pytest.raises(AIError) as exc:
        asyncio.run(describe_table(CONFIG, replace(REQUEST, columns=tuple(
            DocumentationColumn(f'c{i}') for i in range(60)) + (last,))))
    assert not sent and 'private' not in str(exc.value) and SECRET not in str(exc.value)


@pytest.mark.parametrize('cancel', [True, False])
def test_cancellation_and_timeout_close_the_stream_and_discard_partial_answers(transport, cancel):
    async def scenario():
        started, closed = asyncio.Event(), asyncio.Event()

        class Pending(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield event(delta('{"name":"ledger"'))
                started.set()
                await asyncio.Future()

            async def aclose(self):
                closed.set()

        sent = transport(lambda req: httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, stream=Pending()))
        config = replace(CONFIG, timeout=3 if cancel else 0.08)
        task = asyncio.create_task(describe_table(config, REQUEST))
        await asyncio.wait_for(started.wait(), 2)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(AIError, match='timed out'):
                await task
        assert closed.is_set() and len(sent) == 1

    asyncio.run(scenario())


def test_backend_exception_is_redacted(transport):
    def fail(req):
        raise RuntimeError(f'private backend detail {SECRET}')

    sent = transport(fail)
    with pytest.raises(AIError, match='request failed') as exc:
        asyncio.run(describe_table(CONFIG, REQUEST))
    assert len(sent) == 1 and SECRET not in str(exc.value) and 'private backend' not in str(exc.value)
