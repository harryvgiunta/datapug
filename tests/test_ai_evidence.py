"""Offline evidence boundaries, synthetic fixture review and separate verification."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
import yaml
from textual.widgets import Button, Static, TextArea

from datapug.ai import client
from datapug.ai.evidence import (ModelFixture, failure_preview, fixture_models, parse_regression,
                                resource_preview, verification_outcome)
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles, file_revision
from datapug.dbt_index import DbtIndex
from datapug.dbt_run import DbtNodeResult, DbtRun, DbtRunResult
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtRunScreen
from datapug.tui.evidence import RegressionScreen, review_plan_node
from datapug.tui.session import Session
from tests.test_ai_tabs import ConversationHost, async_test, session
from tests.test_dbt_investigation import KEY, TEST_ID, open_report, report


def test_preview_is_exact_metadata_not_values_or_sql(tmp_path):
    run, result, evidence, _ = report(tmp_path)
    node = result.nodes[1]
    data = failure_preview(run, node)
    model, = fixture_models(run, node)
    payload = json.dumps([data, model.metadata()])
    for secret in (KEY, TEST_ID, 'private-password', 'select ', 'stored-private-value', str(run.root)):
        assert secret not in payload
    assert data['invocation'] == evidence.invocation
    assert data['test_id_sha256'] == file_revision(TEST_ID)
    assert model.model_id == 'model.demo.orders' and model.model_revision == run.source_revision
    (run.root / node.path).write_text('# edited since report', encoding='utf8')
    with pytest.raises(DbtError, match='changed'):
        fixture_models(run, node)


def test_model_and_column_use_indexed_draft_without_source_text(tmp_path):
    run, _, _, _ = report(tmp_path)
    yaml_path = 'models/schema.yml'
    draft = 'models:\n- name: orders\n  columns:\n  - name: order_id\n    description: hidden-column-description\n'
    index = DbtIndex(DbtFiles(run.root), {yaml_path: draft}, include_artifact=False)
    item, = [r for r in index.for_path('models/orders.sql') if r.kind == 'model']
    column = json.loads(resource_preview(index, item, 'order_id'))
    assert column['column'] == 'order_id' and column['properties_revision'] == file_revision(draft)
    assert 'order_id' not in resource_preview(index, item, None)
    assert 'hidden-column-description' not in json.dumps(column) and KEY not in json.dumps(column)
    with pytest.raises(DbtError, match='column'):
        resource_preview(index, item, 'unknown')


def fixture_model():
    return ModelFixture('orders', 'model.demo.orders', 'models/orders.sql', 'a'*64,
                        (("ref('events')", ('id',)),), ('id',), 'regression', 'models/regression.yml', 'id')


def example():
    return {'observations': 'The selected test reported a failure.', 'hypotheses': 'Duplicate inputs are possible.',
            'given': [{'input': "ref('events')", 'rows': [{'id': 101}, {'id': 101}]}], 'expect': {'rows': [{'id': 101}]}}


def test_fixed_fixture_identity_and_versioned_receipt():
    model = replace(fixture_model(), model_id='model.demo.orders.v2', version=2)
    proposal = parse_regression(json.dumps(example()), model)
    unit, = yaml.safe_load(proposal.text)['unit_tests']
    assert unit['versions'] == {'include': [2]} and unit['name'] == 'regression' and unit['model'] == 'orders'
    assert model.unit_id == 'unit_test.demo.orders.regression_v2'
    assert unit['expect']['rows'] == [{'id': 101}] and '+unit_tests:' in proposal.diff


@pytest.mark.parametrize('change', ['wrong_input', 'unknown_column', 'redirect', 'executable', 'nonfinite', 'partial'])
def test_model_cannot_redirect_or_extend_fixture(change):
    value = example()
    if change == 'wrong_input':
        value['given'][0]['input'] = "ref('different')"
    elif change == 'unknown_column':
        value['expect']['rows'] = [{'other_id': 9}]
    elif change == 'redirect':
        value['path'] = 'models/elsewhere.yml'
    elif change == 'executable':
        value['given'][0]['rows'] = [{'id': '{{ some_macro() }}'}]
    elif change == 'nonfinite':
        value['expect']['rows'] = [{'id': float('inf')}]
    else:
        value['given'] = []
    with pytest.raises(DbtError):
        parse_regression(json.dumps(value), fixture_model())


@pytest.mark.parametrize(('node_id', 'status', 'expected'), [('other', 'pass', 'not run'),
                          ('unit', 'skipped', 'not run'), ('unit', 'reused', 'not run'),
                          ('unit', 'fail', 'failed'), ('unit', 'pass', 'passed')])
def test_receipt_requires_exact_executed_unit(node_id, status, expected):
    result = DbtRunResult(1, (DbtNodeResult(node_id, status, '', 'models/unit.yml'),), invocation_id='verified')
    assert verification_outcome('test', result, 'unit', 'models/unit.yml')[0] == expected
    assert verification_outcome('test', result, 'unit', 'models/another.yml')[0] == 'not run'
    assert verification_outcome('compile', DbtRunResult(0), 'unit', '')[0] == 'not run'
    assert verification_outcome('compile', DbtRunResult(0, compiled_sql='select 1', artifact_revision=(1,)), 'unit', '') == (
        'passed', 'Model compiled; no test was executed.')


@async_test
async def test_plan_preview_does_not_send_and_chat_cannot_include_history_or_tools(session, monkeypatch):
    calls = []
    async def turn(config, messages, tools, call_tool, **kwargs):
        calls.append((json.dumps(messages), tools))
        messages.append({'role': 'assistant', 'content': 'Evidence only.'})
        yield client.AIEvent('text', 'Evidence only.')
    monkeypatch.setattr(client, 'run_turn', turn)
    app = ConversationHost(session)
    valid = True
    async with app.run_test(size=(100, 42)) as pilot:
        app.panel.open()
        chat = app.panel.chat
        chat.messages = [{'role': 'user', 'content': 'private-old-chat'}, {'role': 'assistant', 'content': 'previous'}]
        review_plan_node(app, node_path=(0,), node_type='Seq Scan', plan_revision='a'*64,
                         current=lambda: valid, metrics={'Total Cost': 24, 'Filter': 'private-expression', 'Plan Rows': True})
        await pilot.pause()
        assert not calls
        assert await pilot.click('#evidence-attach')
        await pilot.pause()
        assert not calls and chat.attachment is not None
        app.panel.query_one('#ai-input', TextArea).load_text('What is known?')
        app.panel.action_send()
        await app.workers.wait_for_complete()
        payload, tools = calls[0]
        assert not tools and 'What is known?' in payload and 'Seq Scan' in payload and '24' in payload
        assert all(marker not in payload for marker in ('private-old-chat', 'SELECT 1', 'private-expression', 'Plan Rows'))
        assert not app.applied and chat.messages[0]['content'] == 'private-old-chat'
        valid = False
        assert not app.ai_chats.start(chat, app.target(), 'Repeat')
        assert len(calls) == 1 and 'stale' in chat.status_text


@async_test
async def test_pilot_apply_and_approval_are_separate_exact_revision_receipts(tmp_path, monkeypatch):
    run, result, _, _ = report(tmp_path)
    node = result.nodes[1]
    model, = fixture_models(run, node)
    proposals, commands = [], []
    dispatched, executed = asyncio.Event(), asyncio.Event()
    async def turn(config, messages, tools, call_tool, **kwargs):
        proposals.append(json.loads(messages[-1]['content']))
        dispatched.set()
        assert not tools
        reply = example()
        reply['given'] = []  # The generated model has no ref/source input.
        answer = json.dumps(reply)
        messages.append({'role': 'assistant', 'content': answer})
        yield client.AIEvent('text', answer)
    async def execute(plan, progress):
        commands.append(plan)
        executed.set()
        return DbtRunResult(0, (DbtNodeResult(model.unit_id, 'pass', '', model.path),), invocation_id='validation')
    monkeypatch.setattr(client, 'run_turn', turn)
    monkeypatch.setattr(DbtRun, 'execute', execute)
    state = Session(data_dir=tmp_path / 'state')
    state.update_settings(ai=client.AIConfig('https://provider.invalid/v1', 'fixture-only'), ai_auto_accept=True)
    app = DataPugApp(state)
    async with app.run_test(size=(142, 64)) as pilot:
        async def until(predicate):
            async with asyncio.timeout(5):
                while not predicate():
                    await pilot.pause(.01)
        inv = await open_report(pilot, app, run, result)
        inv.query_one('#invest-regression', Button).press()
        await until(lambda: isinstance(app.screen, RegressionScreen) and app.screen.is_mounted)
        review = app.screen
        assert isinstance(review, RegressionScreen)
        assert not commands and not proposals
        send = review.query_one('#regression-send', Button)
        await until(lambda: not send.disabled)
        assert json.loads(review.query_one('#regression-evidence', TextArea).text) == json.loads(review.preview)
        assert await pilot.click(send)
        await asyncio.wait_for(dispatched.wait(), 5)
        await until(lambda: not review.query_one('#regression-apply', Button).disabled)
        assert proposals == [json.loads(review.preview)] and not commands
        assert not (run.root / model.path).exists() and review.proposal
        review.query_one('#regression-apply', Button).press()
        await until(lambda: review.applied is not None)
        assert yaml.safe_load((run.root / model.path).read_text(encoding='utf8'))['unit_tests'][0]['model'] == 'orders'
        assert not commands and 'test: not run' in str(review.query_one('#regression-receipts', Static).content)
        review.query_one('#regression-test', Button).press()
        await until(lambda: isinstance(app.screen, DbtRunScreen) and app.screen.is_mounted)
        assert isinstance(app.screen, DbtRunScreen) and not commands
        assert 'test: planned' in str(review.query_one('#regression-receipts', Static).content)
        approval = app.screen
        start = approval.query_one('#dbt-run-start', Button)
        await until(lambda: not start.disabled)
        assert await pilot.click(start)
        await asyncio.wait_for(executed.wait(), 5)
        await until(lambda: str(approval.query_one('#dbt-run-dismiss', Button).label) == 'Close')
        assert await pilot.click('#dbt-run-dismiss')
        await until(lambda: 'test: passed' in str(review.query_one('#regression-receipts', Static).content))
        assert len(commands) == 1 and commands[0].target == run.target
        assert 'test: passed' in str(review.query_one('#regression-receipts', Static).content)
        (run.root / model.path).write_text('# changed', encoding='utf8')
        review._watch_revisions()
        assert 'test: stale' in str(review.query_one('#regression-receipts', Static).content)
