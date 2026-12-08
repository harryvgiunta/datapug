"""Chat dialogs operate on the originating chat, without sending or saving extra work."""
import asyncio

import httpx
import pytest
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea

from datapug.ai import client
from datapug.ai.client import AIConfig
from datapug.tui.ai import ConversationTabs
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_ai_client import completed, stream_response
from tests.test_native_tui import async_test


@async_test
async def test_log_snapshot_refresh_copy_and_usage_during_provider_turn(parquet_source, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    requests = []
    secret = 'synthetic-modal-access-key'

    async def respond(request):
        if request.method == 'GET':
            return httpx.Response(404)
        requests.append(request)
        started.set()
        await release.wait()
        return stream_response(completed('The request finished without modifying the query.'))

    monkeypatch.setattr(client, 'create_client', lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    session = Session({parquet_source.id: parquet_source})
    session.save_ai_provider('Local transport', AIConfig('https://provider.invalid/v1', 'offline-model', secret), remember=False)
    app = DataPugApp(session)
    async with app.run_test(size=(150, 52)) as pilot:
        sql = 'SELECT 17 AS keep_draft'
        app.editor.load_text(sql)
        await pilot.press('ctrl+j')
        composer = app.query_one('#ai-input', TextArea)
        composer.focus()
        await pilot.press('ctrl+enter')
        assert 'Enter a question' in str(app.query_one('#ai-status', Static).content) and not requests
        prompt = 'Explain only the projection'
        composer.load_text(prompt)
        await pilot.press('ctrl+enter')
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert app.query_one('#ai-reasoning', Button).disabled
            assert await pilot.click('#ai-logs')
            log = app.screen.query_one('#ai-log-text', TextArea)
            before = log.text
            assert log.read_only and prompt in before and 'Response completed' not in before
            assert secret not in before
            release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert log.text == before
            assert await pilot.click('#ai-log-refresh')
            assert 'Response completed' in log.text and prompt in log.text and secret not in log.text
            assert await pilot.click('#ai-log-copy')
            assert app.clipboard == log.text
        finally:
            release.set()
        await pilot.press('escape')
        assert app.query_one('#ai-logs').has_focus
        assert await pilot.click('#ai-usage')
        usage = str(app.screen.query_one('#ai-usage-counts', Static).content)
        assert '1 turns · 1 requests · 0 accepts' in usage and 'Total 10 (1/1 requests)' in usage
        await pilot.press('escape')
        assert app.query_one('#ai-usage').has_focus
        assert await pilot.click('#ai-usage')
        assert await pilot.click('#ai-usage-close')
        assert await pilot.click('#ai-logs')
        assert await pilot.click('#ai-log-close')
        assert len(requests) == 1 and not session.history and app.editor.text == sql


@pytest.mark.parametrize('cancel', ['escape', 'button'])
@async_test
async def test_reasoning_cancel_restores_origin_and_unsent_draft(parquet_source, cancel):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(150, 48)) as pilot:
        await pilot.press('ctrl+j')
        composer = app.query_one('#ai-input', TextArea)
        composer.load_text('keep this unsent question')
        composer.focus()
        await pilot.press('tab')
        assert app.query_one('#ai-send').has_focus
        await pilot.press('tab')
        assert app.query_one('#ai-clear').has_focus  # Skip disabled Cancel and Apply.
        await pilot.press('shift+tab', 'shift+tab')
        assert composer.has_focus
        assert await pilot.click('#ai-reasoning')
        thinking = app.screen.query_one('#chat-thinking-level', Select)
        effort = app.screen.query_one('#chat-reasoning-effort', Select)
        thinking.value, effort.value = 'high', 'medium'
        if cancel == 'escape':
            thinking.focus()
            await pilot.press('escape')
        else:
            assert await pilot.click('#chat-reasoning-cancel')
        assert app.query_one('#ai-reasoning').has_focus and composer.text == 'keep this unsent question'
        assert await pilot.click('#ai-reasoning')
        assert app.screen.query_one('#chat-thinking-level', Select).value == 'inherit'
        assert app.screen.query_one('#chat-reasoning-effort', Select).value == 'inherit'
        await pilot.press('escape')
        composer.focus()
        await pilot.press('escape')
        assert app.editor.has_focus and not app.ai_panel.is_on_screen
        assert session.ai_usage()['chat']['requests'] == 0 and not session.history


@async_test
async def test_chat_tab_arrows_close_shortcut_and_cancelled_history_preserve_drafts(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(150, 48)) as pilot:
        await pilot.press('ctrl+j')
        tabs = app.query_one(ConversationTabs)
        composer = app.query_one('#ai-input', TextArea)
        assert tabs.has_focus
        first = app.ai_panel.chat.id
        composer.load_text('first unsent draft')
        tabs.focus()
        await pilot.press('ctrl+n')
        second = app.ai_panel.chat.id
        assert second != first
        composer.load_text('second unsent draft')
        tabs.focus()
        await pilot.press('home', 'right', 'enter')
        assert app.ai_panel.chat.id == first and composer.text == 'first unsent draft'
        assert composer.has_focus
        await pilot.press('home', 'right', 'right', 'left', 'X')
        assert composer.text == 'fXirst unsent draft' and app.ai_panel.chat.id == first
        await pilot.press('ctrl+z')
        assert composer.text == 'first unsent draft'
        tabs.focus()
        await pilot.press('home', 'end', 'left', 'enter')
        assert app.ai_panel.chat.id == second and composer.text == 'second unsent draft'
        tabs.focus()
        await pilot.press('end', 'ctrl+w')
        assert not list(tabs.query(f'#conversation-{first}')) and app.ai_panel.chat.id == second
        assert await pilot.click('#conversation-history')
        listing = app.screen.query_one('#conversation-history-list', OptionList)
        listing.highlighted = listing.get_option_index(first)
        await pilot.press('escape')
        assert app.ai_panel.chat.id == second and composer.text == 'second unsent draft'
        assert await pilot.click('#conversation-history')
        listing = app.screen.query_one('#conversation-history-list', OptionList)
        listing.highlighted = listing.get_option_index(first)
        assert await pilot.click('#conversation-history-open')
        assert app.ai_panel.chat.id == first and composer.text == 'first unsent draft'
        assert not app.session.history


@pytest.mark.parametrize('back', ['escape', 'enter'])
@async_test
async def test_account_arrows_wrap_and_back_preserves_credential_draft(parquet_source, monkeypatch, back):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    monkeypatch.setattr(app, 'open_url', lambda url: pytest.fail(f'unrequested browser launch: {url}'))
    async with app.run_test(size=(150, 48)) as pilot:
        await pilot.press('ctrl+j')
        assert await pilot.click('#ai-settings')
        form = app.screen
        key = form.query_one('#ai-api-key', Input)
        key.value = 'unsaved-synthetic-draft'
        form.query_one('#ai-setup-yolo', Button).focus()
        await pilot.press('enter')
        assert app.screen.query_one('#yolo-dashboard').has_focus
        for chord, target in [('left', 'back'), ('right', 'dashboard'), ('down', 'signup'),
                              ('right', 'plans'), ('up', 'signup'), ('left', 'dashboard'), ('up', 'back')]:
            await pilot.press(chord)
            assert app.screen.query_one('#yolo-' + target).has_focus
        await pilot.press(back)
        assert app.screen is form and form.query_one('#ai-setup-yolo').has_focus
        assert key.value == 'unsaved-synthetic-draft' and not session.active_ai_provider
        await pilot.press('escape')
        assert not session.ai_config.api_key and not session.history
