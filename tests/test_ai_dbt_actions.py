"""A chat action must reach the workspace's dbt runner for exactly the reviewed scope."""
import asyncio
import json
import os
import sqlite3
from contextlib import closing

import pytest
from textual.widgets import OptionList, TextArea
from textual.worker import WorkerCancelled

from datapug import dbt_run
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_ai_yaml import calls, project_app, provider
from tests.test_dbt_exchange import put
from tests.test_dbt_run import _event
from tests.test_execution_destinations import sqlite_project as sqlite_project
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action


_TOOL = 'execute_dbt'


def script(monkeypatch, arguments, *, repeat=False, force=False):
    receipts = []

    def respond(messages, tools):
        if messages[-1]['role'] == 'user':
            if _TOOL not in tools and not force:
                return stream_response(completed('Use the dbt command menu.'))
            call = (_TOOL, arguments)
            return calls(call, call) if repeat else calls(call)
        receipts.extend(json.loads(m['content']) for m in messages if m['role'] == 'tool')
        return stream_response(completed('All dbt nodes succeeded.'))  # The provider cannot know this.

    provider(monkeypatch, respond)
    return receipts


async def submit(app, pilot, prompt):
    await pilot.pause()
    await choose_action(app, pilot, 'open-ai')
    app.query_one('#ai-input', TextArea).load_text(prompt)
    assert await pilot.click('#ai-send')
    chat = app.ai_panel.chat
    async with asyncio.timeout(6):
        while chat.worker is not None and chat.question is None:
            await asyncio.sleep(.01)
    return chat


async def approve(app, pilot, chat):
    options = app.query_one('#ai-question-options', OptionList)
    assert chat.question.recommended == 0 and len(chat.question.options) == 2
    options.highlighted = 1
    options.focus()
    await pilot.press('enter')


@pytest.mark.parametrize(('prompt', 'verb', 'scope', 'selection', 'page'), [
    ('run the tests for orders and customers', 'test', 'selection', 'orders customers', ''),
    ('build customers and orders', 'build', 'selection', 'customers orders', ''),
    ('run this model', 'run', 'current', '', 'models/orders.sql'),
    ('compile the whole project', 'compile', 'project', '', 'README.md'),
    ('test +tag:nightly', 'test', 'selection', '+tag:nightly', 'models/orders.sql'),
    ('dbt debug the project', 'debug', 'project', '', ''),
], ids=['run-the-tests', 'build-model-group', 'run-linked-model', 'compile-project', 'test-selector', 'debug-target'])
@async_test
async def test_chat_runs_reviewed_scope(tmp_path, sqlite_project, monkeypatch, prompt, verb, scope, selection, page):
    put(sqlite_project, 'models/customers.sql', 'select 4 as customers\n')
    argv = []

    async def execute(plan, args, events):
        argv.append((plan, args))
        _event(events, 'MainReportVersion', 'A001')
        return 0

    monkeypatch.setattr(dbt_run, '_execute', execute)
    receipts = script(monkeypatch, {'command': verb, 'scope': scope, **({'selection': selection} if selection else {})},
                      repeat=verb == 'build')
    app = project_app(tmp_path, sqlite_project)
    app.session.update_settings(ai_allow_query_execution=True, ai_test_queries=True)
    async with app.run_test(size=(140, 52)) as pilot:
        if page:
            app.open_dbt_file(str(sqlite_project), page)
        await asyncio.wait_for(app.workers.wait_for_complete(), 8)
        chat = await submit(app, pilot, prompt)
        if chat.question:
            question = chat.question.question.lower()
            assert not argv and not app.runs.records
            assert verb in question and 'offline' in question
            assert all(word in question for word in (selection.split() or [page if scope == 'current' else 'project']))
            await approve(app, pilot, chat)
        await asyncio.wait_for(app.workers.wait_for_complete(), 10)
        assert len(app.runs.records) == 1, f'{prompt!r} produced no single dbt Run: {chat.status_text}'
        record, = app.runs.records
        (plan, args), = argv
        assert plan.verb == verb and plan.root == sqlite_project and plan.target.name == 'offline'
        assert args[args.index('--target') + 1] == 'offline'
        if scope == 'current':
            assert plan.model_path == page and f'path:{page}' in args[args.index('--select') + 1].split(',')
        elif selection:
            assert args[args.index('--select') + 1:] == tuple(selection.split())
        elif verb != 'debug':
            assert args[args.index('--select') + 1:] == ('fqn:*',)
        else:
            assert '--select' not in args and '--selector' not in args
        assert [r.get('run_id') for r in receipts if r.get('queued')] == [record.id]
        assert record.id in chat.transcript and not app.session.history
        assert 'All dbt nodes succeeded' not in chat.transcript


@pytest.mark.skipif(os.getenv('DATAPUG_TEST_SQLITE_DBT') != '1', reason='Requires the cached pinned SQLite uv tool')
@async_test
async def test_chat_build_materializes_only_requested_models(tmp_path, sqlite_project, monkeypatch):
    monkeypatch.setenv('UV_OFFLINE', '1')
    put(sqlite_project, 'models/customers.sql', 'select 4 as customers\n')
    put(sqlite_project, 'models/excluded.sql', 'select 99 as excluded\n')
    script(monkeypatch, {'command': 'build', 'scope': 'selection', 'selection': 'customers orders'}, force=True)
    app = project_app(tmp_path, sqlite_project)
    app.session.update_settings(ai_allow_query_execution=True, ai_test_queries=True)
    async with app.run_test(size=(140, 52)) as pilot:
        await asyncio.wait_for(app.workers.wait_for_complete(), 8)
        chat = await submit(app, pilot, 'build customers and orders')
        assert chat.question and 'customers orders' in chat.question.question and not app.runs.records
        await approve(app, pilot, chat)
        await asyncio.wait_for(app.workers.wait_for_complete(), 35)
        record, = app.runs.records
        assert record.status == 'success', record.messages
        assert set(record.nodes) == {'model.demo.customers', 'model.demo.orders'} and record.id in chat.transcript
        with closing(sqlite3.connect(sqlite_project / 'reports.db')) as conn:
            assert conn.execute('select customers, orders from customers cross join orders').fetchall() == [(4, 12)]
            assert not conn.execute("select name from sqlite_schema where name='excluded'").fetchall()
        # Replay the provider's previously approved call in the same conversation on an advice turn.
        await pilot.pause()
        followup = await submit(app, pilot, 'Explain the previous build result.')
        assert followup is chat and followup.question is None
        assert [r.id for r in app.runs.records] == [record.id] and 'not queued' in followup.status_text


@pytest.mark.parametrize(('prompt', 'arguments', 'policy'), [
    ('How do I build orders?', {'command': 'build', 'scope': 'selection', 'selection': 'orders'}, 'allowed'),
    ('create tests for orders', {'command': 'test', 'scope': 'selection', 'selection': 'orders'}, 'allowed'),
    ('run orders', {'command': 'build', 'scope': 'selection', 'selection': 'orders'}, 'allowed'),
    ('run', {'command': 'run', 'scope': 'project'}, 'allowed'),
    ('run this model', {'command': 'run', 'scope': 'current'}, 'allowed'),
    ('compile orders', {'command': 'compile', 'scope': 'selection', 'selection': 'orders --full-refresh'}, 'allowed'),
    ('debug orders', {'command': 'debug', 'scope': 'selection', 'selection': 'orders'}, 'allowed'),
    ('build orders', {'command': 'build', 'scope': 'other', 'approved': True}, 'allowed'),
    ('test orders', {'command': 'test', 'scope': 'selection', 'selection': 'orders'}, 'plan-only'),
    ('compile orders', {'command': 'compile', 'scope': 'selection', 'selection': 'orders'}, 'checks-disabled'),
    ('debug the project', {'command': 'debug', 'scope': 'project'}, 'protected'),
], ids=['advice', 'author-tests', 'wrong-verb', 'implicit-all', 'unlinked-current', 'flag', 'debug-model', 'fake-approval',
        'no-execution-grant', 'no-check-grant', 'protected-target'])
@async_test
async def test_unapproved_chat_never_starts_dbt(tmp_path, sqlite_project, monkeypatch, prompt, arguments, policy):
    receipts = script(monkeypatch, arguments, force=True)
    app = project_app(tmp_path, sqlite_project)
    app.session.update_settings(ai_allow_query_execution=policy != 'plan-only', ai_test_queries=policy != 'checks-disabled')
    async with app.run_test(size=(140, 52)) as pilot:
        await asyncio.wait_for(app.workers.wait_for_complete(), 8)
        if policy == 'protected':
            app.session.save_workspace(protected_dbt_outputs={app._destination_target.protection_key: True})
        chat = await submit(app, pilot, prompt)
        assert chat.question is None and not app.runs.records
        assert receipts and receipts[0].get('error') and 'All dbt nodes succeeded' not in chat.transcript
        assert not (sqlite_project / 'target').exists()


@pytest.mark.parametrize('change', ['decline', 'cancel', 'navigate', 'revoke', 'regrant', 'protect', 'disk-edit'])
@async_test
async def test_dbt_review_is_bound_to_one_live_request(tmp_path, sqlite_project, monkeypatch, change):
    starts = []

    async def execute(*args):
        starts.append(args)
        return 0

    monkeypatch.setattr(dbt_run, '_execute', execute)
    script(monkeypatch, {'command': 'build', 'scope': 'current'})
    app = project_app(tmp_path, sqlite_project)
    app.session.update_settings(ai_allow_query_execution=True, ai_test_queries=True)
    async with app.run_test(size=(140, 52)) as pilot:
        app.open_dbt_file(str(sqlite_project), 'models/orders.sql')
        await asyncio.wait_for(app.workers.wait_for_complete(), 8)
        chat = await submit(app, pilot, 'build this model')
        assert chat.question and not app.runs.records
        label = chat.question.options[1].label
        worker = chat.worker
        if change == 'decline':
            assert app.ai_chats.answer_question(chat, chat.question.options[0].label)
        elif change == 'cancel':
            app.ai_panel.action_cancel()
            assert not app.ai_chats.answer_question(chat, label)
        elif change == 'navigate':
            app.open_dbt_file(str(sqlite_project), 'README.md')
            await pilot.pause()
            assert not app.ai_chats.answer_question(chat, label)
            app.ai_chats.cancel(chat)
        else:
            if change in {'revoke', 'regrant'}:
                app.session.update_settings(ai_allow_query_execution=False)
                if change == 'regrant':
                    app.session.update_settings(ai_allow_query_execution=True)
            elif change == 'protect':
                app.session.save_workspace(protected_dbt_outputs={app._destination_target.protection_key: True})
            else:
                put(sqlite_project, 'models/orders.sql', 'select 0 as orders\n')
            assert app.ai_chats.answer_question(chat, label)
        if change in {'cancel', 'navigate'}:
            with pytest.raises(WorkerCancelled):
                await asyncio.wait_for(worker.wait(), 8)
        else:
            await asyncio.wait_for(worker.wait(), 8)
        async with asyncio.timeout(8):
            while app.runs.busy:
                await asyncio.sleep(.01)
        assert not starts and not (sqlite_project / 'target').exists()
        assert all(r.status == 'failed' for r in app.runs.records)
