"""Isolated real Pilot conversation navigation; provider turns are controlled seams."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from functools import wraps
from pathlib import Path

import httpx
import pytest
from textual import on
from textual.app import App, ComposeResult
from textual.widgets import Button, Select, Static, TextArea, Tooltip
from textual.worker import WorkerCancelled

from datapug.ai import client
from datapug.ai.client import AIConfig, AIEvent
from datapug.ai.context import AIContext
from datapug.sql import ColumnDef
from datapug.tui.ai import (
    AIChats, AIPanel, AITarget, ConversationHistory, ConversationTab,
    ConversationTabs, DeleteOptionList, stage_saying,
)
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_ai_client import completed, delta, event, stream_response, tool_call


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


class ConversationHost(App):
    """Mount the shipped widgets/styles without the full workspace or live providers."""

    CSS_PATH = Path(__file__).resolve().parents[1] / "datapug" / "tui" / "app.tcss"
    CSS = "#editor { height: 4; } AIPanel { height: 1fr; }"

    def __init__(self, session):
        super().__init__()
        self.session = session
        self.ai_chats = AIChats(self, session)
        self.applied = []

    def compose(self) -> ComposeResult:
        yield ConversationTabs(id="conversation-tabs")
        yield TextArea("SELECT 1", id="editor")
        yield AIPanel(self.session, self.target, self.apply_proposal, self.focus_editor, id="panel")

    @property
    def panel(self):
        return self.query_one(AIPanel)

    def target(self):
        return AITarget((self.session.source_key(), "page"), self.session.active_id,
                        self.query_one("#editor", TextArea).text)

    def focus_editor(self):
        self.query_one("#editor", TextArea).focus()

    def apply_proposal(self, proposal):
        self.applied.append(proposal)
        self.query_one("#editor", TextArea).load_text(proposal.body)

    def open_ai_chat(self, chat_id):
        self.panel.select_chat(chat_id)

    @on(ConversationTabs.Selected)
    def selected(self, event):
        self.open_ai_chat(event.chat_id)

    @on(ConversationTabs.NewChatRequested)
    def new_chat(self):
        self.panel.action_clear()

    def on_unmount(self):
        self.ai_chats.shutdown()


@pytest.fixture
def session(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "chat-state")
    session.update_settings(ai=AIConfig("https://provider.invalid/v1", "test", "test-only-key"),
                            remember_ai_key=False, ai_allow_schema_refreshes=True)
    return session


@async_test
async def test_model_budget_follows_active_account_even_with_same_url_and_model(session, monkeypatch):
    first = session.ai_config
    next_key = "another-synthetic-account"
    caps = {"Bearer " + first.api_key: 50_000, "Bearer " + next_key: 100_000}
    lookups, sent = [], []

    def respond(request):
        key = request.headers["Authorization"]
        if request.method == "GET":
            lookups.append(key)
            return httpx.Response(200, json={"data": [{"id": first.model, "context_length": caps[key]}]})
        sent.append(json.loads(request.content)["max_tokens"])
        return stream_response(completed("No edits needed."))

    monkeypatch.setattr(client, "create_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        for config in (first, first, replace(first, api_key=next_key), replace(first, max_output_tokens=1_000_000)):
            if config != session.ai_config:
                session.update_settings(ai=config)
                app.ai_chats.providers_changed()
            chat = await send(app, pilot)
            await app.workers.wait_for_complete()
            assert chat.status == "idle"
    assert sent == [50_000, 50_000, 100_000, 1_000_000]
    assert lookups == list(caps)


async def send(app, pilot, prompt="Show one value"):
    await pilot.click("#conversation-new")
    composer = app.panel.query_one("#ai-input", TextArea)
    composer.load_text(prompt)
    composer.focus()
    await pilot.press("enter")
    return app.panel.chat


@async_test
async def test_composer_select_all_and_accelerated_navigation(session):
    app = ConversationHost(session)
    async with app.run_test(size=(90, 40)) as pilot:
        await pilot.click("#conversation-new")
        composer = app.panel.query_one("#ai-input", TextArea)
        draft = "\n".join(["alpha bravo"] * 30)
        composer.load_text(draft)
        composer.move_cursor((0, 11))
        composer.focus()
        await pilot.press("alt+left")
        assert composer.cursor_location == (0, 6)
        await pilot.press("alt+right")
        assert composer.cursor_location == (0, 11)
        await pilot.press("alt+down")
        assert composer.cursor_location[0] == composer.content_size.height
        await pilot.press("alt+up", "ctrl+a")
        assert composer.selected_text == draft
        await pilot.press("x")
        assert composer.text == "x" and not app.panel.chat.messages


@async_test
async def test_transcript_uses_space_above_composer_after_resize(session):
    app = ConversationHost(session)
    async with app.run_test(size=(90, 35)) as pilot:
        await pilot.click("#conversation-new")
        conversation = app.panel.query_one("#ai-conversation")
        composer = app.panel.query_one("#ai-input")
        status = app.panel.query_one("#ai-status")
        for height, transcript in [(35, "You: hello"), (55, "Assistant: response\n" * 100)]:
            app.panel.chat.transcript = transcript
            app.ai_chats.changed(app.panel.chat)
            await pilot.resize_terminal(90, height)
            await pilot.pause()
            assert conversation.region.bottom == status.region.y
            assert 0 <= composer.region.y - status.region.bottom <= 1
            assert composer.region.bottom <= app.screen.region.bottom
        assert conversation.max_scroll_y > 0  # The transcript scrolls, not the message box.


@pytest.mark.parametrize("mode", ["default", "execute", "off"])
@async_test
async def test_final_pages_checked_before_apply_without_provider_tools(session, monkeypatch, mode):
    session.update_settings(ai_auto_accept=True)
    cap = None if mode == "default" else 500_000
    session.update_settings(ai=replace(session.ai_config, max_output_tokens=cap))
    if mode == "off":
        session.update_settings(ai_test_queries=False)
    elif mode == "execute":
        session.update_settings(ai_allow_query_execution=True)
    session.install_quality_functions()
    # The default plan check must not evaluate this failing row-level cast.
    first = ("SELECT CAST(label AS INTEGER) FROM data" if mode == "default" else
             "SELECT value FROM dq_row_count(data)")
    second = "SELECT unknown_column FROM data"
    drafts, feedback = [], []

    catalogs = []

    def provider(request):
        if request.method == "GET":
            catalogs.append(request.url.path)
            return httpx.Response(200, json={"data": [{"id": "test", "context_length": 128_000}]})
        payload = json.loads(request.content)
        assert payload["max_tokens"] == (cap or 128_000)
        messages = payload["messages"]
        if drafts:
            feedback.append(messages[-1]["content"])
        detail = (second if not drafts else "SELECT id FROM data" if mode == "default" else
                  f"SELECT unknown_column_{len(drafts)} FROM data")
        drafts.append(detail)
        answer = (f"```sql\n{first}\n```\n```sql\n{detail}\n```\n"
                  '```json\n{"kind":"queries","titles":["Quality","Detail"]}\n```')
        return stream_response(completed(answer))

    monkeypatch.setattr(client, "create_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(provider)))
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot, "QC the table; one summary and one detail page")
        await app.workers.wait_for_complete()
        assert catalogs == (["/v1/models"] if cap is None else [])
        evidence = chat.context.query_checks
        assert not session.history
        stats = session.ai_usage()["chat"]
        assert stats["turns"] == 1 and stats["requests"] == len(drafts)
        assert stats["total_tokens"] == 10 * len(drafts)
        if mode == "off":
            assert evidence == {} and len(app.applied) == 1
            assert session.ai_usage()["chat"]["accepts"] == 1
            assert (stats["manual_accepts"], stats["auto_accepts"]) == (0, 1)
            assert drafts == [second]
            return
        assert evidence[second]["error"] and not evidence[second]["executed"]
        assert all(evidence[sql]["error"] in message and "Detail" in message
                   for sql, message in zip(drafts, feedback))
        if mode == "default":
            assert evidence[first] == {"prepared": True, "executed": False}
            # First repair passes; accept the complete batch without another request.
            assert drafts == [second, "SELECT id FROM data"]
            assert chat.status == "idle" and evidence[drafts[-1]]["prepared"]
            assert [q.body for q in app.applied[0].queries] == [first, drafts[-1]]
            assert session.ai_usage()["chat"]["accepts"] == 1
            assert (stats["manual_accepts"], stats["auto_accepts"]) == (0, 1)
        else:
            assert evidence[first]["executed"] and evidence[first]["row_count"] == 1
            # Two different failed repairs; never automatically accept any of them.
            assert len(drafts) == 3 and len(feedback) == 2 and not app.applied
            assert chat.status == "error" and "Detail" in chat.query_warning
            assert not app.ai_chats.apply(chat, app.panel, automatic=True)
            assert app.query_one("#editor", TextArea).text == "SELECT 1"
            apply = app.panel.query_one("#ai-apply", Button)
            assert not apply.disabled
            apply.focus()
            await pilot.press("enter")
            assert [q.body for q in app.applied[0].queries] == [first, drafts[-1]]
            assert not session.history
            assert session.ai_usage()["chat"]["accepts"] == 1
            counts = session.ai_usage()["chat"]
            assert (counts["manual_accepts"], counts["auto_accepts"]) == (1, 0)


@async_test
async def test_unusable_repair_preserves_last_query_for_manual_edit(session, monkeypatch):
    session.update_settings(ai_auto_accept=True)
    draft = "SELECT 'unterminated"
    answers = iter([f"```sql\n{draft}\n```", "No replacement."])

    async def provider(config, messages, tools, callback, *, max_output_tokens, on_usage, guard_result):
        answer = next(answers, None)
        if answer is None:
            # Even a provider ignoring the empty tool list cannot save a function.
            await callback("save_function", {"name": "unrequested", "original_name": None,
                           "parameters": [], "description": "", "body": "SELECT 1"})
            pytest.fail("Repair was allowed to invoke a tool")
        messages.append({"role": "assistant", "content": answer})
        yield AIEvent("text", answer)

    monkeypatch.setattr(client, "run_turn", provider)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot)
        await app.workers.wait_for_complete()
        assert chat.status == "error" and chat.query_warning and not app.applied
        assert "unrequested" not in session.functions_for() and not chat.context.query_checks
        app.panel.query_one("#ai-apply", Button).focus()
        await pilot.press("enter")
        assert app.query_one("#editor", TextArea).text == draft
        assert not session.history and not chat.save_error


@async_test
async def test_hover_conversation_tab_paints_literal_details(session):
    app = ConversationHost(session)
    app.TOOLTIP_DELAY = 0.01
    async with app.run_test(size=(90, 36), tooltips=True) as pilot:
        app.panel.action_clear()
        chat = app.panel.chat
        chat.title = "[dim]Q4 orders[/]"
        app.ai_chats.changed(chat)
        await pilot.pause()
        tab = app.query_one(ConversationTab)
        for widget, offset in ((tab, (1, tab.region.height - 1)),
                               (tab.query_one(".conversation-select"), (1, 0))):
            await pilot.hover(widget, offset=offset)
            await pilot.pause(0.1)
            tip = app.screen.query_one(Tooltip)
            assert tip.display
            x, y = tip.content_region.offset
            assert app.screen.get_widget_at(x, y)[0] is tip
            assert f"{chat.title} · {chat.label}" in tip.render_line(0).text
            style = app.screen.get_style_at(x, y)
            assert style.color != style.bgcolor


@async_test
async def test_last_conversation_replaced_without_adding_empty_history(session, monkeypatch):
    monkeypatch.setattr(client, "run_turn", lambda *a, **kw: pytest.fail("Chat navigation sent a request"))
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        app.panel.open()
        composer = app.query_one("#ai-input", TextArea)
        original = app.panel.chat
        # Even an otherwise blank chat can have an intentional reasoning override.
        app.panel.action_reasoning()
        await pilot.pause()
        app.screen.query_one("#chat-thinking-level", Select).value = ""
        app.screen.query_one("#chat-reasoning-save", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert await pilot.click(f"#conversation-{original.id} .conversation-close")
        await pilot.pause()
        assert original.closed and session.load_chat(original.id)["thinking_level"] == ""
        for key in ("ctrl+w", "delete"):
            blank = app.panel.chat
            assert blank is not original and not blank.input and blank.thinking_level is None
            assert composer.has_focus and not app.panel.query_one("#ai-send", Button).disabled
            app.query_one(f"#conversation-{blank.id} .conversation-select", Button).focus()
            await pilot.press(key)
            await pilot.pause()
            assert app.panel.chat.id != blank.id and len(app.query(ConversationTab)) == 1
            assert set(session.load_chats()) == {original.id}
        assert composer.has_focus
        await pilot.press("n", "e", "w")
        drafted = app.panel.chat
        assert drafted.input == composer.text == "new"
        assert await pilot.click("#conversation-history")
        options = app.screen.query_one(DeleteOptionList)
        options.highlighted = options.get_option_index(original.id)
        await pilot.press("enter")
        await pilot.pause()
        assert app.panel.chat is original and not original.closed and composer.has_focus
        assert composer.text == "" and session.load_chat(drafted.id)["input"] == "new"
        assert not app.applied and not session.history


@async_test
async def test_last_function_tab_stays_on_function_and_pane_reopens_for_query(session, monkeypatch):
    monkeypatch.setattr(client, "run_turn", lambda *a, **kw: pytest.fail("Chat navigation sent a request"))
    app = DataPugApp(session)
    async with app.run_test(size=(150, 55)) as pilot:
        app.editor.load_text("SELECT 17")
        identity = app._document_identity
        app.action_ai()
        await pilot.press("q")
        query_chat = app.ai_panel.chat
        app.action_query_to_fn()
        app.action_ai()
        await pilot.press("f")
        function_chat = app.ai_panel.chat
        assert function_chat.target_key != query_chat.target_key
        assert await pilot.click(f"#conversation-{function_chat.id} .conversation-close")
        await pilot.pause()
        fresh = app.ai_panel.chat
        composer = app.query_one("#ai-input", TextArea)
        assert fresh.id != function_chat.id and fresh.target_key == function_chat.target_key
        assert app.function_mode and composer.has_focus and not composer.text
        assert app.query_one("#fn-body", TextArea).text == "SELECT 17"
        assert session.load_chat(function_chat.id)["input"] == "f" and query_chat.input == "q"
        await pilot.press("g")
        app.action_workspace()
        assert app.ai_panel.chat is query_chat and composer.text == "q"
        await pilot.pause()
        assert await pilot.click("#assistant-close")
        await pilot.pause()
        assert not app.query_one("#assistant-slot").display and app.editor.has_focus
        await pilot.press("ctrl+j")
        await pilot.pause()
        assert app.ai_panel.display and app.ai_panel.chat is query_chat and composer.text == "q"
        assert app.query_one(ConversationTabs).has_focus
        assert not fresh.closed and session.load_chat(fresh.id)["input"] == "g"
        assert app._document_identity == identity and app.editor.text == "SELECT 17" and not session.history


@async_test
async def test_runs_does_not_own_conversation_turn_or_draft(session, monkeypatch):
    session.update_settings(ai_auto_accept=True, ai_test_queries=False)
    started, release = asyncio.Event(), asyncio.Event()

    async def provider(config, messages, tools, callback, **kwargs):
        started.set()
        await release.wait()
        answer = "```sql\nSELECT 7\n```"
        messages.append({"role": "assistant", "content": answer})
        yield AIEvent("text", answer)

    monkeypatch.setattr(client, "run_turn", provider)
    app = DataPugApp(session)
    async with app.run_test(size=(150, 55)) as pilot:
        app.editor.load_text("SELECT 1")
        await pilot.press("alt+3", "ctrl+enter")
        assert app.runs_panel.is_on_screen and not app.ai_chats.chats and not session.load_chats()
        assert not session.pane_visibility["ai"] and not session.history
        assert await pilot.click("#sidebar-conversations")
        composer = app.ai_panel.query_one("#ai-input", TextArea)
        composer.load_text("Show seven")
        composer.focus()
        await pilot.press("enter")
        await asyncio.wait_for(started.wait(), 2)
        chat = app.ai_panel.chat
        composer.load_text("Keep this follow-up draft")
        assert await pilot.click("#sidebar-runs")
        assert app.runs_panel.is_on_screen and not app.ai_panel.display
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert chat.unread and chat.proposal is not None and app.editor.text == "SELECT 1"
        assert app.runs_panel.is_on_screen and not session.history
        assert await pilot.click("#assistant-close")
        assert session.pane_visibility["ai"] and not app.query_one("#assistant-slot").display
        await pilot.press("ctrl+j")
        assert app.ai_panel.chat is chat and not chat.unread and composer.is_on_screen
        assert app.query_one(ConversationTabs).has_focus and composer.text == "Keep this follow-up draft"
        assert len(app.ai_chats.chats) == 1 and app.editor.text == "SELECT 1"


@async_test
async def test_switch_close_reopen_preserves_running_request_and_drafts(session, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def provider(config, messages, tools, callback, *, max_output_tokens, on_usage, guard_result):
        started.set()
        await release.wait()
        answer = "```sql\nSELECT 2\n```"
        messages.append({"role": "assistant", "content": answer})
        yield AIEvent("text", answer)

    monkeypatch.setattr(client, "run_turn", provider)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        first = await send(app, pilot)
        await asyncio.wait_for(started.wait(), 2)
        generation, worker = first.generation, first.worker
        composer = app.panel.query_one("#ai-input", TextArea)
        composer.load_text("Keep this follow-up draft")
        await pilot.pause(app.query_one("#conversation-new", Button).active_effect_duration)
        await pilot.click("#conversation-new")
        await pilot.pause()
        second = app.panel.chat
        assert second.id != first.id
        assert first.input == "Keep this follow-up draft"
        await pilot.click(f"#conversation-{first.id} .conversation-select")
        assert app.panel.chat_id == first.id and composer.text == first.input
        await pilot.click(f"#conversation-{first.id} .conversation-close")
        await pilot.pause()
        assert first.closed and first.id in app.ai_chats.chats
        assert first.worker is worker and first.generation == generation
        assert not app.query(f"#conversation-{first.id}")
        assert app.panel.chat is second and app.panel.display and composer.has_focus
        assert len(app.ai_chats.chats) == 2
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert first.status == "idle" and first.unread and first.closed
        assert not app.applied and session.load_chats()[first.id]["closed"]
        restored = AIChats(app, session).chats[first.id]
        assert restored.closed and restored.transcript == first.transcript
        await pilot.click("#conversation-history")
        options = app.screen.query_one(DeleteOptionList)
        options.highlighted = options.get_option_index(first.id)
        options.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert app.panel.chat_id == first.id and not first.closed
        assert composer.text == "Keep this follow-up draft"
        assert "SELECT 2" in str(app.panel.query_one("#ai-transcript", Static).content)
        assert not app.panel.query_one("#ai-apply", Button).disabled
        editor = app.query_one("#editor", TextArea)
        editor.load_text("SELECT 99")
        app.panel.target_changed()
        await pilot.pause()
        assert app.panel.query_one("#ai-apply", Button).disabled
        assert not app.ai_chats.apply(first, app.panel)
        editor.load_text("SELECT 1")
        app.panel.target_changed()
        composer.focus()
        await pilot.press("escape")
        await pilot.pause()
        assert not app.panel.display and not first.closed
        assert app.query(f"#conversation-{first.id}")
        await pilot.click(f"#conversation-{first.id} .conversation-select")
        await pilot.click("#ai-apply")
        assert app.applied[0].body == "SELECT 2"


@async_test
async def test_narrow_keyboard_history_delete_and_source_isolation(session):
    app = ConversationHost(session)
    async with app.run_test(size=(42, 36)) as pilot:
        for index in range(4):
            app.query_one(ConversationTabs).focus()
            await pilot.press("ctrl+n")
            app.panel.chat.title = f"Conversation {index} with a long readable name"
            app.ai_chats.changed(app.panel.chat)
        current = app.panel.chat
        foreign = app.ai_chats.create(AITarget(("another-source", "page"), "elsewhere", "SELECT 1"))
        await pilot.pause()
        tabs = app.query_one(ConversationTabs)
        assert len(tabs.query(ConversationTab)) == 4
        assert not tabs.query(f"#conversation-{foreign.id}")
        tabs.focus()
        await pilot.press("end")
        oldest = tabs._focused_tab().chat_id
        await pilot.press("enter")
        assert app.panel.chat_id == oldest
        tabs.focus()
        await pilot.press("home", "delete")
        await pilot.pause()
        assert current.closed
        await pilot.click("#conversation-history")
        assert isinstance(app.screen, ConversationHistory)
        options = app.screen.query_one(DeleteOptionList)
        assert options.option_count == 4
        options.highlighted = options.get_option_index(current.id)
        options.focus()
        await pilot.press("delete")
        await pilot.pause()
        assert current.id not in app.ai_chats.chats
        assert current.id not in session.load_chats()
        assert foreign.id in app.ai_chats.chats
        await pilot.press("escape")
        assert not isinstance(app.screen, ConversationHistory)




@async_test
async def test_revoking_history_cancels_only_its_waiting_workspace(session, monkeypatch):
    started = asyncio.Event()

    async def waiting(config, messages, tools, callback, **kwargs):
        assert "query_history" in {tool["function"]["name"] for tool in tools}
        started.set()
        await asyncio.Event().wait()
        yield AIEvent("text", "unreachable")

    session.set_chat_history_access(True)
    monkeypatch.setattr(client, "run_turn", waiting)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot)
        await asyncio.wait_for(started.wait(), 3)
        app.ai_chats.cancel_history_reads("other-workspace")
        assert chat.worker is not None
        session.set_chat_history_access(False)
        app.ai_chats.cancel_history_reads(session.source_key())
        assert chat.status == "cancelled" and chat.worker is None
        assert not chat.proposal and not chat.messages


@pytest.mark.parametrize("revoke", ["pending", "replay"])
@async_test
async def test_history_revocation_blocks_dispatch_and_quoted_replay(session, monkeypatch, revoke):
    marker = "synthetic_history_literal"
    assert session.run(f"SELECT '{marker}'").ok
    session.set_chat_history_access(True)
    payloads = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(404)
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            return stream_response(event(delta(tools=[tool_call("query_history", "{}", id="h")],
                                               finish="tool_calls")), b"data: [DONE]\n\n")
        assert marker in request.content.decode()
        return stream_response(completed(f"The prior SQL contained {marker}."))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    if revoke == "pending":
        original_tool = AIContext.call_tool

        async def revoke_after_read(context, name, arguments):
            receipt = await original_tool(context, name, arguments)
            assert name == "query_history" and marker in receipt
            session.set_chat_history_access(False)
            return receipt

        monkeypatch.setattr(AIContext, "call_tool", revoke_after_read)

    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot, "Describe my recent SQL")
        await app.workers.wait_for_complete()
        assert "query_history" in {tool["function"]["name"] for tool in payloads[0]["tools"]}
        assert marker not in json.dumps(payloads[0])
        if revoke == "replay":
            assert chat.status == "idle" and marker in chat.messages[-1]["content"]
            session.set_chat_history_access(False)
            assert app.ai_chats.start(chat, app.target(), "Continue")
            await app.workers.wait_for_complete()
        assert len(payloads) == (2 if revoke == "replay" else 1)
        assert chat.status == "error" and "new chat" in chat.status_text.lower()
        assert not chat.proposal and not app.applied


@async_test
async def test_actual_tool_stages_and_retry_status_without_timers(session, monkeypatch):
    session.set_chat_history_access(True)
    retrying, release = asyncio.Event(), asyncio.Event()
    observed = []
    original_tool = AIContext.call_tool
    app = ConversationHost(session)

    async def inspect_tool(context, name, arguments):
        chat = app.panel.chat
        observed.append((name, chat.stage, chat.status_text))
        return await original_tool(context, name, arguments)

    async def provider(config, messages, tools, callback, *, max_output_tokens, on_usage, guard_result):
        yield AIEvent("status", "Retrying AI request in 1s (2/3).")
        retrying.set()
        await release.wait()
        for name in ("schema", "query_history", "functions", "validate_sql"):
            await callback(name, {"text": "SELECT 2"} if name == "validate_sql" else {})
            assert app.panel.chat.status_text == stage_saying("generating", 1)
        answer = "```sql\nSELECT 2\n```"
        yield AIEvent("text", answer)
        messages.append({"role": "assistant", "content": answer})

    monkeypatch.setattr(AIContext, "call_tool", inspect_tool)
    monkeypatch.setattr(client, "run_turn", provider)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot)
        await asyncio.wait_for(retrying.wait(), 2)
        assert chat.status_text == "Retrying AI request in 1s (2/3)."
        await pilot.pause()
        assert chat.status_text == "Retrying AI request in 1s (2/3)."
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert [(name, stage) for name, stage, _ in observed] == [
            (stage, stage) for stage in ("schema", "query_history", "functions", "validate_sql")]
        assert all(text == stage_saying(name, 1) for name, _, text in observed)
        assert chat.status == "idle" and chat.proposal.body == "SELECT 2"
        assert not app.applied and not session.history


@async_test
async def test_cancel_and_provider_error_remain_honest(session, monkeypatch):
    started = asyncio.Event()

    async def pending(config, messages, tools, callback, *, max_output_tokens, on_usage, guard_result):
        on_usage("request", None)
        started.set()
        await asyncio.Event().wait()
        yield AIEvent("text", "unreachable")

    monkeypatch.setattr(client, "run_turn", pending)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot)
        await asyncio.wait_for(started.wait(), 2)
        assert chat.status_text == stage_saying("general", 1)
        generation = chat.generation
        await pilot.click("#ai-cancel")
        await pilot.pause()
        assert chat.status == "cancelled" and "Cancelled" in chat.status_text
        app.ai_chats.set_stage(chat, "schema", generation)
        assert "Cancelled" in chat.status_text
        assert chat.proposal is None and not app.applied
        assert session.ai_usage()["chat"]["requests"] == 1
        assert session.ai_usage()["chat"]["usage_requests"] == 0

        async def failing(config, messages, tools, callback, *, max_output_tokens, on_usage, guard_result):
            raise client.AIError("The AI connection failed. Retry manually.")
            yield AIEvent("text", "unreachable")

        monkeypatch.setattr(client, "run_turn", failing)
        await send(app, pilot, "Try a new conversation")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.panel.chat.status == "error"
        assert "The AI connection failed. Retry manually." in app.panel.chat.status_text
        assert not app.applied


@async_test
async def test_provider_roundtrip_revokes_chat_tools_and_redacts_headers(session, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    session.update_settings(ai=replace(session.ai_config, headers="X-Device: synthetic-header-secret"))

    async def provider(config, messages, tools, callback, *, max_output_tokens, on_usage, guard_result):
        yield AIEvent("diagnostic", "Gateway echoed synthetic-header-secret")
        started.set()
        await release.wait()
        await callback("schema", {})
        answer = "```sql\nSELECT 99\n```"
        messages.append({"role": "assistant", "content": answer})
        yield AIEvent("text", answer)

    monkeypatch.setattr(client, "run_turn", provider)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot)
        await asyncio.wait_for(started.wait(), 2)
        assert "synthetic-header-secret" not in chat.diagnostics.text
        original = session.active_ai_provider
        session.save_ai_provider("Another provider", session.ai_config, remember=False)
        session.select_ai_provider(original)
        release.set()
        try:
            await app.workers.wait_for_complete()
        except WorkerCancelled:
            pass
        await pilot.pause()
        assert chat.status == "cancelled"
        assert chat.proposal is None and not app.applied
        assert "SELECT 99" not in chat.transcript
        assert app.query_one("#editor", TextArea).text == "SELECT 1"


@async_test
async def test_chat_reasoning_override_restores_and_does_not_mutate_provider_defaults(session, monkeypatch):
    session.update_settings(ai=replace(session.ai_config, thinking_level="high", reasoning_effort="medium"),
                            ai_test_queries=False)
    observed = []

    async def provider(config, messages, tools, callback, *, max_output_tokens, on_usage, guard_result):
        observed.append((config.thinking_level, config.reasoning_effort))
        on_usage("request", None)
        on_usage("usage", client.AIUsage(2, 3, 5))
        answer = "```sql\nSELECT 2\n```"
        messages.append({"role": "assistant", "content": answer})
        yield AIEvent("text", answer)

    monkeypatch.setattr(client, "run_turn", provider)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        app.panel.action_clear()
        chat = app.panel.chat
        assert chat.thinking_level is chat.reasoning_effort is None
        app.panel.action_reasoning()
        await pilot.pause()
        app.screen.query_one("#chat-thinking-level", Select).value = ""
        app.screen.query_one("#chat-reasoning-effort", Select).value = "inherit"
        app.screen.query_one("#chat-reasoning-save", Button).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert chat.thinking_level == "" and chat.reasoning_effort is None
        assert session.load_chat(chat.id)["thinking_level"] == ""
        assert Session(data_dir=session.storage_path.parent).load_chat(chat.id)["reasoning_effort"] is None
        composer = app.panel.query_one("#ai-input", TextArea)
        composer.load_text("Show one value")
        composer.focus()
        await pilot.press("enter")
        assert app.panel.chat is chat
        await app.workers.wait_for_complete()
        assert observed == [("", "medium")]
        assert session.ai_config.thinking_level == "high"
        assert app.ai_chats.apply(chat, app.panel)
        assert not app.ai_chats.apply(chat, app.panel)
        assert session.ai_usage()["chat"]["accepts"] == 1
        assert session.ai_usage()["chat"]["total_tokens"] == 5
        app.panel.action_usage()
        await pilot.pause()
        text = str(app.screen.query_one("#ai-usage-counts", Static).content)
        assert "1 turns · 1 requests · 1 accepts" in text
        assert "Total 5 (1/1 requests)" in text
        await pilot.press("escape")


@pytest.mark.parametrize("finish", ["stop", "length", "client_limit"])
@async_test
async def test_streamed_dataset_batch_after_schema_and_clarification(session, monkeypatch, finish):
    session.update_settings(ai_test_queries=False, ai_auto_accept=True)
    if finish == "client_limit":
        monkeypatch.setattr(client, "MAX_CHAT_STREAM_BYTES", client.MAX_RESPONSE_BYTES)
    datasets = session.sources[session.active_id].datasets
    wide = tuple(ColumnDef(f"unrelated_col_{n}", "character varying") for n in range(200))
    datasets.update({f"unrelated_table_{n}": {"columns": wide} for n in range(45)})
    datasets["changes"] = {"columns": (ColumnDef("application_id", "integer"), ColumnDef("stage", "text"))}
    first = "SELECT id FROM data"
    second = "SELECT application_id, stage FROM changes"
    prefix = f"```sql\n{first}\n```\n```sql\nSELECT application_id, "
    suffix = 'stage FROM changes\n```\n```json\n{"kind":"queries","titles":["Summary","Changes"]}\n```'
    done = b"data: [DONE]\n\n"

    def tool_response(*calls):
        return stream_response(event(delta(tools=calls, finish="tool_calls")), done)

    requests = []
    waiting = asyncio.Event()
    ask = AIChats._ask_user

    async def track_question(manager, *args):
        waiting.set()
        return await ask(manager, *args)

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "test", "max_model_len": 131_072}]})
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["stream"] is True and payload["max_tokens"] == 131_072
        assert "finish every\nrequested SQL block" in payload["messages"][0]["content"]
        number = len(requests)
        if number == 1:
            return tool_response(tool_call(id="inventory"))
        if number == 2:
            result = payload["messages"][-1]["content"]
            assert "unrelated_col_" not in result and len(result) < 4096
            return tool_response(tool_call(arguments='{"table":"data"}', id="summary"),
                                 tool_call(arguments='{"table":"changes"}', index=1, id="changes"))
        if number == 3:
            results = payload["messages"][-2:]
            assert [item["tool_call_id"] for item in results] == ["summary", "changes"]
            assert [[column["name"] for column in json.loads(item["content"])["tables"][0]["columns"]]
                    for item in results] == [["id", "label"], ["application_id", "stage"]]
            return tool_response(tool_call("ask_user", json.dumps({
                "question": "Include all stages?", "options": [{"label": "All"}, {"label": "Interviews only"}],
            }), id="question"))
        assert number == 4, "A cutoff must not start another provider request"
        assert json.loads(payload["messages"][-1]["content"]) == {"answer": "All"}
        if finish == "length":
            return stream_response(event(delta(prefix)), event(delta(finish="length")), done)
        # Reasoning/metadata in the SSE envelope can exceed the old 1 MiB cap
        # midway through a small visible answer. It must not enter the draft/log.
        frame = delta()
        frame["id"] = "chunk-id"
        frame["choices"][0]["delta"]["reasoning_content"] = "hidden-reasoning-" * 24
        overhead = event(frame) * 3000
        assert len(overhead) > client.MAX_RESPONSE_BYTES
        return stream_response(event(delta(prefix)), overhead, completed(suffix))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), timeout=config.timeout))
    monkeypatch.setattr(AIChats, "_ask_user", track_question)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot, "Make summary and change datasets for a dashboard")
        await asyncio.wait_for(waiting.wait(), 3)
        assert chat.question is not None and not session.busy
        assert app.ai_chats.answer_question(chat, "All")
        await app.workers.wait_for_complete()
        assert len(requests) == 4 and not session.history and not session.busy
        if finish == "stop":
            assert chat.status == "idle" and len(app.applied) == 1
            assert [(q.title, q.body) for q in app.applied[0].queries] == [("Summary", first), ("Changes", second)]
            assert "hidden-reasoning" not in chat.diagnostics.text
        else:
            assert chat.status == "error"
            reason = "finish_reason=length" if finish == "length" else "DataPug's response size limit"
            assert reason in chat.status_text and reason in chat.diagnostics.text
            assert chat.proposal is None and not app.applied and not app.ai_chats.apply(chat, app.panel)
            assert app.query_one("#editor", TextArea).text == "SELECT 1"
            assert prefix not in chat.transcript and prefix in chat.diagnostics.text
            assert "Completed clarification answers were retained" in chat.messages[-1]["content"]
            assert json.loads(chat.messages[-2]["content"]) == {"answer": "All"}


@async_test
async def test_queued_reads_rechecked_after_user_question_before_dispatch(session, monkeypatch):
    session.update_settings(ai_allow_sample_data=True, ai_allow_query_execution=True)
    app = ConversationHost(session)
    arrived = asyncio.Event()
    pending = AIChats._ask_user

    async def question(manager, *args):
        arrived.set()
        return await pending(manager, *args)

    payloads = []
    def respond(request):
        if request.method == "GET":
            return httpx.Response(404)
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            calls = [tool_call("sample_rows", '{"table":"data"}', id="sample"),
                     tool_call("schema", '{"table":"data"}', index=1, id="schema"),
                     tool_call("test_query", '{"text":"SELECT label FROM data"}', index=2, id="query"),
                     tool_call("ask_user", json.dumps({"question": "Which?", "options": [
                         {"label": "First"}, {"label": "Last"}]}), index=3, id="ask")]
            return stream_response(event(delta(tools=calls, finish="tool_calls")), b"data: [DONE]\n\n")
        return stream_response(completed("Finished."))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(AIChats, "_ask_user", question)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot)
        await asyncio.wait_for(arrived.wait(), 3)
        assert len(payloads) == 1 and chat.question is not None
        session.update_settings(ai_allow_sample_data=False, ai_allow_schema_refreshes=False)
        assert app.ai_chats.answer_question(chat, "First")
        await app.workers.wait_for_complete()
        assert len(payloads) == 2 and chat.status == "idle"
        receipts = {m["tool_call_id"]: json.loads(m["content"]) for m in payloads[1]["messages"] if m["role"] == "tool"}
        assert set(receipts["sample"]) == set(receipts["schema"]) == {"error"}
        assert "disabled" in receipts["sample"]["error"] and "disabled" in receipts["schema"]["error"]
        assert receipts["query"]["executed"] and receipts["query"]["row_count"] > 0 and "rows" not in receipts["query"]
        assert receipts["ask"] == {"answer": "First"}


@async_test
async def test_streamed_key_never_reaches_chat_widgets_proposal_or_storage(session, monkeypatch):
    session.update_settings(ai_auto_accept=True, ai_test_queries=False)
    secret = session.ai_config.api_key
    prefix = "```sql\nSELECT '"
    def respond(request):
        if request.method == "GET":
            return httpx.Response(404)
        return stream_response(event(delta(prefix + secret[:4])), event(delta(secret[4:])), completed("'\n```"))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    app = ConversationHost(session)
    drawn = []
    draw = AIPanel._draw_chat
    def observe(panel):
        draw(panel)
        if panel.chat:
            drawn.append(panel.chat.partial)

    monkeypatch.setattr(AIPanel, "_draw_chat", observe)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot)
        await app.workers.wait_for_complete()
        assert prefix in drawn and all(secret[:4] not in text for text in drawn)
        assert chat.status == "error" and "credential" in chat.status_text and not chat.proposal
        assert not app.applied and not chat.messages
        assert secret not in chat.diagnostics.text + chat.transcript + str(app.query_one("#ai-transcript", Static).content)
        assert secret not in json.dumps(session.load_chats())
        assert await pilot.click("#ai-logs")
        view = app.screen.query_one("#ai-log-text", TextArea)
        assert view.read_only and "Turn 1 started" in view.text and secret not in view.text
        assert await pilot.click("#ai-log-refresh")
        assert await pilot.click("#ai-log-copy")
        assert app.clipboard == view.text and "Turn 1 started" in app.clipboard and secret not in app.clipboard
        await pilot.press("escape")
        assert not app.applied and not session.history


@async_test
async def test_rejected_move_steering_supersedes_delayed_response(session, monkeypatch):
    from datapug.ai.dbt_move import requested_file_move

    session.update_settings(ai_auto_accept=True, ai_test_queries=False)
    started, release = asyncio.Event(), asyncio.Event()
    async def provider(config, messages, tools, callback, **options):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            pass  # A delayed completion still must not publish against this generation.
        text = "```sql\nSELECT 99\n```"
        messages.append({"role": "assistant", "content": text})
        yield AIEvent("text", text)

    monkeypatch.setattr(client, "run_turn", provider)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot)
        await asyncio.wait_for(started.wait(), 2)
        generation = chat.generation
        def reject(target, *, ask_user, save_guard, user_request):
            requested_file_move(user_request, "models/orders.sql")
            pytest.fail("Compound move should be rejected")

        monkeypatch.setattr(app, "dbt_ai_context", reject, raising=False)
        target = replace(app.target(), dbt_home="project")
        assert not app.ai_chats.start(chat, target, "Move this file into models/survey and move models/a.py into models/old")
        assert chat.generation != generation and chat.worker is None
        release.set()
        try:
            await app.workers.wait_for_complete()
        except WorkerCancelled:
            pass
        assert app.query_one("#editor", TextArea).text == "SELECT 1"
        assert not app.applied and not chat.proposal and "SELECT 99" not in chat.transcript


@pytest.mark.parametrize("authorize", [False, True])
@async_test
async def test_immediate_function_edit_requires_explicit_named_turn(session, tmp_path, monkeypatch, authorize):
    session.update_settings(ai_auto_accept=False)
    session.save_fn("by_id", "", "SELECT 1", "Original")
    requests = []
    def respond(request):
        if request.method == "GET":
            return httpx.Response(404)
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            assert ("save_function" in [t["function"]["name"] for t in payload["tools"]]) == authorize
            args = json.dumps({"name": "by_id", "original_name": "by_id", "parameters": [],
                               "body": "SELECT 2", "description": "Edited"})
            return stream_response(event(delta(tools=[tool_call("save_function", args)], finish="tool_calls")),
                                   b"data: [DONE]\n\n")
        assert json.loads(payload["messages"][-1]["content"])["saved"] == authorize
        return stream_response(completed("Finished."))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot, "Save function by_id" if authorize else "Review by_id. Preview edits only.")
        await app.workers.wait_for_complete()
        assert len(requests) == 2 and chat.status == "idle"
        assert not app.applied and not session.history
        assert app.query_one("#editor", TextArea).text == "SELECT 1"
    restored = Session(session.sources, data_dir=tmp_path / "chat-state")
    assert restored.functions_for()["by_id"].body == ("SELECT 2" if authorize else "SELECT 1")


@async_test
async def test_draft_containing_configured_credential_is_not_persisted_or_sent(session, monkeypatch):
    monkeypatch.setattr(client, "create_client", lambda _: pytest.fail("Credential-bearing prompt was dispatched"))
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        secret = session.ai_config.api_key
        chat = await send(app, pilot, "Do not send " + secret)
        app.panel._flush_chat()
        assert not chat.worker and not chat.transcript and "credential" in chat.status_text
        assert "credential" in chat.save_error and secret not in json.dumps(session.load_chats())


@pytest.mark.parametrize("away", ["modal", "closed", "other_chat"])
@async_test
async def test_background_chat_stages_but_cannot_save_or_auto_apply(session, monkeypatch, away):
    session.update_settings(ai_auto_accept=True, ai_test_queries=False)
    started, release = asyncio.Event(), asyncio.Event()
    receipts = []

    async def provider(config, messages, tools, callback, **kwargs):
        started.set()
        await release.wait()
        receipts.append(json.loads(await callback("save_function", {
            "name": "saved", "original_name": None, "parameters": [], "description": "", "body": "SELECT 7"})))
        answer = "```sql\nSELECT 7\n```"
        messages.append({"role": "assistant", "content": answer})
        yield AIEvent("text", answer)

    monkeypatch.setattr(client, "run_turn", provider)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        panel = app.panel
        chat = await send(app, pilot, "Save function saved")
        await asyncio.wait_for(started.wait(), 2)
        if away == "modal":
            panel.action_logs()
        elif away == "closed":
            assert await pilot.click(f"#conversation-{chat.id} .conversation-close")
            assert panel.chat is not chat and panel.display and panel.query_one("#ai-input").has_focus
        else:
            panel.action_clear()
        await pilot.pause()
        release.set()
        await app.workers.wait_for_complete()
        assert receipts and not receipts[0]["saved"] and "saved" not in session.functions_for()
        assert chat.proposal is not None and not app.applied and not session.history
        assert not app.ai_chats.apply(chat, panel)
        if away == "modal":
            await pilot.press("escape")
        panel.select_chat(chat.id)
        await pilot.pause()
        assert app.ai_chats.apply(chat, panel)
        assert app.applied[0].body == "SELECT 7"


@async_test
async def test_ai_works_without_open_page_and_stays_open_across_page_switches(session, monkeypatch):
    session.update_settings(ai_auto_accept=False, ai_test_queries=False)
    seen_systems = []
    replies = iter([
        "```sql\nSELECT 42 AS answer\n```",
        "That page looks good.",
        '```sql\nSELECT 1 AS ok\n```\n```json\n{"kind":"function","original_name":null,"name":"always_one","description":"Returns one","parameters":[],"arguments":""}\n```',
        "Legacy chat works without a page.",
    ])

    async def provider(config, messages, tools, callback, **kwargs):
        seen_systems.append(messages[0]["content"])
        answer = next(replies)
        messages.append({"role": "assistant", "content": answer})
        yield AIEvent("text", answer)

    monkeypatch.setattr(client, "run_turn", provider)
    # Seed a legacy page-scoped workspace chat whose page no longer exists.
    legacy_id = "legacy-chat-id"
    session.save_chat(legacy_id, {
        "target_key": json.dumps(["workspace", session.source_key(), "deleted-old-page"]),
        "title": "Legacy chat", "messages": [], "transcript": "", "input": "", "turns": 0,
        "visible": False, "selected": False, "closed": False, "status": "idle",
        "status_text": "", "unread": False,
    })

    app = DataPugApp(session)
    async with app.run_test(size=(150, 55)) as pilot:
        # Close the default page so NO page is open.
        app.action_close_dbt_file()
        await pilot.pause()
        assert app._document_identity == ""
        assert app.editor.read_only

        # Open AI assistant with no open page: never blocked by "Open a page before using the assistant."
        app.action_ai()
        await pilot.pause()
        panel = app.ai_panel
        assert panel.display
        status = str(panel.query_one("#ai-status", Static).content)
        assert "Open a page before using the assistant" not in status
        assert not panel.query_one("#ai-send", Button).disabled
        assert "none (workspace)" in str(panel.query_one("#ai-target", Static).content)

        # Send a SQL request with no open page: proposal previews in #ai-proposal and Apply opens a new page.
        panel.action_clear()
        await pilot.pause()
        chat = panel.chat
        assert chat is not None
        composer = panel.query_one("#ai-input", TextArea)
        composer.load_text("Give me the answer")
        panel.action_send()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert chat.status == "idle" and chat.proposal is not None, chat.status_text
        assert "No editor page is currently open" in seen_systems[-1]
        proposal_view = panel.query_one("#ai-proposal", TextArea)
        assert proposal_view.display and "SELECT 42 AS answer" in proposal_view.text
        assert not panel.query_one("#ai-apply", Button).disabled

        assert await pilot.click("#ai-apply")
        await pilot.pause()
        first_page = app._document_identity
        assert first_page != "" and app.editor.text == "SELECT 42 AS answer"
        assert not session.history

        # Switch to a new page: the exact same workspace chat stays open and receives the new page as extra context.
        app.action_new_query()
        await pilot.pause()
        second_page = app._document_identity
        assert second_page != first_page
        app.editor.load_text("SELECT 99 AS second_ctx")
        await pilot.pause()
        assert panel.chat is chat
        assert not panel.query_one("#ai-send", Button).disabled
        assert "Saved chat for another target" not in str(panel.query_one("#ai-status", Static).content)
        composer.load_text("Check this query")
        panel.action_send()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "SELECT 99 AS second_ctx" in seen_systems[-1]
        assert "optional extra context" in seen_systems[-1]

        # Deleting a page never deletes the workspace AI chat.
        app.delete_page(first_page)
        await pilot.pause()
        assert chat.id in app.ai_chats.chats

        # Close remaining page and save a proposed function with NO page open.
        app.action_close_dbt_file()
        await pilot.pause()
        assert app._document_identity == "" and panel.chat is chat
        composer.load_text("Create a helper function")
        panel.action_send()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not panel.query_one("#ai-apply", Button).disabled
        assert await pilot.click("#ai-apply")
        await pilot.pause()
        assert "always_one" in session.functions_for()
        assert app._document_identity == ""

        # Legacy page-scoped chat opens and works without jumping pages or requiring its deleted page.
        app.open_ai_chat(legacy_id)
        await pilot.pause()
        assert panel.chat_id == legacy_id and app._document_identity == ""
        assert not panel.query_one("#ai-send", Button).disabled
        composer.load_text("Continue legacy conversation")
        panel.action_send()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.ai_chats.chats[legacy_id].status == "idle"
        assert "Legacy chat works without a page." in app.ai_chats.chats[legacy_id].transcript


@async_test
async def test_ai_adopts_reconnected_source_mid_turn_and_source_menu_offers_reconnect(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from datapug.engine import DataSource
    from datapug.tui.app import _SourceAction
    from tests.test_dbt_exchange import project, put

    home = project(tmp_path)
    put(home, "models/orders.sql", "select 1 as id\n")
    sources_yml = put(home, "models/sources.yml", "version: 2\nsources: []\n")

    workspace_key = "postgres:127.0.0.1:5432/hr"
    disconnected = DataSource(
        id=workspace_key, display="hr · disconnected", doc="",
        kind="disconnected", dialect="postgres",
        connection_key="127.0.0.1:5432/hr", workspace_key=workspace_key,
    )
    session = Session({disconnected.id: disconnected}, data_dir=tmp_path / "reconnect-state")
    session.update_settings(ai=AIConfig("https://provider.invalid/v1", "test", "test-only-key"),
                            remember_ai_key=False, ai_auto_accept=False, ai_allow_schema_refreshes=True)

    started, reconnected = asyncio.Event(), asyncio.Event()
    tool_receipts = []

    async def provider(config, messages, tools, callback, **kwargs):
        started.set()
        await asyncio.wait_for(reconnected.wait(), 5)
        for table in ("flp", "emp_mentor", "exec_coaching"):
            receipt = json.loads(await callback("stage_dbt_source", {"schema": "staging", "table": table}))
            tool_receipts.append(receipt)
        schema_receipt = json.loads(await callback("schema", {"query": "flp"}))
        tool_receipts.append(schema_receipt)
        answer = "Staged staging.flp, staging.emp_mentor, and staging.exec_coaching in models/sources.yml."
        messages.append({"role": "assistant", "content": answer})
        yield AIEvent("text", answer)

    monkeypatch.setattr(client, "run_turn", provider)

    app = DataPugApp(session)
    async with app.run_test(size=(150, 55)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
        await pilot.pause()

        # Disconnected active source offers explicit "Reconnect current source" in the source menu.
        assert any(value is _SourceAction.RECONNECT for _, value in app._source_options())

        # Start an AI dbt turn while disconnected, then finish reconnecting the exact same source mid-turn.
        app.action_ai()
        await pilot.pause()
        composer = app.ai_panel.query_one("#ai-input", TextArea)
        composer.load_text('Add "flp", "emp_mentor", "exec_coaching" from staging as sources')
        app.ai_panel.action_send()
        await asyncio.wait_for(started.wait(), 5)

        live_source = DataSource(
            id="hr-live", display="hr", doc="",
            kind="postgres-live", dialect="postgres",
            con=SimpleNamespace(closed=False, info=SimpleNamespace(transaction_status=0)),
            connection_key="127.0.0.1:5432/hr", workspace_key=workspace_key,
            datasets={'"staging"."flp"': {"rows": None, "columns": (ColumnDef("id", "integer"),)}},
        )
        app._source_added(live_source, activate=False)
        reconnected.set()

        await app.workers.wait_for_complete()
        await pilot.pause()

        chat = app.ai_panel.chat
        assert chat is not None and chat.status == "idle", chat.status_text
        assert all("error" not in r for r in tool_receipts), tool_receipts
        assert tool_receipts[-1]["connected"] is True
        assert chat.proposal is not None and not app.query_one("#ai-apply", Button).disabled
        assert await pilot.click("#ai-apply")
        await pilot.pause()
        written = sources_yml.read_text(encoding="utf-8")
        assert "flp" in written and "emp_mentor" in written and "exec_coaching" in written
        assert not any(value is _SourceAction.RECONNECT for _, value in app._source_options())
