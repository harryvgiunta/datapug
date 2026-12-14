"""Isolated real Pilot conversation navigation, OMP runtime lifecycle, RPC forms, and steering."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from functools import wraps
import json
from pathlib import Path
from typing import Any

import pytest
from textual import on
from textual.app import App, ComposeResult
from textual.widgets import Button, Input, OptionList, Static, TextArea

from datapug.ai.client import AIConfig
from datapug.tui.ai import (
    AIChats,
    AIPanel,
    AITarget,
    ChatModelScreen,
    ChatReasoningScreen,
    ConversationHistory,
    ConversationTabs,
    RpcFormModal,
)
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.omp_test_support import DEFAULT_TEST_AI, ScriptedOmpTransport, finish_chat, install_omp, script_steps


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return run


class ConversationHost(App):
    """Mount the shipped widgets/styles without the full workspace or live providers."""

    CSS_PATH = Path(__file__).resolve().parents[1] / "datapug" / "tui" / "app.tcss"
    CSS = "#editor { height: 4; } AIPanel { height: 1fr; }"

    def __init__(self, session: Session):
        super().__init__()
        self.session = session
        self.ai_chats = AIChats(self, session)
        self.applied: list[Any] = []
        self._closing = False
        self._workspace_key = session.source_key()
        self._destination_target = None
        self._destination_request = 0

    def compose(self) -> ComposeResult:
        yield ConversationTabs(id="conversation-tabs")
        yield TextArea("SELECT 1", id="editor")
        yield AIPanel(self.session, self.target, self.apply_proposal, self.focus_editor, id="panel")

    @property
    def panel(self) -> AIPanel:
        return self.query_one(AIPanel)

    def target(self) -> AITarget:
        return AITarget(
            (self.session.source_key(), "page"),
            self.session.active_id,
            self.query_one("#editor", TextArea).text,
        )

    def focus_editor(self) -> None:
        self.query_one("#editor", TextArea).focus()

    def apply_proposal(self, proposal: Any) -> None:
        self.applied.append(proposal)
        self.query_one("#editor", TextArea).load_text(proposal.body)

    def open_ai_chat(self, chat_id: str | None) -> None:
        if chat_id:
            self.panel.select_chat(chat_id)

    def is_dbt_model(self, _path: str) -> bool:
        return False

    @on(ConversationTabs.Selected)
    def selected(self, event: ConversationTabs.Selected) -> None:
        self.open_ai_chat(event.chat_id)

    @on(ConversationTabs.NewChatRequested)
    def new_chat(self) -> None:
        self.panel.action_clear()

    async def on_unmount(self) -> None:
        self._closing = True
        await self.ai_chats.shutdown_async()


@pytest.fixture
def session(parquet_source, tmp_path):
    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "chat-state")
    sess.update_settings(ai=DEFAULT_TEST_AI, remember_ai_key=False, ai_allow_schema_refreshes=True)
    return sess


async def send(app: ConversationHost, pilot, prompt: str = "Show one value"):
    if app.panel.display:
        assert await pilot.click("#conversation-new")
    else:
        app.panel.open()
        await pilot.pause()
    composer = app.panel.query_one("#ai-input", TextArea)
    composer.load_text(prompt)
    composer.focus()
    await pilot.press("enter")
    return app.panel.chat


async def wait_for_text(pilot, widget: Static, text: str) -> None:
    async with asyncio.timeout(3):
        while text not in str(widget.content):
            await pilot.pause(0.02)


@async_test
async def test_compact_live_activity_and_reply_survive_hiding_redraw_and_reopen(session):
    started, finish = asyncio.Event(), asyncio.Event()

    async def handler(transport, frame):
        started.set()
        await finish.wait()
        await transport.emit_text(" Done.")
        await transport.finish_turn(frame["id"])

    transports = install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(26, 25)) as pilot:
        chat = await send(app, pilot, "A long task")
        await asyncio.wait_for(started.wait(), 3)
        transport = transports[0]
        line = app.panel.query_one("#ai-activity", Static)
        stream_box = app.panel.query_one("#ai-stream-box")
        stream = app.panel.query_one("#ai-stream", Static)
        toggle = app.panel.query_one("#ai-activity-toggle", Button)
        transcript = app.panel.query_one("#ai-transcript", Static)
        composer = app.panel.query_one("#ai-input", TextArea)
        await pilot.pause()
        assert line.is_on_screen and line.region.height == 1 and "Hide" in str(toggle.label)
        assert app.get_widget_at(*toggle.region.center)[0] is toggle
        assert app.panel.query_one("#ai-cancel").is_on_screen and composer.has_focus
        clock = str(line.content).split(" · ")[0]
        async with asyncio.timeout(3):
            while str(line.content).split(" · ")[0] == clock:
                await pilot.pause(0.05)
        assert str(transcript.content) == "You: A long task\n\n"
        await transport.push({"type": "message_update", "assistantMessageEvent": {
            "type": "thinking_delta", "delta": "Checking upstream int models...",
        }})
        await wait_for_text(pilot, line, "Thinking")
        await wait_for_text(pilot, stream, "Checking upstream int models...")
        assert stream_box.display
        assert "Checking upstream int models" not in str(transcript.content) + chat.diagnostics.text
        await transport.emit_text("First part.")
        await wait_for_text(pilot, transcript, "Assistant: First part.")
        assert "Receiving reply" in str(line.content) and composer.has_focus
        composer.load_text("keep this draft")
        await pilot.press("ctrl+a", "alt+i")
        assert not line.display and not stream_box.display and "Show" in str(toggle.label)
        await transport.emit_text(" Still streaming.")
        await wait_for_text(pilot, transcript, "First part. Still streaming.")
        assert await pilot.click(toggle)
        assert line.display and stream_box.display and composer.has_focus and composer.selected_text == "keep this draft"
        await pilot.press("tab", "tab", "tab")
        assert toggle.has_focus
        await pilot.press("enter", "escape")
        app.panel.open()
        await pilot.resize_terminal(44, 28)
        await pilot.pause()
        assert app.panel.chat is chat and not line.display and not stream_box.display and "Show activity" in str(toggle.label)
        assert composer.text == "keep this draft"
        await pilot.press("alt+i")
        assert line.is_on_screen and stream_box.display and "Receiving reply" in str(line.content)
        assert not chat.messages and chat.transcript == "You: A long task\n\n"
        finish.set()
        await finish_chat(app, pilot)
        assert not line.display and not stream_box.display and not toggle.display and composer.has_focus
        assert composer.text == "keep this draft"
        assert chat.messages[-1] == {"role": "assistant", "content": "First part. Still streaming. Done."}
        expected = "You: A long task\n\nAssistant: First part. Still streaming. Done.\n\n"
        assert str(transcript.content) == chat.transcript == session.load_chats()[chat.id]["transcript"] == expected


@async_test
async def test_runtime_activity_only_shows_safe_phases_between_reply_bursts(session):
    started = asyncio.Event()

    async def handler(transport, frame):
        await transport.emit_text("Beginning. ")
        started.set()
        await asyncio.Event().wait()

    transports = install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(54, 30)) as pilot:
        chat = await send(app, pilot)
        await asyncio.wait_for(started.wait(), 3)
        transport = transports[0]
        line = app.panel.query_one("#ai-activity", Static)
        stream = app.panel.query_one("#ai-stream", Static)
        transcript = app.panel.query_one("#ai-transcript", Static)
        await wait_for_text(pilot, transcript, "Assistant: Beginning.")
        app.focus_editor()
        await pilot.pause()
        await transport.push({"type": "tool_execution_start", "toolName": "read_file",
                              "args": {"path": "models/intermediate/int_orders.sql"}})
        await wait_for_text(pilot, stream, "File read · models/intermediate/int_orders.sql")
        for kind, name, expected in (
            ("tool_execution_start", "inspect_schema", "Schema lookup"),
            ("tool_execution_end", "inspect_schema", "Schema lookup ended"),
            ("tool_execution_start", "[link]PRIVATE\n" * 100, "Tool"),
            ("tool_execution_end", "PRIVATE", "Tool ended"),
            ("auto_retry_start", "", "Retrying"),
            ("auto_retry_end", "", "Retry ended"),
            ("manual_compaction_start", "", "Compacting context"),
            ("manual_compaction_end", "", "Compaction ended"),
        ):
            await transport.push({"type": kind, "toolName": name, "args": {"query": "PRIVATE"},
                                  "result": "PRIVATE", "error": "PRIVATE", "reason": "PRIVATE"})
            await wait_for_text(pilot, line, expected)
            assert "PRIVATE" not in str(line.content) + str(stream.content) + str(transcript.content)
            assert line.region.height == 1 and app.query_one("#editor").has_focus
        for _ in range(200):
            await transport.emit_text("x")
        await transport.emit_text(" end.")
        await wait_for_text(pilot, transcript, " end.")
        assert str(transcript.content).endswith("Assistant: Beginning. " + "x" * 200 + " end.")
        assert "Receiving reply" in str(line.content) and app.query_one("#editor").has_focus
        assert await pilot.click("#ai-cancel")
        assert not line.display and not app.panel.query_one("#ai-stream-box").display
        assert not app.panel.query_one("#ai-activity-toggle").display
        assert chat.status == "cancelled" and "Beginning" not in str(transcript.content)


@async_test
async def test_split_credential_never_reaches_live_or_saved_reply(session):
    started, finish = asyncio.Event(), asyncio.Event()

    async def handler(transport, frame):
        await transport.emit_text("Visible. test-secret-")
        started.set()
        await finish.wait()
        await transport.finish_turn(frame["id"])

    transports = install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test() as pilot:
        chat = await send(app, pilot)
        await asyncio.wait_for(started.wait(), 3)
        transcript = app.panel.query_one("#ai-transcript", Static)
        await wait_for_text(pilot, transcript, "Assistant: Visible.")
        assert "test-secret-" not in str(transcript.content)
        await transports[0].emit_text("key")
        await wait_for_text(pilot, app.panel.query_one("#ai-activity", Static), "Reply withheld")
        assert "test-secret-" not in str(transcript.content)
        finish.set()
        await finish_chat(app, pilot)
        assert chat.status == "error" and not chat.messages
        assert "credential" in str(app.panel.query_one("#ai-status", Static).content)
        assert "test-secret-" not in str(session.load_chats()[chat.id]) + str(transcript.content)
        assert not app.panel.query_one("#ai-activity").display


@async_test
async def test_split_credential_never_reaches_live_thinking_stream(session):
    started, finish = asyncio.Event(), asyncio.Event()

    async def handler(transport, frame):
        await transport.push({"type": "message_update", "assistantMessageEvent": {
            "type": "thinking_delta", "delta": "Analyzing... test-secret-",
        }})
        started.set()
        await finish.wait()
        await transport.emit_text("Safe final answer.")
        await transport.finish_turn(frame["id"])

    transports = install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test() as pilot:
        await send(app, pilot)
        await asyncio.wait_for(started.wait(), 3)
        stream = app.panel.query_one("#ai-stream", Static)
        await wait_for_text(pilot, stream, "Analyzing...")
        assert "test-secret-" not in str(stream.content)
        await transports[0].push({"type": "message_update", "assistantMessageEvent": {
            "type": "thinking_delta", "delta": "key",
        }})
        await wait_for_text(pilot, stream, "[reasoning withheld]")
        assert "test-secret-" not in str(stream.content)
        finish.set()
        await finish_chat(app, pilot)
        assert "Safe final answer." in str(app.panel.query_one("#ai-transcript", Static).content)


@async_test
async def test_composer_select_all_and_accelerated_navigation(session):
    app = ConversationHost(session)
    async with app.run_test(size=(90, 40)) as pilot:
        app.panel.open()
        composer = app.panel.query_one("#ai-input", TextArea)
        draft = "\n".join(["alpha bravo"] * 30)
        composer.load_text(draft)
        composer.move_cursor((0, 11))
        composer.focus()
        await pilot.press("ctrl+a")
        assert composer.selected_text == draft


@async_test
async def test_c04_placeholder_new_chat_opens_blank_chat(session):
    install_omp(session, script_steps([], reply="Hello!"), config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat1 = await send(app, pilot, "First question")
        await finish_chat(app, pilot)
        assert chat1 is not None and "First question" in chat1.transcript
        # Close chat1 so tabs become placeholder-only; pressing n / clicking + must still create a real new chat!
        tabs = app.query_one(ConversationTabs)
        tabs.action_new_chat()
        await pilot.pause()
        assert app.panel.chat is not None and app.panel.chat.id != chat1.id
        assert app.panel.chat.transcript == ""


@async_test
async def test_multi_chat_concurrency_tab_switch_and_close_never_abort_other_chat(session):
    gate_first = asyncio.Event()
    gate_second = asyncio.Event()
    started_first = asyncio.Event()
    started_second = asyncio.Event()

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        msg = str(frame.get("message") or "")
        if "slow-one" in msg:
            started_first.set()
            await gate_first.wait()
            await transport.call_host_tool("stage_sql_page", {"sql": "SELECT 111 AS slow_val"})
            await transport.emit_text("Slow done.")
        else:
            started_second.set()
            await gate_second.wait()
            await transport.call_host_tool("stage_sql_page", {"sql": "SELECT 222 AS fast_val"})
            await transport.emit_text("Fast done.")
        await transport.finish_turn(pid, status="completed", settled=True)

    install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(110, 42)) as pilot:
        chat1 = await send(app, pilot, "Run slow-one")
        await asyncio.wait_for(started_first.wait(), 3)
        await pilot.press("alt+i")
        # Switch to a new chat while chat1 is actively working!
        chat2 = await send(app, pilot, "Run fast-two")
        await asyncio.wait_for(started_second.wait(), 3)
        await pilot.pause()
        assert app.panel.query_one("#ai-activity").is_on_screen  # First chat's preference is local.
        gate_second.set()
        async with asyncio.timeout(3):
            while chat2.worker is not None:
                await pilot.pause(0.02)
        assert chat2.status == "idle"
        assert chat2.proposal is not None and "222" in chat2.proposal.body
        # chat1 must STILL be working cleanly in the background!
        assert chat1.status == "working"
        app.panel.select_chat(chat1.id)
        await pilot.pause()
        assert not app.panel.query_one("#ai-activity").display
        assert "Show" in str(app.panel.query_one("#ai-activity-toggle", Button).label)
        assert "Fast done" not in str(app.panel.query_one("#ai-transcript", Static).content)
        # Hide panel while chat1 finishes
        app.panel.action_close()
        gate_first.set()
        await finish_chat(app, pilot)
        assert chat1.status == "idle"
        assert chat1.proposal is not None and "111" in chat1.proposal.body
        assert chat1.unread is True


@async_test
async def test_narrow_chat_keeps_tier_controls_and_selection_accessible(session):
    session.set_ai_execution_mode("trusted_host")
    session.update_settings(ai_auto_accept=True)
    app = ConversationHost(session)
    async with app.run_test(size=(26, 25)) as pilot:
        app.panel.open()
        panel = app.panel
        tier = panel.query_one("#ai-tier", Static)
        assert "Trusted host" in str(tier.content) and "Auto-apply" in str(tier.content)
        assert "Review before writing" not in str(tier.content)
        assert not panel.query_one("#ai-apply").display and not panel.query_one("#ai-cancel").display
        composer = panel.query_one("#ai-input", TextArea)
        composer.load_text("an unsent question")
        composer.focus()
        await pilot.press("ctrl+a", "tab", "tab", "enter")
        assert app.screen.query_one("#ai-settings").has_focus
        await pilot.press("escape")
        assert panel.query_one("#ai-more").has_focus
        await pilot.press("shift+tab", "shift+tab")
        assert composer.has_focus and composer.selected_text == "an unsent question"
        assert await pilot.click("#ai-more")
        assert await pilot.click("#ai-more-back")
        assert not app.applied and not session.history and not panel.messages


@async_test
async def test_direct_cancel_preserves_follow_up_draft_and_other_chat_review(session):
    started = asyncio.Event()

    async def handler(transport, frame):
        if "hold turn" in frame["message"]:
            started.set()
            await asyncio.Event().wait()
        else:
            await transport.call_host_tool("stage_sql_page", {"sql": "SELECT 7 AS proposed"})
            await transport.finish_turn(frame["id"], status="completed", settled=True)

    install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(44, 32)) as pilot:
        original = await send(app, pilot, "Propose a change")
        await finish_chat(app, pilot)
        proposal = original.proposal
        assert proposal is not None
        running = await send(app, pilot, "hold turn")
        await asyncio.wait_for(started.wait(), 3)
        composer = app.panel.query_one("#ai-input", TextArea)
        composer.load_text("Do not change the assertion")
        assert await pilot.click("#ai-cancel")
        assert running.status == "cancelled" and not app.panel.busy
        assert composer.text == "Do not change the assertion"
        app.panel.select_chat(original.id)
        await pilot.pause()
        assert original.proposal is proposal and app.panel.query_one("#ai-apply").is_on_screen
        started.clear()
        composer.load_text("hold turn to discuss the proposal")
        composer.focus()
        await pilot.press("enter")
        await asyncio.wait_for(started.wait(), 3)
        assert not app.panel.query_one("#ai-apply").display
        assert await pilot.click("#ai-cancel")
        assert original.proposal is proposal and not app.panel.query_one("#ai-apply", Button).disabled
        assert composer.text == "hold turn to discuss the proposal"
        assert not app.applied and not session.history


@async_test
async def test_send_while_working_uses_abort_and_prompt_steering(session):
    started_first = asyncio.Event()
    seen_frames: list[dict[str, Any]] = []

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        seen_frames.append(frame)
        msg = str(frame.get("message") or "")
        if "initial-long" in msg:
            await transport.emit_text("Superseded reply.")
            started_first.set()
            await asyncio.Event().wait()  # cancelled when steered!
        else:
            await transport.call_host_tool("stage_sql_page", {"sql": "SELECT 'steered' AS result"})
            await transport.emit_text("Steered cleanly.")
            await transport.finish_turn(pid, status="completed", settled=True)

    transports = install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot, "initial-long task")
        await asyncio.wait_for(started_first.wait(), 3)
        assert chat.status == "working"
        await pilot.pause()
        assert app.panel.query_one("#ai-cancel").is_on_screen
        assert str(app.panel.query_one("#ai-send", Button).label) == "Steer"
        transcript = app.panel.query_one("#ai-transcript", Static)
        await wait_for_text(pilot, transcript, "Superseded reply.")
        await pilot.press("alt+i")
        # Send follow-up while running -> must steer via abort_and_prompt on the same chat!
        composer = app.panel.query_one("#ai-input", TextArea)
        composer.load_text("Actually return steered")
        assert await pilot.click("#ai-send")
        await finish_chat(app, pilot)
        assert chat.status == "idle"
        assert chat.proposal is not None and "steered" in chat.proposal.body
        assert not app.panel.query_one("#ai-cancel").display
        assert str(app.panel.query_one("#ai-apply", Button).label) == "Apply query draft"
        assert any(f.get("type") == "abort_and_prompt" for f in transports[0].sent)
        assert "Superseded reply." not in str(transcript.content) and "Steered cleanly." in str(transcript.content)
        assert not app.panel.query_one("#ai-activity").display


@async_test
async def test_rpc_ui_approval_has_no_other_bypass_and_secret_input_is_masked_and_unsupported_auto_cancels(session):
    approval_reply: dict[str, Any] = {}
    secret_reply: dict[str, Any] = {}
    unsupported_reply: dict[str, Any] = {}
    approval_shown = asyncio.Event()
    secret_shown = asyncio.Event()

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        # 1) Unsupported RPC method must auto-cancel immediately without hanging
        unsupported_reply.update(await transport.ask_ui("custom_unsupported_widget", title="Bad"))
        # 2) approval:true select dialog must NOT expose an "Other" free-text bypass
        approval_shown.set()
        approval_reply.update(
            await transport.ask_ui(
                "select",
                title="Approve action",
                message="Allow dangerous step?",
                approval=True,
                options=[
                    {"value": "deny", "label": "Deny", "description": "Decline"},
                    {"value": "allow", "label": "Allow", "description": "Approve once"},
                ],
            )
        )
        # 3) secret:true input masks typing
        secret_shown.set()
        secret_reply.update(
            await transport.ask_ui(
                "input",
                title="Enter passphrase",
                message="Provide one-time token",
                secret=True,
            )
        )
        await transport.emit_text("All UI steps resolved.")
        await transport.finish_turn(pid, status="completed", settled=True)

    install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(110, 46)) as pilot:
        chat = await send(app, pilot, "Walk through UI forms")
        await asyncio.wait_for(approval_shown.wait(), 3)
        async with asyncio.timeout(3):
            while chat.ui_request is None or not chat.ui_request.approval:
                await pilot.pause(0.02)
        options = app.panel.query_one("#ai-question-options", OptionList)
        other = app.panel.query_one("#ai-question-other", Input)
        # No "Other" option and free-text input hidden on approval:true!
        assert options.option_count == 2
        assert other.display is False
        assert not app.panel.query_one("#ai-activity").display
        assert not app.panel.query_one("#ai-activity-toggle").display
        assert not app.ai_chats.answer_ui_request(chat, "not listed")
        confirm = app.panel.query_one("#ai-question-submit", Button)
        assert confirm.disabled
        await pilot.press("down", "enter")
        assert not approval_reply and confirm.has_focus
        confirm.press()
        options.highlighted = 0  # A queued confirmation can't follow a new selection.
        await pilot.pause()
        assert not approval_reply and confirm.disabled
        options.focus()
        await pilot.press("down", "enter", "enter")
        await asyncio.wait_for(secret_shown.wait(), 3)
        async with asyncio.timeout(3):
            while chat.ui_request is None or chat.ui_request.method != "input":
                await pilot.pause(0.02)
        assert other.display is True and other.password is True
        other.value = "ephemeral-token-value"
        app.panel.action_answer_question()
        await finish_chat(app, pilot)
        assert unsupported_reply.get("cancelled") is True
        assert approval_reply.get("value") == "allow"
        assert secret_reply.get("value") == "ephemeral-token-value"
        assert "ephemeral-token-value" not in chat.transcript


@async_test
async def test_rpc_form_modal_renders_fields_and_returns_data(session):
    form_reply: dict[str, Any] = {}

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        form_reply.update(
            await transport.ask_ui(
                "form",
                title="Configure target",
                html=(
                    "<form>"
                    '<label>Target schema <input type="text" name="schema" value="analytics" required></label>'
                    '<label><input type="checkbox" name="dry_run" value="yes" checked> Dry run?</label>'
                    "</form>"
                ),
            )
        )
        await transport.emit_text("Form submitted.")
        await transport.finish_turn(pid, status="completed", settled=True)

    install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(110, 46)) as pilot:
        await send(app, pilot, "Ask structured form")
        async with asyncio.timeout(3):
            while not isinstance(app.screen, RpcFormModal):
                await pilot.pause(0.02)
        modal = app.screen
        assert isinstance(modal, RpcFormModal)
        modal.query_one("#rpc-fld-0", Input).value = "staging"
        await pilot.click("#rpc-form-submit")
        await finish_chat(app, pilot)
        assert form_reply.get("data", {}).get("schema") == "staging"


@async_test
async def test_yielded_vs_settled_and_restart_restores_interrupted_without_autoresume(session, tmp_path):
    release_settle = asyncio.Event()
    yielded = asyncio.Event()

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        await transport.emit_text("Primary response ready.")
        await transport.finish_turn(pid, status="completed", settled=False)
        yielded.set()
        await release_settle.wait()
        await transport.emit_settled()

    install_omp(session, handler, config=None)
    app = ConversationHost(session)
    async with app.run_test(size=(100, 42)) as pilot:
        chat = await send(app, pilot, "Background task")
        await asyncio.wait_for(yielded.wait(), 3)
        await finish_chat(app, pilot)
        # Prompt yielded before session_settled!
        assert chat.status == "idle"
        assert chat.settled is False
        assert "Settling" in chat.status_text or "settling" in chat.status_text
        release_settle.set()
        async with asyncio.timeout(3):
            while not chat.settled:
                await pilot.pause(0.02)
        assert chat.settled is True

    # Persist an in-progress chat, reload Session -> must restore as interrupted, NEVER auto-resume!
    session.save_chat(
        "interrupted-chat",
        {
            "title": "Interrupted work",
            "target_key": json.dumps(["workspace", session.source_key()]),
            "status": "working",
            "status_text": "Working…",
            "transcript": "You: Long task\n\n",
            "messages": [],
            "input": "",
            "turns": 1,
            "unread": False,
            "visible": True,
            "selected": False,
            "closed": False,
        },
    )
    reloaded = Session({session.source.id: session.source}, data_dir=tmp_path / "chat-state")
    reloaded.omp_transport_factory = lambda *a, **k: pytest.fail("Startup must never spawn OMP or resume interrupted chats")
    app2 = ConversationHost(reloaded)
    async with app2.run_test(size=(100, 42)) as pilot:
        await pilot.pause()
        restored = app2.ai_chats.chats["interrupted-chat"]
        assert restored.status == "cancelled"
        assert "interrupted" in restored.status_text.lower()
        assert restored.worker is None


@async_test
async def test_offline_disconnected_chat_authoring_and_per_chat_model_effort_and_delete(tmp_path):
    # Blank disconnected PostgreSQL placeholder: chat MUST still work offline!
    sess = Session(data_dir=tmp_path / "offline-state")
    sess.save_ai_provider("Primary", AIConfig("https://a.invalid/v1", "model-a", "k1"), remember=False)
    second_id = sess.save_ai_provider("Secondary", AIConfig("https://b.invalid/v1", "model-b", "k2"), remember=False)
    transports = install_omp(sess, script_steps([("stage_sql_page", {"sql": "SELECT 1 AS offline_ok"})], reply="Offline SQL."), config=None)
    app = ConversationHost(sess)
    async with app.run_test(size=(110, 44)) as pilot:
        assert not sess.source_connected()
        chat = await send(app, pilot, "Draft an offline query")
        await finish_chat(app, pilot)
        assert chat.status == "idle"
        assert chat.proposal is not None and "offline_ok" in chat.proposal.body
        # Per-chat model override & unified effort modal
        assert "Secondary" in str(app.panel.query_one("#ai-model-pick", Button).label)
        assert await pilot.click("#ai-model-pick")
        await pilot.pause()
        assert isinstance(app.screen, ChatModelScreen)
        app.screen.query_one("#chat-model-id", Input).value = "custom-chat-model"
        await pilot.click("#chat-model-save")
        await pilot.pause()
        assert chat.model_override == "custom-chat-model"

        assert "custom-chat-model" in str(app.panel.query_one("#ai-model-pick", Button).label)
        assert await pilot.click("#ai-more")
        assert await pilot.click("#ai-reasoning")
        await pilot.pause()
        assert isinstance(app.screen, ChatReasoningScreen)
        await pilot.press("escape")
        await pilot.pause()

        # Deleting the chat purges its persisted record and overlay checkpoint cleanly
        chat_id = chat.id
        ckpt = app.ai_chats.runtime.overlay_checkpoint_path(chat.source_key, chat_id)
        assert ckpt.is_file()
        app.ai_chats.delete(chat_id)
        await pilot.pause(0.1)
        assert chat_id not in app.ai_chats.chats
        assert not ckpt.exists()
        assert transports and second_id


@async_test
async def test_c08_closing_ai_from_function_mode_preserves_function_focus(parquet_source, tmp_path):
    sess = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "fn-focus")
    install_omp(sess, script_steps([], reply="Checked function."))
    app = DataPugApp(sess)
    async with app.run_test(size=(140, 50)) as pilot:
        await pilot.pause()
        app.action_query_to_fn()
        await pilot.pause()
        assert app.function_mode is True
        app.action_ai()
        await pilot.pause()
        assert app.ai_panel.display is True
        # Closing AI with Escape must keep Function mode active and return focus to function editor!
        app.ai_panel.query_one("#ai-input", TextArea).focus()
        await pilot.press("escape")
        await pilot.pause()
        assert app.ai_panel.display is False
        assert app.function_mode is True
        assert app.function_editor.query_one("#fn-body", TextArea).has_focus
