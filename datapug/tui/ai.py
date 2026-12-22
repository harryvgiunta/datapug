"""Durable independent AI chats backed natively by OMP Protocol v2 and ShadowGit turn history."""
from __future__ import annotations

import asyncio
import json
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import cached_property, partial
from io import StringIO
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Self
from uuid import uuid4

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.message import Message
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TextArea
from textual.widgets.option_list import Option
from textual.widgets.text_area import Document
from textual.worker import Worker

from datapug.ai import client
from datapug.ai.diagnostics import AIDiagnostics, secret_forms
from datapug.ai.host_tools import FunctionDraftUpdate, HostToolBroker, ToolReceipt
from datapug.ai.rpc_forms import (
    FormField,
    FormOption,
    RpcUIRequest,
    build_ui_request,
    validate_and_encode_form,
)
from datapug.ai.runtime import OmpSessionRuntime, RuntimeEvent
from datapug.ai.tasks import TaskEnvelope, build_turn_context, compose_turn_prompt
from datapug.credentials import CredentialError
from datapug.diff_state import DiffMode
from datapug.extensions import get_dbt_extension
from datapug.fs import ProjectError as DbtError, open_project_files
from datapug.sql import FnDef, format_parameters
from .editing import DraftTextArea
from .review_controls import ReviewButton

Attachment = Any
DbtTargetSettings = Any
RunFixRequest = Any

if TYPE_CHECKING:
    from .app import DataPugApp


_SETUP_REQUIRED = "Nothing sent. Configure Settings → AI provider (URL and model), then retry."
_WAITING_FOR_APPROVAL = "Waiting for approval."
_WAITING_FOR_ANSWER = "Waiting for an answer."
_REPLY_COMPLETE = "Response complete. Reply below to continue."

# Local activity labels for native OMP tools and thin DataPug host tools.
_TOOL_LABELS: dict[str, str] = {
    # Native OMP tools
    "read": "File read",
    "edit": "File edit",
    "write": "File write",
    "bash": "Command",
    "grep": "Search",
    "glob": "Find files",
    "todo": "Checklist",
    "ask": "Question",
    "task": "Subtask",
    # Thin DataPug host tools
    "read_current_sql": "SQL read",
    "edit_current_sql": "SQL edit",
    "create_sql_page": "New SQL tab",
    "list_local_functions": "Function list",
    "edit_function_draft": "Function edit",
    "save_local_function": "Function save",
    "inspect_schema": "Schema lookup",
    "refresh_schema": "Schema refresh",
    "validate_sql": "SQL validation",
    "explain_query": "Query plan",
    "test_query": "Query test",
    "sample_table": "Table sample",
    "profile_table": "Table profile",
    "read_query_history": "History lookup",
}

_MUTATING_NATIVE_TOOLS = frozenset({"edit", "write", "bash"})
_SAFE_HINT_TOOLS = frozenset({
    "read", "edit", "write", "grep", "glob", "bash",
    "inspect_schema", "sample_table", "profile_table",
    "edit_current_sql", "create_sql_page", "edit_function_draft", "save_local_function",
})

_MAX_STREAM_STEPS = 24
_MAX_THINKING_CHARS = 1800


def _clean_stream_chunk(text: str) -> str:
    return "".join(ch for ch in text if ch in "\n\t" or (ch.isprintable() and ord(ch) >= 32))


def _relative_tool_path(raw: str, project_root: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return ""
    if project_root:
        try:
            root = Path(project_root).expanduser().resolve()
            candidate = Path(raw).expanduser()
            resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
            if resolved.is_relative_to(root):
                rel = resolved.relative_to(root).as_posix()
                return "" if rel == "." else rel
        except OSError:
            pass
    return cleaned.lstrip("./")


def _safe_tool_hint(
    tool_name: str,
    data: dict[str, Any],
    stream_secrets: tuple[str, ...],
    project_root: str = "",
) -> str:
    """Extract a compact, credential-screened hint for activity display."""
    if tool_name not in _SAFE_HINT_TOOLS:
        return ""
    args = data.get("args")
    if not isinstance(args, dict):
        return ""
    hint = ""
    if tool_name in {"read", "edit", "write"}:
        path = args.get("path") or args.get("file_path") or ""
        if isinstance(path, str) and path.strip():
            hint = _relative_tool_path(path, project_root)
    elif tool_name in {"grep", "glob"}:
        val = args.get("pattern") or args.get("glob") or args.get("path") or ""
        if isinstance(val, str) and val.strip():
            hint = val.strip()
    elif tool_name == "bash":
        cmd = args.get("command") or ""
        if isinstance(cmd, str) and cmd.strip():
            hint = " ".join(cmd.split())[:80]
    elif tool_name in {"sample_table", "profile_table"}:
        tbl = args.get("table") or ""
        if isinstance(tbl, str) and tbl.strip():
            hint = tbl.strip()
    elif tool_name == "inspect_schema":
        tables = args.get("tables")
        if isinstance(tables, list) and tables:
            hint = ", ".join(str(t) for t in tables[:3] if isinstance(t, str))
        elif isinstance(args.get("table"), str) and args["table"].strip():
            hint = args["table"].strip()
        elif isinstance(args.get("filter"), str) and args["filter"].strip():
            hint = args["filter"].strip()
    elif tool_name == "create_sql_page":
        title = args.get("title") or ""
        if isinstance(title, str) and title.strip():
            hint = title.strip()
    elif tool_name in {"edit_function_draft", "save_local_function"}:
        name = args.get("name") or ""
        if isinstance(name, str) and name.strip():
            hint = name.strip()
    if not hint:
        return ""
    hint = " ".join(hint.split())[:100]
    if not hint or not hint.isprintable():
        return ""
    try:
        client.reject_credentials(hint, stream_secrets)
    except client.CredentialEcho:
        return ""
    return hint


@dataclass
class _TurnActivity:
    """Ephemeral live turn snapshot + bounded hideable stream (never persisted to chat transcript)."""

    phase: str
    started: float = field(default_factory=monotonic)
    last_event: float | None = None
    tools: int = 0
    retries: int = 0
    reply: StringIO = field(default_factory=StringIO, repr=False)
    steps: list[str] = field(default_factory=list, repr=False)
    thinking: str = field(default="", repr=False)
    thinking_chars: int = 0
    thinking_withheld: bool = False
    stream_version: int = 0

    def note(self, phase: str) -> None:
        self.phase = phase
        self.last_event = monotonic()

    def add_step(self, line: str, *, replace_prefix: str = "") -> None:
        cleaned = " ".join(_clean_stream_chunk(line).split())[:140]
        if not cleaned:
            return
        if replace_prefix and self.steps and self.steps[-1].startswith(replace_prefix):
            self.steps[-1] = cleaned
        elif not self.steps or self.steps[-1] != cleaned:
            self.steps.append(cleaned)
            if len(self.steps) > _MAX_STREAM_STEPS:
                del self.steps[:-_MAX_STREAM_STEPS]
        self.stream_version += 1
        self.last_event = monotonic()

    def append_thinking(self, delta: str) -> None:
        cleaned = _clean_stream_chunk(delta)
        if not cleaned:
            return
        self.thinking_chars += len(cleaned)
        combined = self.thinking + cleaned
        if len(combined) > _MAX_THINKING_CHARS:
            combined = "…" + combined[-(_MAX_THINKING_CHARS - 1):]
        self.thinking = combined
        self.stream_version += 1
        self.last_event = monotonic()

    def stream_text(self) -> str:
        sections: list[str] = []
        if self.steps:
            sections.append("\n".join(self.steps))
        if self.thinking_withheld:
            sections.append("Thinking:\n[reasoning withheld]")
        elif self.thinking.strip():
            sections.append(f"Thinking:\n{self.thinking.strip()}")
        return "\n".join(sections)

    def summary(self) -> str:
        now = monotonic()
        minutes, seconds = divmod(int(now - self.started), 60)
        quiet = int(now - (self.last_event or self.started))
        parts = [f"{minutes}:{seconds:02}"]
        if quiet >= 5:
            parts.append(f"{quiet}s quiet")
        parts.append(self.phase)
        if chars := self.reply.tell():
            parts.append(f"{chars} char{'s' if chars != 1 else ''}")
        elif self.thinking_chars and not self.thinking_withheld:
            parts.append(f"{self.thinking_chars} thought")
        if self.tools:
            parts.append(f"{self.tools} tool{'s' if self.tools != 1 else ''}")
        if self.retries:
            parts.append(f"{self.retries} {'retry' if self.retries == 1 else 'retries'}")
        return " · ".join(parts)


class ActivityToggle(Button):
    """Keep the steering draft focused on a mouse toggle; still reachable with Tab."""

    FOCUS_ON_CLICK = False


class ComposerArea(DraftTextArea):
    """Enter sends; Shift+Enter inserts a newline without stealing button keys."""

    class Submitted(Message):
        """Enter asked to send the composer's text."""

    class FunctionsRequested(Message):
        """The user typed the local function-picker command."""

    def function_command_span(self) -> tuple[int, int] | None:
        if self.selection.start != self.selection.end:
            return None
        text = self.text
        assert isinstance(self.document, Document)
        end = self.document.get_index_from_location(self.cursor_location)
        start = end - 3
        if (
            start < 0
            or text[start:end].casefold() != "\\fn"
            or start and not text[start - 1].isspace()
            or end < len(text) and not text[end].isspace()
        ):
            return None
        return start, end

    async def _on_key(self, event: events.Key) -> None:
        self._restart_blink()
        if self.read_only:
            return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted())
        elif event.key == "shift+enter":
            event.stop()
            event.prevent_default()
            self.insert("\n")
        else:
            await super()._on_key(event)
            if event.is_printable and self.function_command_span() is not None:
                self.post_message(self.FunctionsRequested())


class AIDiagnosticsScreen(ModalScreen):
    """A copyable snapshot; inspecting it never sends anything to the provider."""

    BINDINGS = [Binding("escape", "close", "Close logs")]

    def __init__(self, diagnostics: AIDiagnostics) -> None:
        super().__init__()
        self.diagnostics = diagnostics

    def compose(self) -> ComposeResult:
        from .settings import binding_tooltip

        with Vertical(id="ai-log-screen"):
            yield Static("AI diagnostics · current chat", classes="pane-title")
            yield Static(
                "In memory only. May contain query text and host tool receipts; review before sharing.\n"
                "Known AI and database credentials are redacted. Each chat keeps its own RPC, proxy, and tool logs.",
                id="ai-log-notice",
                markup=False,
            )
            yield DraftTextArea("", read_only=True, soft_wrap=True, id="ai-log-text")
            with Horizontal(id="ai-log-buttons"):
                yield Button("Copy logs", id="ai-log-copy")
                yield Button("Refresh", id="ai-log-refresh")
                yield Button(
                    "Close",
                    id="ai-log-close",
                    tooltip=binding_tooltip([b for b in self.BINDINGS if isinstance(b, Binding)], "close"),
                )

    def on_mount(self) -> None:
        self._refresh_log()

    def _refresh_log(self) -> None:
        editor = self.query_one("#ai-log-text", TextArea)
        text = self.diagnostics.text or "No AI requests logged yet."
        editor.load_text(text)
        editor.move_cursor((text.count("\n"), 0))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "ai-log-copy":
            self.app.copy_to_clipboard(self.query_one("#ai-log-text", TextArea).text)
            self.app.notify("Copied AI diagnostics. Review query/data values before sharing.")
        elif event.button.id == "ai-log-refresh":
            self._refresh_log()
        elif event.button.id == "ai-log-close":
            self.action_close()

    def action_close(self) -> None:
        self.dismiss()


class RpcFormModal(ModalScreen[dict[str, Any] | None]):
    """Native Textual renderer for OMP extension_ui_request forms, multi-question ask, and editors."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    RpcFormModal { align: center middle; background: $background 70%; }
    #rpc-form-box {
        width: 86; max-width: 98%; height: auto; max-height: 92%;
        padding: 1 2; border: round $accent; background: $surface;
    }
    #rpc-form-box Static { height: auto; margin-top: 1; }
    #rpc-form-box Checkbox { margin-top: 0; }
    #rpc-form-editor { height: 12; }
    #rpc-form-error { color: $error; }
    #rpc-form-buttons { height: auto; margin-top: 1; }
    #rpc-form-buttons Button { margin-right: 1; min-width: 10; }
    """

    def __init__(self, request: RpcUIRequest, *, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.request = request
        self._secrets = secrets
        self._field_widgets: dict[str, tuple[FormField, str]] = {}

    def compose(self) -> ComposeResult:
        req = self.request
        with VerticalScroll(id="rpc-form-box"):
            yield Static(req.title or "Agent prompt", classes="pane-title", markup=False)
            if req.message and req.method != "editor":
                yield Static(req.message, markup=False)
            if req.method == "editor":
                yield DraftTextArea(req.message, soft_wrap=True, id="rpc-form-editor")
            elif req.method == "form" and req.form is not None:
                for idx, fld in enumerate(req.form.fields):
                    wid = f"rpc-fld-{idx}"
                    self._field_widgets[fld.name] = (fld, wid)
                    label = fld.label + (" *" if fld.required else "")
                    yield Static(label, markup=False)
                    if fld.description:
                        yield Static(fld.description, markup=False)
                    if fld.kind in {"radio", "select"} and not fld.multiple:
                        opts = [(opt.label, opt.value) for opt in fld.options if not opt.disabled]
                        if fld.allow_other:
                            opts.append(("Other (enter below)", "__other__"))
                        initial = next((opt.value for opt in fld.options if opt.selected), Select.NULL)
                        if initial is Select.NULL and opts:
                            initial = opts[0][1]
                        yield Select(opts, value=initial, allow_blank=not fld.required, id=wid)
                        if fld.allow_other:
                            yield Input("", placeholder="Custom answer…", id=f"{wid}-other", password=fld.secret)
                    elif fld.kind == "checkbox" and not fld.options:
                        yield Checkbox(fld.label, value=bool(fld.value), id=wid)
                    elif fld.kind in {"checkbox", "select"} and fld.options:
                        for oidx, opt in enumerate(fld.options):
                            yield Checkbox(opt.label, value=opt.selected, id=f"{wid}-opt-{oidx}")
                        if fld.allow_other:
                            yield Input("", placeholder="Other (optional)…", id=f"{wid}-other", password=fld.secret)
                    elif fld.kind == "textarea":
                        yield DraftTextArea(fld.value, soft_wrap=True, id=wid)
                    else:
                        yield Input(
                            fld.value,
                            placeholder=fld.placeholder,
                            password=(fld.secret or fld.kind == "password"),
                            id=wid,
                        )
            elif req.method == "ask" and req.questions:
                for idx, q in enumerate(req.questions):
                    wid = f"rpc-ask-{idx}"
                    qtext = str(q.get("question") or q.get("title") or f"Question {idx + 1}")
                    yield Static(qtext, markup=False)
                    raw_opts = q.get("options") if isinstance(q.get("options"), list) else []
                    if raw_opts:
                        opts: list[tuple[str, str]] = []
                        for opt in raw_opts:
                            if isinstance(opt, dict):
                                lbl = str(opt.get("label") or opt.get("value") or "")
                                val = str(opt.get("value") or lbl)
                            else:
                                lbl = val = str(opt)
                            if lbl:
                                opts.append((lbl, val))
                        opts.append(("Other (enter below)", "__other__"))
                        yield Select(opts, value=opts[0][1] if opts else Select.NULL, allow_blank=False, id=wid)
                        yield Input("", placeholder="Custom answer…", id=f"{wid}-other")
                    else:
                        yield Input("", placeholder="Your answer…", id=wid)
            yield Static("", id="rpc-form-error", markup=False)
            with Horizontal(id="rpc-form-buttons"):
                yield Button("Submit", id="rpc-form-submit", variant="primary")
                yield Button("Cancel", id="rpc-form-cancel")

    def on_mount(self) -> None:
        if self.request.method == "editor":
            self.query_one("#rpc-form-editor", TextArea).focus()
        elif self._field_widgets:
            first_wid = next(iter(self._field_widgets.values()))[1]
            try:
                self.query_one(f"#{first_wid}").focus()
            except Exception:
                self.query_one("#rpc-form-submit", Button).focus()
        else:
            self.query_one("#rpc-form-submit", Button).focus()

    @on(Button.Pressed, "#rpc-form-submit")
    def _submit(self) -> None:
        req = self.request
        err_widget = self.query_one("#rpc-form-error", Static)
        if req.method == "editor":
            text = self.query_one("#rpc-form-editor", TextArea).text
            try:
                client.reject_credentials(text, self._secrets)
            except client.CredentialEcho:
                err_widget.update("Remove configured credentials before submitting.")
                return
            self.dismiss({"value": text})
            return
        if req.method == "form" and req.form is not None:
            raw: dict[str, Any] = {}
            for name, (fld, wid) in self._field_widgets.items():
                if fld.kind in {"radio", "select"} and not fld.multiple:
                    val = self.query_one(f"#{wid}", Select).value
                    if val == "__other__" and fld.allow_other:
                        raw[name] = self.query_one(f"#{wid}-other", Input).value
                    else:
                        raw[name] = "" if val is Select.NULL else str(val)
                elif fld.kind == "checkbox" and not fld.options:
                    raw[name] = self.query_one(f"#{wid}", Checkbox).value
                elif fld.kind in {"checkbox", "select"} and fld.options:
                    chosen: list[str] = []
                    for oidx, opt in enumerate(fld.options):
                        if self.query_one(f"#{wid}-opt-{oidx}", Checkbox).value:
                            chosen.append(opt.value)
                    if fld.allow_other:
                        extra = self.query_one(f"#{wid}-other", Input).value.strip()
                        if extra:
                            chosen.append(extra)
                    raw[name] = chosen
                elif fld.kind == "textarea":
                    raw[name] = self.query_one(f"#{wid}", TextArea).text
                else:
                    raw[name] = self.query_one(f"#{wid}", Input).value
            encoded, err = validate_and_encode_form(req.form, raw)
            if err or encoded is None:
                err_widget.update(err or "Please complete required fields.")
                return
            try:
                client.reject_credentials(encoded, self._secrets)
            except client.CredentialEcho:
                err_widget.update("Remove configured credentials before submitting.")
                return
            self.dismiss({"data": encoded})
            return
        if req.method == "ask" and req.questions:
            answers: dict[str, str] = {}
            for idx, q in enumerate(req.questions):
                wid = f"rpc-ask-{idx}"
                qid = str(q.get("id") or f"q{idx + 1}")
                raw_opts = q.get("options") if isinstance(q.get("options"), list) else []
                if raw_opts:
                    val = self.query_one(f"#{wid}", Select).value
                    if val == "__other__":
                        ans = self.query_one(f"#{wid}-other", Input).value.strip()
                    else:
                        ans = "" if val is Select.NULL else str(val)
                else:
                    ans = self.query_one(f"#{wid}", Input).value.strip()
                if not ans:
                    err_widget.update(f"Please answer question {idx + 1}.")
                    return
                answers[qid] = ans
            try:
                client.reject_credentials(answers, self._secrets)
            except client.CredentialEcho:
                err_widget.update("Remove configured credentials before submitting.")
                return
            self.dismiss({"data": answers})
            return
        self.dismiss(None)

    @on(Button.Pressed, "#rpc-form-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


@dataclass(frozen=True)
class AITarget:
    """Synchronous snapshot of the active editor/workspace target."""

    identity: tuple
    source_id: str
    document: str
    parameters: tuple[str, ...] | None = None
    details: str = ""
    function_name: str = ""
    dbt_file: tuple[str, str, str] | None = None
    dbt_home: str = ""
    dbt_settings: DbtTargetSettings | None = None
    unavailable: str = ""
    page_title: str = ""
    model_folder: str | None = None

    @property
    def page_label(self) -> str:
        if self.model_folder is not None:
            return f"New model in {self.model_folder}/" if self.model_folder else "New dbt model"
        if self.parameters is not None:
            return self.function_name or "New function"
        if self.dbt_file:
            return self.dbt_file[1]
        if not self.identity[-1]:
            return "No page open"
        return self.page_title or f"Untitled query · {self.identity[-1][:8]}"

    @property
    def key(self) -> str:
        if self.model_folder is not None:
            return json.dumps(["new-model", *self.identity, self.model_folder])
        if self.parameters is not None:
            return json.dumps(["function", *self.identity])
        return json.dumps(["workspace", self.identity[0]])


@dataclass
class AIChat:
    """Durable chat metadata + live OMP turn state."""

    id: str
    target_key: str
    title: str = "New chat"
    transcript: str = ""
    input: str = ""
    turns: int = 0
    visible: bool = False
    selected: bool = True
    closed: bool = False
    status: str = "idle"
    status_text: str = ""
    unread: bool = False
    effort: str | None = None
    provider_override: str = ""
    model_override: str = ""
    omp_session_id: str = ""
    target: AITarget | None = None
    worker: Worker | None = None
    generation: int = 0
    provider_snapshot: tuple | None = field(default=None, repr=False)
    attachment: Attachment | None = field(default=None, repr=False)
    pending_prompt: str = ""
    activity: _TurnActivity | None = None
    activity_hidden: bool = False
    diagnostics: AIDiagnostics = field(default_factory=AIDiagnostics)
    save_error: str = ""
    ui_request: RpcUIRequest | None = None
    ui_answer: asyncio.Future[dict[str, Any] | None] | None = None
    ui_choice: int = 0
    ui_other: str = ""
    settled: bool = True
    advice_only: bool = False
    placeholder: bool = False
    last_turn_id: str = ""
    last_turn_home: str = ""
    last_turn_paths: tuple[str, ...] = ()
    last_turn_status: str = ""

    def __post_init__(self) -> None:
        if not self.omp_session_id:
            self.omp_session_id = self.id

    @property
    def label(self) -> str:
        if self.status == "working":
            return "Busy"
        if not self.settled:
            return "Settling"
        if self.status == "error":
            return "Error"
        if self.status == "cancelled":
            return "Cancelled"
        return "Ready" if self.unread or not self.turns else "Seen"

    @cached_property
    def _scope(self) -> tuple[str, ...]:
        try:
            parts = json.loads(self.target_key)
        except (ValueError, TypeError):
            return ()
        return tuple(parts) if isinstance(parts, list) and all(isinstance(p, str) for p in parts) else ()

    @property
    def source_key(self) -> str | None:
        return self._scope[1] if len(self._scope) >= 2 else None

    @property
    def is_workspace_chat(self) -> bool:
        return len(self._scope) >= 2 and self._scope[0] in {"workspace", "dbt"}

    def matches_target(self, target: AITarget) -> bool:
        if target.model_folder is not None or target.parameters is not None:
            return self.target_key == target.key
        return self.is_workspace_chat and self.source_key == target.identity[0]

    @property
    def model_folder(self) -> str | None:
        return self._scope[3] if len(self._scope) == 4 and self._scope[0] == "new-model" else None

    @property
    def target_label(self) -> str:
        if self.target is not None:
            return self.target.page_label
        if self.model_folder is not None:
            return f"New model in {self.model_folder}/" if self.model_folder else "New dbt model"
        if len(self._scope) == 2 and self._scope[0] == "workspace":
            return f"Workspace · {self._scope[1]}"
        if len(self._scope) == 3:
            mode, source, identity = self._scope
            return f"{mode} · {source} · {identity[:8]}"
        return "Saved target"

    def saved(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "target_key": self.target_key,
            "title": self.title,
            "transcript": self.transcript,
            "input": self.input or self.pending_prompt,
            "turns": self.turns,
            "visible": self.visible,
            "selected": self.selected,
            "closed": self.closed,
            "status": self.status,
            "status_text": self.status_text,
            "unread": self.unread,
        }
        if self.effort is not None:
            record["effort"] = self.effort
        if self.provider_override:
            record["provider_override"] = self.provider_override
        if self.model_override:
            record["model_override"] = self.model_override
        if self.omp_session_id:
            record["omp_session_id"] = self.omp_session_id
        return record

    @property
    def page_id(self) -> str | None:
        return self._scope[2] if len(self._scope) == 3 and self._scope[0] in {"workspace", "dbt"} else None


class AIChats:
    """One app-owned OMP session & chat registry shared by all workspace/function views."""

    def __init__(self, app, session, *, page_current: Callable[[AITarget], bool] | None = None) -> None:
        self.app = app
        self.session = session
        self._page_current = page_current
        self.chats: dict[str, AIChat] = {}
        allowed_fields = {
            "target_key", "title", "transcript", "input", "turns", "visible",
            "selected", "closed", "status", "status_text", "unread",
            "effort", "provider_override", "model_override", "omp_session_id",
        }
        for key, saved in session.load_chats().items():
            filtered = {k: v for k, v in saved.items() if k in allowed_fields}
            chat = AIChat(id=key, **filtered)
            if chat.status == "working":
                chat.status = "cancelled"
                chat.status_text = "Interrupted by shutdown; send again to resume. No request was auto-resumed."
                chat.unread = True
            elif chat.status == "idle" and chat.turns:
                chat.status_text = "Conversation restored. Send to continue this OMP session."
            self.chats[key] = chat
        self.runtime = OmpSessionRuntime(
            session.storage_path.parent,
            configured_omp_bin=session.omp_bin,
            transport_factory=getattr(session, "omp_transport_factory", None),
        )
        self.context_tasks: set[asyncio.Task] = set()
        self._background_tasks: set[asyncio.Task] = set()
        self.closing = False

    def _spawn_bg(self, coro) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = loop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def panels(self):
        for screen in self.app.screen_stack:
            for panel in screen.query(AIPanel):
                if panel.is_mounted and panel._ready and panel._composer is not None and panel._composer.is_mounted:
                    yield panel

    def _foreground(self, chat: AIChat, panel: AIPanel) -> bool:
        return (
            panel.chat_id == chat.id
            and panel.display
            and panel.is_on_screen
            and panel.screen is self.app.screen
            and chat.source_key == self.session.source_key()
        )

    def is_read(self, chat: AIChat) -> bool:
        return any(self._foreground(chat, panel) for panel in self.panels())

    def changed(self, chat: AIChat) -> None:
        if self.closing or self.chats.get(chat.id) is not chat:
            return
        for panel in self.panels():
            if panel.chat_id == chat.id:
                panel._draw_chat()
        self.refresh_conversations()

    def refresh_conversations(self) -> None:
        refresh_badges = getattr(self.app, "refresh_model_badges", None)
        if callable(refresh_badges):
            refresh_badges()
        for screen in self.app.screen_stack:
            for pane in screen.query(ConversationTabs):
                if pane.is_mounted:
                    pane.refresh_chats()

    def effective_config(self, chat: AIChat | None) -> client.AIConfig:
        base = self.session.ai_config
        if chat is None:
            return base
        if chat.provider_override:
            try:
                base = self.session.ai_provider_config(chat.provider_override)
            except ValueError:
                pass
        overrides: dict[str, Any] = {}
        if chat.model_override:
            overrides["model"] = chat.model_override
        if chat.effort is not None:
            overrides["effort"] = chat.effort
        return replace(base, **overrides) if overrides else base

    def persist(self, chat: AIChat) -> None:
        if self.chats.get(chat.id) is not chat:
            return
        if chat.placeholder:
            if (
                not chat.input
                and not chat.turns
                and not chat.transcript
                and chat.title == "New chat"
                and chat.effort is None
                and not chat.provider_override
                and not chat.model_override
            ):
                return
            chat.placeholder = False
        try:
            record = chat.saved()
            client.reject_credentials(record, client.credential_values(self.effective_config(chat)))
            self.session.save_chat(chat.id, record)
        except client.CredentialEcho:
            chat.save_error = "This chat contains a configured credential and was not saved."
        except ValueError:
            chat.save_error = "AI chat could not be saved. Your draft remains available in this session."
        else:
            chat.save_error = ""

    def create(self, target: AITarget, *, visible: bool = False, draft: str = "", placeholder: bool = False) -> AIChat:
        chat_id = str(uuid4())
        chat = AIChat(chat_id, target.key, visible=visible, input=draft, omp_session_id=chat_id, placeholder=placeholder)
        self.chats[chat.id] = chat
        self.select(chat)
        return chat

    @staticmethod
    def _same_scope(first: AIChat, second: AIChat) -> bool:
        if first.is_workspace_chat and second.is_workspace_chat:
            return first.source_key == second.source_key
        return first.target_key == second.target_key

    def for_target(self, target: AITarget) -> AIChat | None:
        candidates = [chat for chat in self.chats.values() if chat.matches_target(target) and not chat.closed]
        return next((chat for chat in candidates if chat.selected), candidates[-1] if candidates else None)

    def select(self, chat: AIChat) -> None:
        for previous in self.chats.values():
            if self._same_scope(previous, chat) and previous.selected and previous is not chat:
                previous.selected = False
                self.persist(previous)
        chat.selected = True
        chat.closed = False
        self.persist(chat)
        self.changed(chat)

    def close_tab(self, chat_id: str) -> None:
        """Close a tab, retaining its history and pooling settled OMP workers."""
        chat = self.chats.get(chat_id)
        if self.closing or chat is None or chat.closed or chat.source_key != self.session.source_key():
            return
        views = [panel for panel in self.panels() if panel.chat_id == chat_id]
        for panel in views:
            panel._flush_chat()
            panel.detach_chat()
        chat.closed = True
        chat.visible = False
        chat.selected = False
        if chat.worker is None:
            self._spawn_bg(self.runtime.release_chat(chat.omp_session_id or chat_id))
        if chat.placeholder:
            del self.chats[chat_id]
        else:
            self.persist(chat)
        for panel in views:
            if panel.display:
                panel.open()
        self.refresh_conversations()

    def discard(self, chat_ids: list[str]) -> None:
        """Revoke requests and detach views before any autosave can run again."""
        removed = set(chat_ids)
        for chat_id in removed:
            chat = self.chats.pop(chat_id, None)
            if chat is None:
                continue
            chat.generation += 1
            self._clear_ui_request(chat)
            if chat.worker is not None:
                chat.worker.cancel()
                chat.worker = None
            self._spawn_bg(self.runtime.cancel_chat(chat.omp_session_id or chat_id))
            chat.pending_prompt = ""
            chat.activity = None
        for panel in self.panels():
            if panel.chat_id in removed:
                panel.detach_chat()
        self.refresh_conversations()

    def delete(self, chat_id: str) -> None:
        chat = self.chats.get(chat_id)
        if chat is None:
            return
        source_key = chat.source_key or self.session.source_key()
        session_key = chat.omp_session_id or chat_id
        self.discard([chat_id])
        self._spawn_bg(self.runtime.delete_chat(source_key, session_key))
        try:
            self.session.delete_chats([chat_id])
        except ValueError as exc:
            self.app.notify(
                "Conversation removed from this session, but deletion could not be saved. " + str(exc),
                title="Conversation deletion not saved",
                severity="error",
                timeout=15,
            )

    def _run_fix_is_ignored_only(self, request: RunFixRequest) -> bool:
        dbt_ext = get_dbt_extension()
        if dbt_ext is None:
            return False
        try:
            project = open_project_files(request.project)
            if project is None:
                return False
            ignored = dbt_ext.ignore_class()(project)
        except (DbtError, OSError):
            return False
        path_count = 0
        ignored_count = 0
        for item in request.failures:
            if not item.path:
                continue
            path_count += 1
            try:
                rel = project.editable_path(item.path).relative_to(project.root).as_posix()
                if ignored.match_file(rel):
                    ignored_count += 1
            except (DbtError, OSError, ValueError):
                pass
        return path_count > 0 and ignored_count == path_count and (not request.fix_all or not request.messages)

    def _build_failure_context(self, request: RunFixRequest, *, advice_only: bool) -> str:
        payload = {
            "run_id": request.run_id,
            "run_label": request.label,
            "dbt_target": request.target,
            "run_status": request.status,
            "exit_code": request.exit_code,
            "mode": "fix_all" if request.fix_all else "fix_one",
            "ignored_only_advice": advice_only,
            "messages": list(request.messages[:40]),
            "failures": [
                {
                    "unique_id": item.unique_id,
                    "status": item.status,
                    "reason": item.reason,
                    "path": item.path,
                    "line": item.row + 1 if item.row is not None and item.row >= 0 else None,
                    "parents": list(item.parents),
                    "failure_count": item.failure_count,
                    "test_kind": item.test_kind,
                }
                for item in request.failures
            ],
        }
        return json.dumps(payload, ensure_ascii=False)

    def start(
        self,
        chat: AIChat,
        target: AITarget,
        prompt: str,
        *,
        problem: Literal["repair", "advice"] | None = None,
        problem_offset: int = 0,
        run_fix: RunFixRequest | None = None,
        skill_override: str = "",
    ) -> bool:
        if self.closing or self.chats.get(chat.id) is not chat:
            return False
        steering = chat.worker is not None
        if steering:
            self._supersede(chat)
        if not chat.matches_target(target):
            chat.status_text = "This chat belongs to another target. Open that target or start a new chat."
            self.changed(chat)
            return False
        if self.session.busy and not (self.context_tasks and self.session.busy == "AI context lookup running"):
            chat.status_text = f"{self.session.busy}; wait for it to finish before sending."
            self.changed(chat)
            return False
        config = self.effective_config(chat)
        source_secrets = [
            *(profile.get("password", "") for profile in self.session.postgres_profiles),
            *(source.postgres.get("password", "") for source in self.session.sources.values()),
            *(profile.get("api_token", "") for profile in self.session.d1_profiles),
            *(
                getattr(source.con, "api_token", "")
                for source in self.session.sources.values()
                if source.kind == "d1-live"
            ),
        ]
        chat.diagnostics.protect([config.api_key, config.headers, *source_secrets])
        try:
            config.validate()
        except CredentialError as exc:
            chat.status_text = str(exc)
            self.changed(chat)
            return False
        except ValueError:
            chat.status_text = _SETUP_REQUIRED
            self.changed(chat)
            return False
        secrets = client.credential_values(config)
        chat.diagnostics.protect(list(secrets))
        try:
            client.reject_credentials(prompt, secrets)
        except client.CredentialEcho:
            chat.status_text = "Remove the configured credential before sending this message."
            self.changed(chat)
            return False
        if target.unavailable and problem != "advice":
            chat.status_text = target.unavailable
            self.changed(chat)
            return False

        source_key = chat.source_key or self.session.source_key(target.source_id)
        source = self.session.sources.get(target.source_id) or self.session.source
        attachment = chat.attachment
        generation = chat.generation + 1

        # Evidence-attached sends stay on isolated stateless single-shot transport (zero history, zero tools).
        if attachment is not None:
            dbt_ext = get_dbt_extension()
            if dbt_ext is None:
                chat.status_text = "Evidence review requires the datapug-dbt extension."
                self.changed(chat)
                return False
            ai_evidence, _ = dbt_ext.evidence_module()
            try:
                attachment.check()
            except DbtError as exc:
                chat.status_text = str(exc)
                self.changed(chat)
                return False
            messages = [
                {"role": "system", "content": ai_evidence.EVIDENCE_SYSTEM},
                {
                    "role": "user",
                    "content": json.dumps(
                        {"reviewed_evidence": json.loads(attachment.preview), "question": prompt},
                        ensure_ascii=False,
                    ),
                },
            ]
            chat.target = target
            chat.advice_only = True
            chat.generation = generation
            chat.provider_snapshot = (
                self.session.ai_provider_revision,
                self.session.ai_execution_permission_revision,
                config,
            )
            chat.turns += 1
            if chat.title == "New chat":
                chat.title = " ".join(prompt.split())[:80]
            chat.pending_prompt = prompt
            chat.transcript += f"You: {prompt}\n\n"
            chat.input = ""
            chat.activity = _TurnActivity("Waiting for evidence reply")
            chat.status = "working"
            chat.settled = True
            chat.unread = False
            chat.status_text = ""
            chat.worker = self.app.run_worker(
                partial(
                    self._respond_evidence,
                    chat,
                    config,
                    messages,
                    generation,
                    self.session.ai_usage_recorder(source_key, "utility"),
                ),
                name=f"AI evidence: {chat.title}",
                group=f"ai-{chat.id}",
                exclusive=False,
                exit_on_error=False,
            )
            self.persist(chat)
            self.changed(chat)
            return True

        # Ensure runtime has latest configured binary & test transport factory.
        self.runtime.configured_omp_bin = self.session.omp_bin
        if getattr(self.session, "omp_transport_factory", None) is not None:
            self.runtime._transport_factory = self.session.omp_transport_factory

        advice_only = (problem == "advice") or (run_fix is not None and self._run_fix_is_ignored_only(run_fix))
        dbt_home = target.dbt_home if (self.session.dbt_enabled and not advice_only) else ""
        before_commit: str | None = None
        dbt_cli_hint = ""
        if dbt_home:
            # Auto-save clean-revision dirty dbt tabs before OMP inspects/edits files on disk.
            autosave: Callable[[str], list[str]] | None = getattr(self.app, "_autosave_dirty_dbt_files", None)
            if callable(autosave):
                try:
                    saved_paths = autosave(dbt_home)
                except DbtError as exc:
                    chat.status_text = str(exc)
                    self.changed(chat)
                    return False
                if saved_paths:
                    chat.diagnostics.record("Autosaved open dbt tabs", ", ".join(saved_paths))
                    if hasattr(self.app, "_ai_target") and target.model_folder is None and target.parameters is None:
                        target = self.app._ai_target()
            diff_ctrl = getattr(self.app, "diff_controller", None)
            if diff_ctrl is not None:
                try:
                    before_commit = diff_ctrl.begin_omp_turn(dbt_home)
                except DbtError as exc:
                    chat.status_text = str(exc)
                    self.changed(chat)
                    return False
            hint_fn: Callable[[str, DbtTargetSettings | None], str] | None = getattr(self.app, "_dbt_cli_hint", None)
            if callable(hint_fn):
                dbt_cli_hint = hint_fn(dbt_home, target.dbt_settings)

        # Select skill and task envelope cleanly from launcher context.
        if skill_override:
            skill = skill_override
            action_id = skill_override
        elif problem is not None:
            skill = "diagnostic-repair"
            action_id = "problem-advice" if advice_only else "problem-repair"
        elif run_fix is not None:
            skill = "dbt-repair"
            action_id = "dbt-run-fix-all" if run_fix.fix_all else "dbt-run-fix"
        elif target.parameters is not None:
            skill = "local-function-authoring"
            action_id = "function-chat"
        elif target.model_folder is not None:
            skill = "dbt-model-authoring"
            action_id = "dbt-new-model"
        elif dbt_home:
            skill = "dbt-model-authoring"
            action_id = "dbt-chat"
        else:
            skill = "sql-authoring"
            action_id = "sql-chat"

        failure_ctx = self._build_failure_context(run_fix, advice_only=advice_only) if run_fix is not None else ""
        diagnostic_ctx = ""
        if problem is not None:
            diagnostic_ctx = json.dumps(
                {
                    "mode": problem,
                    "offset": problem_offset,
                    "file": target.dbt_file[1] if target.dbt_file else target.page_label,
                    "diagnostic": prompt[:4000],
                },
                ensure_ascii=False,
            )

        if advice_only:
            native_tools: tuple[str, ...] = ()
        elif dbt_home:
            native_tools = self.session.ai_allowed_native_tools
        else:
            native_tools = ("ask",) if "ask" in self.session.ai_allowed_native_tools else ()
        approval_mode: Literal["yolo", "write"] = "yolo" if self.session.ai_auto_approve_tools else "write"
        envelope = TaskEnvelope(
            action_id=action_id,
            skill=skill,
            request_class="agent",
            source_key=source_key,
            dialect=source.dialect,
            server_version=source.server_version,
            connected=self.session.source_connected(source.id),
            dbt_enabled=bool(dbt_home),
            project_root=dbt_home,
            target_label=target.page_label,
            page_id=str(target.identity[-1]) if len(target.identity) > 1 else "",
            file_path=target.dbt_file[1] if target.dbt_file else "",
            model_folder=target.model_folder or "",
            function_name=target.function_name,
            dbt_preferences=self.session.dbt_preferences,
            repo_style_note=self.session.repo_style_note(
                home=dbt_home, file_path=target.dbt_file[1] if target.dbt_file else "",
            ),
            metadata_cache_info=self.session.schema_cache_info(source.id),
            dbt_cli_hint=dbt_cli_hint,
            failure_context=failure_ctx,
            diagnostic_context=diagnostic_ctx,
            advice_only=advice_only,
            task_elapsed_seconds=self.session.ai_task_elapsed_seconds,
            allowed_native_tools=native_tools,
            approval_mode=approval_mode,
            restricted_folders=self.session.ai_restricted_folders,
        )

        schema = self.session.schema_for(source.id) if self.session.ai_allow_schema_refreshes else None
        turn_context = build_turn_context(
            envelope,
            document=target.document,
            schema=schema,
            allow_schema=self.session.ai_allow_schema_refreshes,
            parameters=target.parameters,
            function_details=target.details,
        )
        turn_prompt = compose_turn_prompt(prompt, turn_context)
        try:
            client.reject_credentials(turn_prompt, secrets)
        except client.CredentialEcho:
            chat.status_text = "The open SQL draft or prompt contains a configured credential; nothing was sent."
            self.changed(chat)
            return False

        def gen_check() -> bool:
            return (
                not self.closing
                and self.chats.get(chat.id) is chat
                and chat.generation == generation
                and self._provider_current(chat)
            )

        async def ask_ui_request(req: RpcUIRequest) -> dict[str, Any] | None:
            return await self._prompt_ui(chat, generation, req)

        def read_current_sql() -> dict[str, Any]:
            reader: Callable[[AITarget], dict[str, Any]] | None = getattr(self.app, "_ai_read_current_sql", None)
            if callable(reader):
                return reader(target)
            return {
                "mode": "function" if target.parameters is not None else "sql_page",
                "title": target.page_label,
                "sql": target.document,
                "dialect": source.dialect,
            }

        async def edit_current_sql(sql: str, description: str) -> dict[str, Any]:
            editor_fn: Callable[[AITarget, str, str], dict[str, Any]] | None = getattr(
                self.app, "_ai_edit_current_sql", None
            )
            if not callable(editor_fn):
                raise ValueError("Editing scratch SQL tabs is not supported in this view.")
            return editor_fn(target, sql, description)

        async def create_sql_page(title: str, sql: str, description: str) -> dict[str, Any]:
            creator: Callable[[str, str, str], dict[str, Any]] | None = getattr(
                self.app, "_ai_create_sql_page", None
            )
            if not callable(creator):
                raise ValueError("Creating SQL tabs is not supported in this view.")
            return creator(title, sql, description)

        async def edit_function_draft(update: FunctionDraftUpdate) -> dict[str, Any]:
            fn_editor: Callable[[FunctionDraftUpdate], dict[str, Any]] | None = getattr(
                self.app, "_ai_edit_function_draft", None
            )
            if not callable(fn_editor):
                raise ValueError("Editing function drafts is not supported in this view.")
            return fn_editor(update)

        async def save_local_function(fn: FnDef) -> tuple[bool, str]:
            if not (self.session.ai_auto_approve_tools and self.session.ai_auto_accept):
                req = RpcUIRequest(
                    id=f"save-fn-{generation}-{fn.name}",
                    method="select",
                    title=f"Save local function '{fn.name}'",
                    message=(
                        f"Save local function '{fn.name}({format_parameters(fn)})' to this source's library?\n"
                        "Saving persists the local template without executing SQL."
                    ),
                    options=(
                        FormOption(value="cancel", label="Cancel", description="Do not save."),
                        FormOption(
                            value="save",
                            label=f"Save function {fn.name}",
                            description="Persist function definition (no SQL execution).",
                        ),
                    ),
                    approval=True,
                )
                reply = await ask_ui_request(req)
                if (reply or {}).get("value") != "save":
                    return False, "Function save declined by user."
            if not gen_check():
                return False, "Request cancelled or superseded before saving function."
            try:
                self.session.save_fn(fn.name, format_parameters(fn), fn.body, fn.doc)
                if hasattr(self.app, "refresh_functions"):
                    self.app.refresh_functions()
                chat.transcript += f'DataPug: Saved function "{fn.name}". Saving does not execute SQL.\n\n'
                self.persist(chat)
                self.changed(chat)
                return True, f'Saved function "{fn.name}" (no SQL executed).'
            except Exception as exc:
                return False, f"Failed to save function: {exc}"

        async def refresh_schema() -> str | None:
            if not self.session.source_connected(source.id):
                return "Source is disconnected; cannot refresh live schema."
            try:
                await asyncio.to_thread(self.session.reload_schema, source)
                if hasattr(self.app, "_refresh_tree"):
                    self.app._refresh_tree()
                return None
            except Exception as exc:
                return f"Schema refresh failed: {exc}"

        def on_tool_receipt(receipt: ToolReceipt) -> None:
            if chat.generation == generation and chat.activity is not None:
                label = _TOOL_LABELS.get(receipt.tool, "Tool")
                chat.activity.note(f"{label} ended" if receipt.ok else f"{label} error")
            chat.diagnostics.record(
                f"Tool receipt · {receipt.tool}",
                f"{'OK' if receipt.ok else 'ERR'}: {receipt.summary}",
            )

        broker = HostToolBroker(
            session=self.session,
            source=source,
            source_key=source_key,
            generation_check=gen_check,
            credentials=secrets,
            allow_sql_tools=not advice_only,
            allow_db_tools=not advice_only,
            allowed_tools=self.session.ai_allowed_host_tools,
            read_current_sql_cb=read_current_sql,
            edit_current_sql_cb=edit_current_sql,
            create_sql_page_cb=create_sql_page,
            edit_function_draft_cb=edit_function_draft,
            save_function_cb=save_local_function if not advice_only else None,
            refresh_schema_cb=refresh_schema if not advice_only else None,
            on_receipt=on_tool_receipt,
        )

        chat.target = target
        chat.advice_only = advice_only
        chat.generation = generation
        chat.settled = False
        chat.provider_snapshot = (
            self.session.ai_provider_revision,
            self.session.ai_execution_permission_revision,
            config,
        )
        chat.turns += 1
        if chat.title == "New chat":
            dbt_ext = get_dbt_extension()
            chat.title = (
                ({"advice": "Problem guidance", "repair": "Fix problem"}.get(problem) if problem is not None else None)
                or (dbt_ext.run_status_module().run_fix_title(run_fix) if run_fix is not None and dbt_ext is not None else None)
                or " ".join(prompt.split())[:80]
            )
        chat.pending_prompt = "" if problem or run_fix else prompt
        chat.transcript += f"You: {prompt}\n\n"
        chat.input = ""
        chat.activity = _TurnActivity("Steering" if steering else "Waiting for reply")
        chat.status = "working"
        chat.unread = False
        chat.status_text = ""
        chat.diagnostics.record(
            f"Turn {chat.turns} started (OMP native)",
            json.dumps(
                {
                    "skill": skill,
                    "approval_mode": approval_mode,
                    "auto_apply": self.session.ai_auto_accept,
                    "model": config.model,
                    "effort": config.effort or "provider default",
                    "connected": envelope.connected,
                    "dbt_enabled": envelope.dbt_enabled,
                    "native_tools": list(native_tools),
                    "prompt": prompt,
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        turn_id = uuid4().hex
        usage_cb = self.session.ai_usage_recorder(source_key, "chat")
        chat.worker = self.app.run_worker(
            partial(
                self._respond_omp,
                chat,
                config,
                secrets + secret_forms(source_secrets),
                envelope,
                broker,
                prompt,
                turn_prompt,
                turn_id,
                dbt_home,
                before_commit,
                generation,
                steering,
                usage_cb,
            ),
            name=f"AI: {chat.title}",
            group=f"ai-{chat.id}",
            exclusive=False,
            exit_on_error=False,
        )
        self.persist(chat)
        self.changed(chat)
        return True

    def _supersede(self, chat: AIChat) -> None:
        if chat.activity and chat.activity.reply.tell():
            chat.diagnostics.record("Interrupted assistant text", chat.activity.reply.getvalue())
        chat.transcript += "DataPug: Response interrupted by a follow-up.\n\n"
        chat.diagnostics.record("Turn steered", "Sending abort_and_prompt with new instruction.")
        self._clear_ui_request(chat)
        if chat.worker is not None:
            chat.worker.cancel()
        chat.generation += 1
        chat.worker = None
        chat.activity = None
        chat.pending_prompt = ""
        chat.status = "cancelled"
        chat.status_text = "Interrupted for follow-up."
        self.persist(chat)

    def _provider_current(self, chat: AIChat) -> bool:
        return chat.provider_snapshot == (
            self.session.ai_provider_revision,
            self.session.ai_execution_permission_revision,
            self.effective_config(chat),
        )

    def cancel_history_reads(self, source_key: str) -> None:
        for chat in self.chats.values():
            if chat.worker is not None and chat.source_key == source_key:
                self.cancel(chat)

    def providers_changed(self) -> None:
        """Revoke active workers and forwarder nonces on provider/permission changes."""
        self.runtime.configured_omp_bin = self.session.omp_bin
        self._spawn_bg(self.runtime.providers_changed())
        for chat in self.chats.values():
            if self._provider_current(chat):
                continue
            if chat.worker is not None:
                self.cancel(chat)
        for panel in self.panels():
            panel.target_changed()

    def _clear_ui_request(self, chat: AIChat) -> None:
        fut = chat.ui_answer
        chat.ui_request = None
        chat.ui_answer = None
        chat.ui_choice = 0
        chat.ui_other = ""
        if fut is not None and not fut.done():
            fut.set_result(None)

    async def _handle_rpc_ui_frame(self, chat: AIChat, generation: int, frame: dict[str, Any]) -> dict[str, Any] | None:
        req = build_ui_request(frame)
        if req.method == "cancel":
            if chat.ui_request is not None and (not req.target_id or chat.ui_request.id == req.target_id):
                self._clear_ui_request(chat)
                self.changed(chat)
            return None
        if req.method in {"notify", "setStatus", "setWidget", "setTitle", "set_editor_text"}:
            if req.message:
                chat.diagnostics.record(f"OMP UI ({req.method})", req.message[:500])
            return None
        if frame.get("approval") is True and not (req.method == "confirm" or req.method == "select" and req.options):
            chat.diagnostics.record("Unsupported approval cancelled", req.method)
            return {"cancelled": True}
        if req.method == "form" and (req.form is None or not req.form.supported):
            reason = req.form.unsupported_reason if req.form else "empty form"
            chat.diagnostics.record("Unsupported RPC form cancelled", reason)
            return {"cancelled": True}
        if req.method not in {"form", "select", "confirm", "input", "editor", "ask"}:
            chat.diagnostics.record("Unsupported RPC UI method cancelled", req.method)
            return {"cancelled": True}
        reply = await self._prompt_ui(chat, generation, req)
        if reply is None:
            return {"cancelled": True}
        return reply

    async def _prompt_ui(self, chat: AIChat, generation: int, req: RpcUIRequest) -> dict[str, Any] | None:
        if self.closing or generation != chat.generation or not self._provider_current(chat):
            return None
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any] | None] = loop.create_future()

        use_modal = req.method in {"form", "editor"} or (req.method == "ask" and len(req.questions) > 1)
        if use_modal:
            chat.ui_request = req
            chat.ui_answer = fut
            chat.status_text = f"Waiting for input: {req.title or req.method}"
            chat.unread = not self.is_read(chat)
            self.changed(chat)
            secrets = client.credential_values(self.effective_config(chat))

            def done_modal(result: dict[str, Any] | None) -> None:
                if not fut.done():
                    fut.set_result(result)

            self.app.push_screen(RpcFormModal(req, secrets=secrets), done_modal)
            try:
                return await fut
            finally:
                if chat.ui_answer is fut:
                    chat.ui_request = None
                    chat.ui_answer = None
                    if generation == chat.generation and chat.status == "working":
                        chat.status_text = ""
                        if chat.activity:
                            chat.activity.note("Input received")
                    self.changed(chat)

        normalized = req
        if req.method == "confirm":
            normalized = replace(
                req,
                method="select",
                approval=True,
                options=(
                    FormOption(value="false", label="Cancel", description="Decline"),
                    FormOption(value="true", label="Confirm", description="Approve"),
                ),
                initial_index=0,
            )
        elif req.method == "ask" and len(req.questions) == 1:
            q = req.questions[0]
            maybe_opts = q.get("options")
            raw_opts: list[Any] = maybe_opts if isinstance(maybe_opts, list) else []
            opts = tuple(
                FormOption(
                    value=str(o.get("value") or o.get("label") or "") if isinstance(o, dict) else str(o),
                    label=str(o.get("label") or o.get("value") or "") if isinstance(o, dict) else str(o),
                    description=str(o.get("description") or "") if isinstance(o, dict) else "",
                )
                for o in raw_opts
            )
            normalized = replace(
                req,
                method="select" if opts else "input",
                title=str(q.get("header") or req.title or "Clarification"),
                message=str(q.get("question") or req.message),
                options=opts,
                approval=False,
            )

        chat.ui_request = normalized
        chat.ui_answer = fut
        chat.ui_choice = normalized.initial_index
        chat.ui_other = normalized.message if normalized.method == "input" and normalized.raw.get("prefill") else ""
        chat.status_text = _WAITING_FOR_APPROVAL if normalized.approval else _WAITING_FOR_ANSWER
        chat.unread = not self.is_read(chat)
        self.persist(chat)
        self.changed(chat)
        try:
            result = await fut
            if req.method == "confirm" and isinstance(result, dict):
                return {"confirmed": result.get("value") == "true"}
            if req.method == "ask" and len(req.questions) == 1 and isinstance(result, dict):
                qid = str(req.questions[0].get("id") or "q1")
                return {"data": {qid: result.get("value", "")}}
            return result
        finally:
            if chat.ui_answer is fut:
                chat.ui_request = None
                chat.ui_answer = None
                chat.ui_choice = 0
                chat.ui_other = ""
                if generation == chat.generation and chat.status == "working":
                    chat.status_text = ""
                    if chat.activity:
                        chat.activity.note("Answer received")
                self.changed(chat)

    def answer_ui_request(self, chat: AIChat, value: str, *, is_other: bool = False) -> bool:
        req = chat.ui_request
        fut = chat.ui_answer
        if req is None or fut is None or fut.done():
            return False
        if not self._provider_current(chat) or self.closing or chat.closed:
            return False
        if req.approval and (is_other or not any(value == opt.value and not opt.disabled for opt in req.options)):
            chat.status_text = "Approvals require selecting one of the listed options."
            self.changed(chat)
            return False
        text = value.strip()
        if not text or len(text) > 2000:
            chat.status_text = "Choose an option or enter a nonempty answer (at most 2,000 characters)."
            self.changed(chat)
            return False
        if not req.secret:
            try:
                client.reject_credentials(text, client.credential_values(self.effective_config(chat)))
            except client.CredentialEcho:
                chat.status_text = "Remove the configured credential before sending this answer."
                self.changed(chat)
                return False
            chat.transcript += f"You ({'approval' if req.approval else 'answer'}): {text}\n\n"
            chat.diagnostics.record("Prompt answered", text)
        else:
            chat.transcript += "You: [secret input submitted]\n\n"
            chat.diagnostics.record("Secret input answered", "[redacted]")
        chat.status_text = "Continuing with your answer…"
        fut.set_result({"value": text})
        self.persist(chat)
        self.changed(chat)
        return True

    async def _respond_evidence(
        self,
        chat: AIChat,
        config: client.AIConfig,
        messages: list[dict],
        generation: int,
        on_usage: client.UsageCallback,
    ) -> None:
        try:
            attachment = chat.attachment
            assert attachment is not None

            def current() -> bool:
                return (
                    not self.closing
                    and generation == chat.generation
                    and self._provider_current(chat)
                    and chat.source_key == self.session.source_key()
                    and chat.attachment is attachment
                )

            dbt_ext = get_dbt_extension()
            if dbt_ext is None:
                raise DbtError("Evidence review requires the datapug-dbt extension.")
            ai_evidence, _ = dbt_ext.evidence_module()
            attachment.check()
            answer = await ai_evidence.reviewed_answer(config, messages, current, on_usage)
            attachment.check()
            chat.transcript += f"Assistant ({attachment.label}): {answer}\n\n"
            chat.pending_prompt = ""
            chat.status = "idle"
            chat.status_text = "Evidence reply complete. Nothing was changed or run."
        except asyncio.CancelledError:
            if generation == chat.generation:
                chat.status = "cancelled"
                chat.status_text = "Cancelled."
            raise
        except (DbtError, client.AIError) as exc:
            if generation == chat.generation:
                chat.status, chat.status_text = "error", str(exc)
        except Exception:
            if generation == chat.generation:
                chat.status, chat.status_text = "error", "Evidence explanation failed."
        finally:
            if generation == chat.generation:
                chat.worker = None
                self._recover_prompt(chat)
                chat.unread = not self.is_read(chat)
                self.persist(chat)
                self.changed(chat)

    def _finalize_omp_turn(
        self,
        chat: AIChat,
        *,
        dbt_home: str,
        before_commit: str | None,
        turn_id: str,
        prompt: str,
    ) -> int:
        """Record any workspace disk edits made by OMP into ShadowGit turn history and refresh IDE views."""
        if not dbt_home or not before_commit:
            return 0
        diff_ctrl = getattr(self.app, "diff_controller", None)
        if diff_ctrl is None:
            return 0
        auto_apply = self.session.ai_auto_accept
        record = diff_ctrl.finish_omp_turn(
            dbt_home,
            before_commit,
            turn_id=turn_id,
            chat_id=chat.id,
            chat_title=chat.title,
            turn_number=chat.turns,
            prompt=prompt,
            auto_apply=auto_apply,
        )
        if record is None:
            return 0
        chat.last_turn_id = record.turn_id
        chat.last_turn_home = dbt_home
        chat.last_turn_paths = record.paths
        chat.last_turn_status = record.status
        if auto_apply:
            source_key = chat.source_key or self.session.source_key()
            self.session.record_ai_accept(source_key, "chat", automatic=True)
        reconcile = getattr(self.app, "schedule_reconcile_workspace", None)
        if callable(reconcile):
            reconcile(
                dbt_home,
                paths=record.paths,
                reload_clean_pages=True,
                refresh_explorer=True,
                invalidate_index=True,
                delay=0.05,
            )
        return len(record.paths)

    async def _respond_omp(
        self,
        chat: AIChat,
        config: client.AIConfig,
        stream_secrets: tuple[str, ...],
        envelope: TaskEnvelope,
        broker: HostToolBroker,
        user_prompt: str,
        turn_prompt: str,
        turn_id: str,
        dbt_home: str,
        before_commit: str | None,
        generation: int,
        steering: bool,
        on_usage: client.UsageCallback,
    ) -> None:
        credentials = client._CredentialStream(stream_secrets)
        thinking_credentials = client._CredentialStream(stream_secrets)
        withheld = False
        session_key = chat.omp_session_id or chat.id

        def on_event(ev: RuntimeEvent) -> None:
            nonlocal withheld
            if self.closing or generation != chat.generation:
                return
            if ev.kind == "settled":
                chat.settled = True
                if chat.activity is None:
                    self.changed(chat)
                return
            activity = chat.activity
            if activity is None:
                return
            if ev.kind == "text_delta" and ev.text and not withheld:
                try:
                    activity.reply.write(credentials.feed(ev.text, final=False))
                except client.CredentialEcho:
                    withheld = True
                    activity.note("Reply withheld")
                    activity.add_step("! Reply withheld")
                else:
                    activity.note("Receiving reply")
            elif ev.kind == "thinking_delta":
                activity.note("Thinking")
                if ev.text and not activity.thinking_withheld:
                    try:
                        safe_thought = thinking_credentials.feed(ev.text, final=False)
                    except client.CredentialEcho:
                        activity.thinking_withheld = True
                        activity.thinking = ""
                        activity.stream_version += 1
                    else:
                        if safe_thought:
                            activity.append_thinking(safe_thought)
            elif ev.kind == "status":
                status = " ".join(ev.text[:96].split())
                try:
                    client.reject_credentials((ev.text, status), stream_secrets)
                except client.CredentialEcho:
                    return
                if status and status.isprintable():
                    activity.note(status)
                    prefix = "▸ Downloading OMP" if status.startswith("Downloading OMP") else ""
                    activity.add_step(f"▸ {status}", replace_prefix=prefix)
            elif ev.kind in {"tool_start", "tool_end"}:
                label = _TOOL_LABELS.get(ev.text, "Tool")
                hint = _safe_tool_hint(ev.text, ev.data, stream_secrets, dbt_home)
                detail = f"{label} · {hint}" if hint else label
                if ev.kind == "tool_start":
                    activity.tools += 1
                    activity.note(label)
                    activity.add_step(f"▸ {detail}")
                    chat.diagnostics.record("Tool start", detail)
                else:
                    failed = ev.data.get("isError") is True
                    activity.note(f"{label} error" if failed else f"{label} ended")
                    activity.add_step(f"{'✗' if failed else '✓'} {detail}")
                    chat.diagnostics.record("Tool end", detail)
                    # Live viewport refresh as OMP modifies files or runs commands in the project.
                    if not failed and dbt_home and ev.text in _MUTATING_NATIVE_TOOLS:
                        reconcile = getattr(self.app, "schedule_reconcile_workspace", None)
                        if callable(reconcile):
                            rel = hint if ev.text in {"edit", "write"} and hint else ""
                            reconcile(
                                dbt_home,
                                paths=(rel,) if rel else None,
                                reload_clean_pages=True,
                                refresh_explorer=True,
                                invalidate_index=True,
                                delay=0.08,
                            )
            elif ev.kind == "retry":
                if ev.text == "auto_retry_end":
                    activity.note("Retry ended")
                    activity.add_step("✓ Retry ended")
                else:
                    activity.retries += 1
                    activity.note("Retrying")
                    activity.add_step(f"▸ Retrying (attempt {activity.retries})")
                chat.diagnostics.record("Retry", activity.phase)
            elif ev.kind == "compaction":
                ended = ev.text.endswith("_end")
                activity.note("Compaction ended" if ended else "Compacting context")
                activity.add_step("✓ Compaction ended" if ended else "▸ Compacting context")
                chat.diagnostics.record("Compaction", activity.phase)
            elif ev.kind == "queue_update":
                activity.note("Queue updated")
            elif ev.kind == "yielded":
                chat.settled = bool(ev.data.get("settled", True))
            elif ev.kind == "error":
                activity.note("RPC error")
                activity.add_step("! RPC error")
                chat.diagnostics.record("RPC error", ev.text)

        def on_diag(label: str, detail: str) -> None:
            chat.diagnostics.record(label, detail)

        async def on_ui(frame: dict[str, Any]) -> dict[str, Any] | None:
            return await self._handle_rpc_ui_frame(chat, generation, frame)

        try:
            outcome = await self.runtime.run_turn(
                chat_id=session_key,
                envelope=envelope,
                prompt=turn_prompt,
                config=config,
                broker=broker,
                on_event=on_event,
                on_ui_request=on_ui,
                on_usage=on_usage,
                on_diagnostic=on_diag,
                abort_existing=steering,
                effort=config.effort,
            )
            if self.closing or generation != chat.generation or not self._provider_current(chat):
                raise asyncio.CancelledError

            if withheld:
                raise client.CredentialEcho()
            activity = chat.activity
            assert activity is not None
            activity.reply.write(credentials.feed("", final=True))
            answer = activity.reply.getvalue().strip()
            client.reject_credentials((answer, outcome.error_message), stream_secrets)
            if answer:
                chat.transcript += f"Assistant: {answer}\n\n"
            chat.pending_prompt = ""
            chat.settled = outcome.session_settled

            changed_count = self._finalize_omp_turn(
                chat,
                dbt_home=dbt_home,
                before_commit=before_commit,
                turn_id=turn_id,
                prompt=user_prompt,
            )

            if outcome.status == "aborted":
                chat.status = "cancelled"
                chat.status_text = (
                    f"Cancelled ({changed_count} file{'s' if changed_count != 1 else ''} updated on disk · Revert available)."
                    if changed_count
                    else "Cancelled."
                )
            elif outcome.status == "error":
                chat.status = "error"
                chat.status_text = outcome.error_message or "Agent turn failed. Open Logs for diagnostics."
            else:
                chat.status = "idle"
                if changed_count:
                    noun = "file" if changed_count == 1 else "files"
                    if self.session.ai_auto_accept:
                        chat.status_text = f"Updated {changed_count} {noun} (Applied · Revert available in AI Edits)."
                    else:
                        chat.status_text = f"Updated {changed_count} {noun} · Pending review (Keep or Revert)."
                elif envelope.advice_only:
                    chat.status_text = "Guidance only. Nothing was changed or run."
                else:
                    chat.status_text = _REPLY_COMPLETE
                if not chat.settled:
                    chat.status_text += " (Settling…)"
                chat.diagnostics.record("Response completed", chat.status_text)
        except asyncio.CancelledError:
            if generation == chat.generation:
                self._finalize_omp_turn(
                    chat,
                    dbt_home=dbt_home,
                    before_commit=before_commit,
                    turn_id=turn_id,
                    prompt=user_prompt,
                )
                chat.status = "cancelled"
                chat.status_text = "Cancelled. Any files already written are tracked in AI Edits."
            raise
        except client.CredentialEcho as exc:
            if generation == chat.generation:
                chat.status = "error"
                chat.status_text = str(exc)
        except (DbtError, client.AIError) as exc:
            if generation == chat.generation:
                self._finalize_omp_turn(
                    chat,
                    dbt_home=dbt_home,
                    before_commit=before_commit,
                    turn_id=turn_id,
                    prompt=user_prompt,
                )
                chat.status = "error"
                chat.status_text = str(exc) + " Open Logs for diagnostics."
                chat.diagnostics.record("Turn failed", str(exc))
        except Exception as exc:
            if generation == chat.generation:
                self._finalize_omp_turn(
                    chat,
                    dbt_home=dbt_home,
                    before_commit=before_commit,
                    turn_id=turn_id,
                    prompt=user_prompt,
                )
                locations = "\n".join(
                    f"{frame.f_code.co_filename}:{line} in {frame.f_code.co_name}"
                    for frame, line in traceback.walk_tb(exc.__traceback__)
                )
                chat.diagnostics.record(
                    "Internal failure",
                    type(exc).__name__ + ": exception text/locals withheld to protect secrets.\n" + locations,
                )
                chat.status = "error"
                chat.status_text = "The AI request could not complete. Open Logs for diagnostics."
        finally:
            if generation == chat.generation:
                chat.worker = None
                self._clear_ui_request(chat)
                self._recover_prompt(chat)
                if broker.saved_functions:
                    chat.status_text = (chat.status_text + "\nSaved functions: " + ", ".join(broker.saved_functions)).strip()
                chat.unread = not self.is_read(chat)
                self.persist(chat)
                self.changed(chat)

    def _recover_prompt(self, chat: AIChat) -> None:
        for panel in self.panels():
            if panel.chat_id == chat.id:
                panel._capture_input()
        if chat.pending_prompt and not chat.input:
            chat.input = chat.pending_prompt
            for panel in self.panels():
                if panel.chat_id == chat.id:
                    panel._set_input(chat.input)
        chat.pending_prompt = ""
        chat.activity = None

    def cancel(self, chat: AIChat) -> None:
        if chat.worker is None:
            return
        if chat.activity and chat.activity.reply.tell():
            chat.diagnostics.record("Incomplete assistant text", chat.activity.reply.getvalue())
        chat.diagnostics.record("Turn cancelled", "Cancelling active OMP turn.")
        chat.generation += 1
        self._clear_ui_request(chat)
        chat.worker.cancel()
        self._spawn_bg(self.runtime.cancel_chat(chat.omp_session_id or chat.id))
        chat.worker = None
        chat.status = "cancelled"
        chat.settled = True
        chat.status_text = "Cancelled. Any files already written are tracked in AI Edits."
        self._recover_prompt(chat)
        self.persist(chat)
        self.changed(chat)

    async def shutdown_async(self) -> None:
        self.closing = True
        for panel in self.panels():
            panel._flush_chat()
        for chat in self.chats.values():
            self.cancel(chat)
            self.persist(chat)
        await self.runtime.shutdown()

    def shutdown(self) -> None:
        self.closing = True
        for panel in self.panels():
            panel._flush_chat()
        for chat in self.chats.values():
            self.cancel(chat)
            self.persist(chat)
        self._spawn_bg(self.runtime.shutdown())


def chat_manager(app, session) -> AIChats:
    """Any editor host shares a single app lifetime, including lightweight hosts."""
    if not hasattr(app, "ai_chats"):
        app.ai_chats = AIChats(app, session)
    return app.ai_chats


class DeleteOptionList(OptionList):
    """Delete belongs to a highlighted roster row, never an editor field."""

    BINDINGS = [Binding("delete", "delete_selected", "Delete", show=False, id="list_delete_selected")]

    class DeleteRequested(Message):
        def __init__(self, option_list: DeleteOptionList, option_id: str) -> None:
            super().__init__()
            self.option_list = option_list
            self.option_id = option_id

        @property
        def control(self) -> DeleteOptionList:
            return self.option_list

    def action_delete_selected(self) -> None:
        if self.highlighted is not None and self.option_count:
            option_id = self.get_option_at_index(self.highlighted).id
            if option_id is not None:
                self.post_message(self.DeleteRequested(self, option_id))


class ConversationTab(Horizontal):
    """One durable chat with separate select and close controls."""

    def __init__(self, chat_id: str) -> None:
        super().__init__(id=f"conversation-{chat_id}")
        self.chat_id = chat_id

    def compose(self) -> ComposeResult:
        yield Button("New chat", classes="conversation-select", compact=True)
        yield Button(
            "×",
            classes="conversation-close",
            compact=True,
            tooltip="Close tab (Ctrl+W / Delete); retain history and running request",
        )


class ConversationTabs(Horizontal, can_focus=True):
    """Source-isolated recent chats, independent of request lifetime."""

    if TYPE_CHECKING:
        @property
        def app(self) -> DataPugApp: ...

    BINDINGS = [
        Binding("left", "previous_chat", "Previous chat", show=False, priority=True),
        Binding("right", "next_chat", "Next chat", show=False, priority=True),
        Binding("home", "first_chat", "First chat", show=False, priority=True),
        Binding("end", "last_chat", "Last chat", show=False, priority=True),
        Binding("ctrl+w,delete", "close_chat", "Close chat", show=False, priority=True),
        Binding("ctrl+n", "new_chat", "New chat", show=False, priority=True),
        Binding("h", "history", "Chat history", show=False),
    ]
    COMPONENT_CLASSES = {
        "conversation--busy",
        "conversation--ready",
        "conversation--seen",
        "conversation--error",
        "conversation--cancelled",
    }

    class Selected(Message):
        def __init__(self, chat_id: str) -> None:
            super().__init__()
            self.chat_id = chat_id

    class NewChatRequested(Message):
        pass

    def compose(self) -> ComposeResult:
        yield HorizontalScroll(id="conversation-strip", can_focus=False)

    @property
    def has_choices(self) -> bool:
        manager = self.app.ai_chats
        source = manager.session.source_key()
        active = {panel.chat_id for panel in manager.panels() if panel.display}
        return any(
            chat.id not in active and chat.source_key == source and not chat.closed
            for chat in manager.chats.values()
        )

    def on_mount(self) -> None:
        self.refresh_chats()

    def refresh_chats(self) -> None:
        if not self.is_mounted or getattr(self, "_refresh_pending", False):
            return
        self._refresh_pending = True
        self.call_after_refresh(self._sync_tabs)

    async def _sync_tabs(self) -> None:
        self._refresh_pending = False
        if not self.is_mounted or not hasattr(self.app, "ai_chats"):
            return
        manager = self.app.ai_chats
        source_key = manager.session.source_key()
        chats = [chat for chat in manager.chats.values() if chat.source_key == source_key and not chat.closed]
        active = {panel.chat_id for panel in manager.panels() if panel.display}
        strip = self.query_one("#conversation-strip", HorizontalScroll)
        show = any(chat.id not in active for chat in chats)
        if not show and self.has_focus_within:
            for panel in manager.panels():
                if panel.display:
                    panel.query_one("#ai-more").focus()
        self.can_focus = strip.display = show
        self.styles.height = None if show else 0
        keep = {chat.id for chat in chats}
        tabs = {tab.chat_id: tab for tab in strip.query(ConversationTab)}
        for chat_id, tab in list(tabs.items()):
            if chat_id not in keep:
                await tab.remove()
                del tabs[chat_id]
        for chat in reversed(chats):
            tab = tabs.get(chat.id)
            if tab is None:
                tab = ConversationTab(chat.id)
                if strip.children:
                    await strip.mount(tab, before=0)
                else:
                    await strip.mount(tab)
            if not self.is_mounted or not tab.is_mounted:
                continue
            try:
                button = tab.query_one(".conversation-select", Button)
            except NoMatches:
                continue
            cls_key = "busy" if chat.label.lower() == "settling" else chat.label.lower()
            style = self.get_component_rich_style("conversation--" + cls_key, partial=True)
            title = " ".join(chat.title.split()) or "New chat"
            button.label = Text.assemble(("● ", style), title)
            details = Content(f"{title} · {chat.label}\n{chat.target_label}\n{chat.status_text}")
            if tab.tooltip != details:
                tab.tooltip = button.tooltip = details
            tab.set_class(chat.id in active, "selected")

    def _focused_tab(self) -> ConversationTab | None:
        focused = self.screen.focused
        if focused is not None:
            for widget in (focused, *focused.ancestors):
                if isinstance(widget, ConversationTab):
                    return widget
        return None

    def _move(self, direction: int, *, edge: bool = False) -> None:
        tabs = list(self.query(ConversationTab))
        if not tabs:
            return
        focused = self._focused_tab()
        index = tabs.index(focused) if focused in tabs else (-1 if direction > 0 else 0)
        index = (0 if direction > 0 else len(tabs) - 1) if edge else (index + direction) % len(tabs)
        button = tabs[index].query_one(".conversation-select", Button)
        button.focus()
        button.scroll_visible(animate=False)

    def action_previous_chat(self) -> None:
        self._move(-1)

    def action_next_chat(self) -> None:
        self._move(1)

    def action_first_chat(self) -> None:
        self._move(1, edge=True)

    def action_last_chat(self) -> None:
        self._move(-1, edge=True)

    def action_close_chat(self) -> None:
        tab = self._focused_tab()
        if tab is not None:
            self.app.ai_chats.close_tab(tab.chat_id)

    def action_new_chat(self) -> None:
        self.post_message(self.NewChatRequested())

    def action_history(self) -> None:
        self.app.push_screen(ConversationHistory(self.app.ai_chats), self._history_selected)

    def _history_selected(self, chat_id: str | None) -> None:
        if chat_id is not None:
            self.post_message(self.Selected(chat_id))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button = event.button
        if isinstance(button.parent, ConversationTab):
            if button.has_class("conversation-close"):
                self.app.ai_chats.close_tab(button.parent.chat_id)
            else:
                self.post_message(self.Selected(button.parent.chat_id))


class ConversationHistory(ModalScreen[str | None]):
    """Closing is reversible; only explicit Delete revokes saved history."""

    BINDINGS = [Binding("escape", "dismiss", "Back", show=False)]

    def __init__(self, manager: AIChats) -> None:
        super().__init__()
        self.manager = manager

    def compose(self) -> ComposeResult:
        with Vertical(id="conversation-history-dialog"):
            yield Static("Conversation history", classes="pane-title", markup=False)
            yield Static("Enter reopens · Delete permanently removes and cancels · Escape returns", markup=False)
            yield DeleteOptionList(id="conversation-history-list")
            yield Static("No saved chats for this source.", id="conversation-history-empty", markup=False)
            with Horizontal(id="conversation-history-actions"):
                yield Button("Open", id="conversation-history-open", compact=True)
                yield Button("Delete permanently", id="conversation-history-delete", compact=True)
                yield Button("Back", id="conversation-history-back", compact=True)

    def on_mount(self) -> None:
        self.refresh_chats()
        self.query_one(DeleteOptionList).focus()

    def refresh_chats(self) -> None:
        options = self.query_one(DeleteOptionList)
        selected = options.highlighted or 0
        chats = [
            chat
            for chat in reversed(self.manager.chats.values())
            if chat.source_key == self.manager.session.source_key()
        ]
        options.clear_options()
        options.add_options(
            Option(
                Text(f"{chat.title} · {chat.label}{' · closed' if chat.closed else ''}\n{chat.target_label}"),
                id=chat.id,
            )
            for chat in chats
        )
        if chats:
            options.highlighted = min(selected, len(chats) - 1)
        self.query_one("#conversation-history-empty").display = not chats
        self.query_one("#conversation-history-open", Button).disabled = not chats
        self.query_one("#conversation-history-delete", Button).disabled = not chats

    @on(OptionList.OptionSelected)
    def _selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option.id)

    @on(DeleteOptionList.DeleteRequested)
    def _delete(self, event: DeleteOptionList.DeleteRequested) -> None:
        event.stop()
        self.manager.delete(event.option_id)
        self.refresh_chats()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        options = self.query_one(DeleteOptionList)
        if event.button.id == "conversation-history-back":
            self.dismiss(None)
        elif event.button.id == "conversation-history-delete":
            options.action_delete_selected()
        elif options.highlighted is not None:
            self.dismiss(options.get_option_at_index(options.highlighted).id)


class ChatModelScreen(ModalScreen[tuple[str, str] | None]):
    """Per-chat provider/model override without mutating global provider settings."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ChatModelScreen { align: center middle; background: $background; }
    #chat-model-form { width: 68; max-width: 100%; height: auto; max-height: 100%; padding: 0 1; border: round $accent; }
    #chat-model-form Static { height: auto; margin-top: 1; }
    #chat-model-buttons { height: auto; margin-top: 1; }
    #chat-model-buttons Button { margin-right: 1; width: auto; min-width: 0; padding: 0 1; }
    """

    def __init__(self, chat: AIChat, session) -> None:
        super().__init__()
        self.chat = chat
        self.session = session

    def compose(self) -> ComposeResult:
        active_name = next(
            (p["name"] for p in self.session.ai_providers if p["id"] == self.session.active_ai_provider),
            "not configured",
        )
        provider_opts = [
            (f"Inherit active provider ({active_name})", ""),
            *[(f"{p['name']} ({p['config'].get('model', '')})", p["id"]) for p in self.session.ai_providers],
        ]
        current_prov = self.chat.provider_override if any(p[1] == self.chat.provider_override for p in provider_opts) else ""
        with VerticalScroll(id="chat-model-form", can_focus=False):
            yield Static("Chat model · per-chat override", classes="pane-title")
            yield Static("Changes apply to subsequent turns in this chat only (no silent model fallback).")
            yield Static("Provider")
            yield Select(provider_opts, value=current_prov, allow_blank=False, id="chat-model-provider")
            yield Static("Model ID override (leave blank to use provider default)")
            yield Input(
                self.chat.model_override,
                placeholder=self.session.ai_config.model or "Provider default",
                id="chat-model-id",
            )
            with Horizontal(id="chat-model-buttons"):
                yield Button("Save", id="chat-model-save", variant="primary", compact=True)
                yield Button("Inherit default", id="chat-model-reset", compact=True)
                yield Button("Cancel", id="chat-model-cancel", compact=True)

    @on(Button.Pressed, "#chat-model-save")
    def _save(self) -> None:
        prov = self.query_one("#chat-model-provider", Select).value
        model = self.query_one("#chat-model-id", Input).value.strip()
        self.dismiss((prov if isinstance(prov, str) else "", model))

    @on(Button.Pressed, "#chat-model-reset")
    def _reset(self) -> None:
        self.dismiss(("", ""))

    @on(Button.Pressed, "#chat-model-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ChatReasoningScreen(ModalScreen[tuple[bool, str | None]]):
    """Edit the next turn's unified OMP effort override without changing provider settings."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ChatReasoningScreen { align: center middle; background: $background; }
    #chat-reasoning-form { width: 56; max-width: 100%; height: auto; max-height: 100%; padding: 0 1; border: round $accent; }
    #chat-reasoning-form Static { height: auto; margin-top: 1; }
    #chat-reasoning-buttons { height: auto; margin-top: 1; }
    #chat-reasoning-buttons Button { margin-right: 1; min-width: 10; }
    """

    def __init__(self, chat: AIChat, config: client.AIConfig) -> None:
        super().__init__()
        self.chat = chat
        self.config = config

    def compose(self) -> ComposeResult:
        default = self.config.effort or "provider default"
        value = "inherit" if self.chat.effort is None else self.chat.effort
        with VerticalScroll(id="chat-reasoning-form", can_focus=False):
            yield Static("Chat effort · next turn", classes="pane-title")
            yield Static("Unified OMP effort level (does not change global provider settings).")
            yield Select(
                [
                    (f"Inherit ({default})", "inherit"),
                    *[(item or "Provider default", item) for item in client.EFFORT_LEVELS],
                ],
                value=value,
                allow_blank=False,
                id="chat-effort",
            )
            with Horizontal(id="chat-reasoning-buttons"):
                yield Button("Save", id="chat-reasoning-save", variant="primary")
                yield Button("Cancel", id="chat-reasoning-cancel")

    @on(Button.Pressed, "#chat-reasoning-save")
    def _save(self) -> None:
        val = self.query_one("#chat-effort", Select).value
        effort = None if (val == "inherit" or not isinstance(val, str)) else val
        self.dismiss((True, effort))

    @on(Button.Pressed, "#chat-reasoning-cancel")
    def action_cancel(self) -> None:
        self.dismiss((False, None))


class AIUsageScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape", "close", "Close")]
    DEFAULT_CSS = """
    AIUsageScreen { align: center middle; background: $background; }
    #ai-usage-card { width: 65; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #ai-usage-card Static { height: auto; margin-bottom: 1; }
    """

    def __init__(self, session, source_key: str) -> None:
        super().__init__()
        self.session, self.source_key = session, source_key

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="ai-usage-card"):
            yield Static("AI usage · current workspace", classes="pane-title")
            yield Static("", id="ai-usage-counts", markup=False)
            yield Button("Close", id="ai-usage-close")

    def on_mount(self) -> None:
        self._draw_usage()
        self.set_interval(0.5, self._draw_usage)

    def _draw_usage(self) -> None:
        from .settings import ai_usage_rows

        rows = ai_usage_rows(self.session.ai_usage(self.source_key))
        text = "\n\n".join(f"{row.label}\n{row.detail}" for row in rows)
        if self.session.workspace_error:
            text += "\n\nWorkspace save failed; recent counters may be session-only."
        self.query_one("#ai-usage-counts", Static).update(text)

    @on(Button.Pressed, "#ai-usage-close")
    def action_close(self) -> None:
        self.dismiss(None)


class ChatMore(ModalScreen[str | None]):
    """Secondary actions for one conversation, without covering its draft with controls."""

    BINDINGS = [
        Binding("escape", "close", "Back"),
        Binding("up", "previous", "Previous", priority=True),
        Binding("down", "next", "Next", priority=True),
    ]
    DEFAULT_CSS = """
    ChatMore { align: center middle; background: $background 70%; }
    #chat-more-menu { width: 48; max-width: 100%; height: auto; max-height: 100%;
                      padding: 0 1; border: round $accent; background: $panel; }
    #chat-more-menu Static { height: auto; color: $text-muted; }
    #chat-more-menu Button { width: 100%; min-width: 1; padding: 0 1; text-align: left; }
    """

    def __init__(self, chat: AIChat | None, target: AITarget, summary: str) -> None:
        super().__init__()
        self.chat, self.target, self.summary = chat, target, summary

    def compose(self) -> ComposeResult:
        chat = self.chat
        locked = chat is not None and (chat.worker is not None or not chat.matches_target(self.target))
        effort = "inherit" if chat is None or chat.effort is None else chat.effort or "provider default"
        with VerticalScroll(id="chat-more-menu", can_focus=False):
            yield Static(self.summary, markup=False)
            yield Button("Settings · AI provider", id="ai-settings", compact=True)
            yield Button(f"Effort · {effort}", id="ai-reasoning", compact=True, disabled=locked)
            yield Button("Usage", id="ai-usage", compact=True)
            yield Button("Logs", id="ai-logs", compact=True, disabled=chat is None)
            yield Button("History", id="ai-history", compact=True)
            if chat is not None:
                yield Button("Close chat · keep history", id="ai-close-tab", compact=True)
            if not locked and self.target.dbt_home and not self.target.unavailable and not (chat and chat.attachment):
                yield Button("Open dbt model as context…", id="ai-open-model", compact=True)
            yield Button("Back", id="ai-more-back", compact=True)

    def on_mount(self) -> None:
        self.query_one("#ai-settings").focus()

    def action_previous(self) -> None:
        self.focus_previous("Button")

    def action_next(self) -> None:
        self.focus_next("Button")

    def action_close(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed)
    def _choose(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(None if event.button.id == "ai-more-back" else event.button.id)


class AnswerButton(ReviewButton[RpcUIRequest]):
    """A deferred click or Enter may answer only the prompt and choice the user saw."""

    approval_choice: int | None = None

    class Requested(Message):
        def __init__(self, request: RpcUIRequest, choice: int | None) -> None:
            super().__init__()
            self.request = request
            self.choice = choice

    def press(self) -> Self:
        if self.patch is not None and not self.disabled and self.is_on_screen:
            self.post_message(self.Requested(self.patch, self.approval_choice))
        return self


class AIPanel(Vertical):
    """A view of one selectable chat. Hiding/unmounting never owns cancellation."""

    DEFAULT_CSS = """
    #ai-header { height: auto; layout: horizontal; }
    #ai-header.stacked { layout: vertical; }
    #ai-header #ai-target { width: 1fr; }
    #ai-more { max-width: 6; }
    #ai-model-pick { text-wrap: nowrap; text-overflow: ellipsis; }
    #ai-tier, #ai-review-heading { height: auto; text-style: bold; color: $text-accent; }
    #ai-tier.caution { height: auto; text-style: bold; color: $warning; }
    #ai-turn-actions { height: 1; margin-bottom: 1; }
    #ai-turn-actions Button { min-width: 0; width: auto; padding: 0 1; margin-right: 1; }
    """

    if TYPE_CHECKING:
        @property
        def app(self) -> DataPugApp: ...

    class VisibilityChanged(Message):
        """The shared workspace should refresh its splitters after layout settles."""

    BINDINGS = [
        Binding("tab", "next_control", "Next control", show=False, priority=True),
        Binding("shift+tab", "previous_control", "Previous control", show=False, priority=True),
        Binding("ctrl+enter", "send", "Send", show=False, priority=True, id="ai_send"),
        Binding("alt+i", "toggle_activity", "Toggle chat activity", show=False, priority=True),
        Binding("ctrl+n", "clear", "New chat", show=False, priority=True),
        Binding("escape", "close", "Back to query", show=False, priority=True, id="ai_close"),
    ]

    def __init__(
        self,
        session,
        snapshot: Callable[[], AITarget],
        return_focus: Callable[[], None],
        *,
        reveal: Callable[[], None] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.session = session
        self._editor_target = snapshot
        self.return_focus = return_focus
        self.reveal = reveal
        self._turn_files: tuple[str, ...] = ()
        self.chat_id: str | None = None
        self._target_key: str | None = None
        self._composer: ComposerArea | None = None
        self._save_timer: Timer | None = None
        self._stream_timer: Timer | None = None
        self._rendered_chars = 0
        self._rendered_stream_version = -1
        self._activity_painted = 0.0
        self._context_summary = ""
        self._model_summary = ""
        self._draft_target: AITarget | None = None
        self._draft_visible = False
        self._ready = False
        self.display = False

    @property
    def manager(self) -> AIChats:
        return chat_manager(self.app, self.session)

    @property
    def chat(self) -> AIChat | None:
        return self.manager.chats.get(self.chat_id) if self.chat_id else None

    def _target_for(self, chat: AIChat | None) -> AITarget:
        if chat is not None and chat.model_folder is not None:
            target = self.app.dbt_model_chat_target(chat.model_folder)
            if target.key == chat.target_key:
                return target
        return self._editor_target()

    def snapshot(self) -> AITarget:
        return self._target_for(self.chat)

    @property
    def busy(self) -> bool:
        return self.chat is not None and self.chat.worker is not None

    def compose(self) -> ComposeResult:
        from .settings import binding_tooltip

        with Vertical(id="ai-header"):
            yield Static("", id="ai-target", markup=False)
            with Horizontal(id="ai-pickers", classes="ai-buttons"):
                yield Button("Model", id="ai-model-pick", compact=True)
                yield Button("+", id="conversation-new", compact=True, tooltip="New chat for this target (Ctrl+N)")
                yield Button("More", id="ai-more", compact=True, tooltip="Chat settings, effort, usage, logs and history")
        yield Static("", id="ai-tier", markup=False)
        with VerticalScroll(id="ai-review"):
            with VerticalScroll(id="ai-conversation"):
                yield Static("", id="ai-transcript", markup=False)
            yield Static("", id="ai-status", markup=False)
            with Vertical(id="ai-question"):
                yield Static("Clarification", classes="pane-title", id="ai-question-heading", markup=False)
                yield Static("", id="ai-question-text", markup=False)
                yield OptionList(id="ai-question-options", compact=True)
                yield Input(placeholder="Type your own answer…", max_length=2000, id="ai-question-other")
                yield Static("↑/↓ choose · Enter submit", id="ai-question-hint", markup=False)
                yield AnswerButton("Answer", id="ai-question-submit", variant="primary", compact=True)
            yield Static("", id="ai-review-heading", markup=False)
            yield OptionList(id="ai-review-files", markup=False, compact=True)
            with Horizontal(id="ai-turn-actions"):
                yield Button("Keep all", id="ai-keep-turn", variant="success", compact=True,
                             tooltip="Keep all pending AI edits without staging")
                yield Button("Revert turn", id="ai-revert-turn", variant="error", compact=True,
                             tooltip="Restore all files touched in this turn to its pre-turn ShadowGit baseline")
        yield Static("", id="ai-activity", markup=False)
        stream_box = VerticalScroll(id="ai-stream-box")
        stream_box.can_focus = False
        with stream_box:
            yield Static("", id="ai-stream", markup=False)
        composer = ComposerArea(
            placeholder="Ask a question…",
            soft_wrap=True,
            highlight_cursor_line=False,
            id="ai-input",
        )
        composer.tooltip = "Enter sends · Shift+Enter inserts a newline · \\fn opens saved functions"
        yield composer
        with Horizontal(classes="ai-buttons"):
            yield Button("Attach", id="ai-evidence", compact=True, tooltip="Review a dbt object to attach as evidence")
            yield Button(
                "Send",
                id="ai-send",
                variant="primary",
                compact=True,
                tooltip=binding_tooltip([b for b in self.BINDINGS if isinstance(b, Binding)], "send", context="AI pane focused"),
            )
            yield Button("Cancel", id="ai-cancel", disabled=True, compact=True)
            yield ActivityToggle(
                "Hide activity", id="ai-activity-toggle", compact=True,
                tooltip="Hide or show live activity in this chat (Alt+I). Replies keep streaming.",
            )

    def on_mount(self) -> None:
        for btn in self.query(Button):
            btn.active_effect_duration = 0
        self._composer = self.query_one("#ai-input", ComposerArea)
        self._ready = True
        self.target_changed()

    def _capture_input(self) -> None:
        if self._composer is None:
            return
        if self.chat is not None:
            self.chat.input = self._composer.text
        elif self._draft_target is not None and self._composer.text.strip():
            chat = self.manager.create(self._draft_target, visible=self._draft_visible, draft=self._composer.text)
            self.chat_id = chat.id

    def _set_input(self, text: str) -> None:
        if self._composer is not None:
            with self.prevent(TextArea.Changed):
                self._composer.load_text(text)
        if self.chat is not None:
            self.chat.input = text

    def detach_chat(self) -> None:
        if self._save_timer is not None:
            self._save_timer.stop()
            self._save_timer = None
        self.chat_id = None
        self._set_input("")
        self._draw_chat()

    def _flush_chat(self) -> None:
        if self._save_timer is not None:
            self._save_timer.stop()
            self._save_timer = None
        self._capture_input()
        if self.chat is not None:
            self.manager.persist(self.chat)
            if self._ready and self.is_mounted:
                self._draw_chat()

    @on(TextArea.Changed, "#ai-input")
    def _composer_changed(self, event: TextArea.Changed) -> None:
        if self.chat is None:
            self._capture_input()
            self._draw_chat()
            return
        if self.chat.input == event.text_area.text:
            return
        self.chat.input = event.text_area.text
        if self._save_timer is not None:
            self._save_timer.stop()
        self._save_timer = self.set_timer(0.3, self._flush_chat)

    def _set_visible(self, visible: bool, *, persist: bool = False) -> bool:
        if persist and self.session.pane_visibility["ai"] != visible:
            try:
                self.session.update_settings(panes={"ai": visible})
            except ValueError as exc:
                self._status(str(exc))
                self.app.notify(str(exc), title="Settings could not be saved", severity="error")
                return False
        self._draft_visible = visible
        if self.display != visible:
            self.display = visible
            self.post_message(self.VisibilityChanged())
            self.manager.refresh_conversations()
        return True

    def target_changed(self) -> None:
        if not self._ready:
            return
        current = self.snapshot()
        if current.key == self._target_key and self._draft_target is not None and current != self._draft_target:
            context_changed = (
                (current.identity, current.dbt_file, current.dbt_home, current.page_title, current.unavailable)
                != (
                    self._draft_target.identity,
                    self._draft_target.dbt_file,
                    self._draft_target.dbt_home,
                    self._draft_target.page_title,
                    self._draft_target.unavailable,
                )
            )
            self._draft_target = current
            if context_changed:
                self._draw_chat()
            return
        if current.key != self._target_key:
            self._flush_chat()
            self._target_key = current.key
            chat = self.manager.for_target(current)
            self.chat_id = chat.id if chat is not None else None
            visible = chat.visible if chat is not None else self.display
            self._set_visible(visible and self.session.pane_visibility["ai"])
            self._set_input(chat.input if chat is not None else "")
            self.manager.refresh_conversations()
        self._draft_target = current
        self._draw_chat()

    def select_chat(self, chat_id: str, *, reveal: bool = True) -> None:
        chat = self.manager.chats.get(chat_id)
        if chat is None or chat.source_key != self.session.source_key():
            return
        if reveal and not self._set_visible(True, persist=True):
            return
        self._flush_chat()
        self._show_chat(chat, self._target_for(chat), reveal=reveal)

    def _show_chat(self, chat: AIChat, target: AITarget, *, reveal: bool = True) -> None:
        if self.chat_id != chat.id:
            self.chat_id = chat.id
            self._set_input(chat.input)
        self._draft_target = target
        self._target_key = target.key
        if reveal:
            chat.visible = True
            chat.unread = False
        self.manager.select(chat)
        self._draw_chat()
        if not reveal:
            return
        if self.reveal is not None:
            self.reveal()
        if self.query_one("#ai-question").display:
            other = self.query_one("#ai-question-other")
            (other if other.display else self.query_one("#ai-question-options")).focus()
        elif self.query_one("#ai-input").display:
            self.query_one("#ai-input").focus()
        else:
            self.query_one("#ai-cancel").focus()

    def open(self, *, editor: bool = False) -> None:
        if self.manager.closing:
            return
        self.target_changed()
        if not self._set_visible(True, persist=True):
            return
        self._flush_chat()
        target = self._editor_target() if editor else self.snapshot()
        chat = self.manager.for_target(target) or self.manager.create(target, visible=True, placeholder=True)
        self._show_chat(chat, target)

    def fix_problem(self, message: str, *, advice_only: bool) -> None:
        self.target_changed()
        if self.manager.closing or not self._set_visible(True, persist=True):
            return
        self._flush_chat()
        target = self._editor_target()
        if target.identity[0] != self.session.source_key():
            self.app.notify("The source changed. Recheck the problem before requesting a fix.")
            return
        if not advice_only and target.dbt_file and not target.unavailable:
            self.app._flush_workspace()
            target = self._editor_target()
        editor = self.app.active_sql_editor()
        assert isinstance(editor.document, Document)
        offset = editor.document.get_index_from_location(editor.cursor_location)
        provider = self.session.ai_provider_revision
        chat = self.manager.create(target, visible=True)
        self._show_chat(chat, target)
        prompt = json.dumps({"diagnostic": message[:4000]}, ensure_ascii=False)

        def launch(retries: int = 2) -> None:
            if (
                self.snapshot() != target
                or provider != self.session.ai_provider_revision
                or self.chat_id != chat.id
                or not self.display
                or self.screen is not self.app.screen
                or chat.source_key != self.session.source_key()
                or not all(getattr(ancestor, "display", True) for ancestor in self.ancestors)
            ):
                chat.status_text = "The target or provider changed. Choose FIX again on the current problem."
                self.manager.changed(chat)
                return
            if not self.is_on_screen:
                if retries > 0:
                    self.app.call_after_refresh(launch, retries - 1)
                    return
                chat.status_text = "The target or provider changed. Choose FIX again on the current problem."
                self.manager.changed(chat)
                return
            self.manager.start(chat, target, prompt, problem="advice" if advice_only else "repair", problem_offset=offset)

        self.app.call_after_refresh(launch)

    def fix_dbt_run(self, request: RunFixRequest) -> None:
        self.target_changed()
        if self.manager.closing or not self._set_visible(True, persist=True):
            return
        self._flush_chat()
        target = self._editor_target()
        if target.identity[0] != self.session.source_key() or target.dbt_home != request.project:
            self.app.notify("The workspace or dbt project changed. Choose FIX again on the current run.")
            return
        if not target.unavailable:
            self.app._flush_workspace()
            target = self._editor_target()
        provider = self.session.ai_provider_revision
        dbt_ext = get_dbt_extension()
        if dbt_ext is None:
            self.app.notify("dbt run fixes require the datapug-dbt extension.")
            return
        run_status = dbt_ext.run_status_module()
        chat = self.manager.create(target, visible=True)
        chat.title = run_status.run_fix_title(request)
        self._show_chat(chat, target)
        prompt = run_status.run_fix_prompt(request)

        def launch(retries: int = 2) -> None:
            if (
                self.snapshot() != target
                or provider != self.session.ai_provider_revision
                or self.chat_id != chat.id
                or not self.display
                or self.screen is not self.app.screen
                or chat.source_key != self.session.source_key()
                or not all(getattr(ancestor, "display", True) for ancestor in self.ancestors)
            ):
                chat.status_text = "The target or provider changed. Choose FIX again on the current run."
                self.manager.changed(chat)
                return
            if not self.is_on_screen:
                if retries > 0:
                    self.app.call_after_refresh(launch, retries - 1)
                    return
                chat.status_text = "The target or provider changed. Choose FIX again on the current run."
                self.manager.changed(chat)
                return
            self.manager.start(chat, target, prompt, run_fix=request)

        self.app.call_after_refresh(launch)

    def attach_evidence(self, attachment: Attachment) -> None:
        self.open()
        chat = self.chat
        if chat is None or chat.worker is not None or not chat.matches_target(self.snapshot()):
            raise DbtError("Open an idle chat for this target before attaching evidence.")
        chat.attachment = attachment
        chat.status_text = ""
        self._draw_chat()

    def action_evidence(self) -> None:
        if self.chat and self.chat.attachment and not self.busy:
            self.chat.attachment = None
            self._status("Evidence detached. Normal agent chat context will be used.")
        elif not self.busy and self.snapshot().dbt_home and not self.snapshot().unavailable:
            dbt_ext = get_dbt_extension()
            if dbt_ext is not None:
                _, tui_evidence = dbt_ext.evidence_module()
                self.app.push_screen(tui_evidence.ResourcePicker(self))

    def _status(self, text: str) -> None:
        if self.chat is not None:
            self.chat.status_text = text
            self._draw_chat()
        elif self._ready:
            self._draw_status(text)

    def _draw_status(self, text: str) -> None:
        status = self.query_one("#ai-status", Static)
        status.display = bool(text)
        if status.content != text:
            status.update(text)

    def _draw_turn_changes(self, chat: AIChat | None) -> None:
        heading = self.query_one("#ai-review-heading", Static)
        listing = self.query_one("#ai-review-files", OptionList)
        actions = self.query_one("#ai-turn-actions", Horizontal)
        keep_btn = self.query_one("#ai-keep-turn", Button)
        revert_btn = self.query_one("#ai-revert-turn", Button)

        show = bool(
            chat is not None
            and not chat.worker
            and chat.last_turn_id
            and chat.last_turn_paths
            and chat.last_turn_home == self.app._dbt_home
        )
        if not show or chat is None:
            heading.display = listing.display = actions.display = False
            if self._turn_files:
                self._turn_files = ()
                listing.clear_options()
            return

        # Sync status from live ShadowGit history in case the user kept/reverted via AI Edits or diff bar.
        status = chat.last_turn_status or "applied"
        mgr = self.app.diff_controller.cached_manager(chat.last_turn_home)
        if mgr is not None:
            live_turn = mgr.shadow.get_turn(chat.last_turn_id)
            if live_turn is not None:
                status = live_turn.status
                chat.last_turn_status = status

        count = len(chat.last_turn_paths)
        noun = "file" if count == 1 else "files"
        label_map = {
            "pending": f"Last turn · {count} {noun} · Pending review",
            "applied": f"Last turn · {count} {noun} · Applied",
            "reverted": f"Last turn · {count} {noun} · Reverted",
        }
        heading.update(label_map.get(status, f"Last turn · {count} {noun}"))
        heading.display = True

        if chat.last_turn_paths != self._turn_files:
            self._turn_files = chat.last_turn_paths
            listing.clear_options().add_options(Option(Text(p), id=p) for p in chat.last_turn_paths)
            listing.styles.height = "auto"
        listing.display = True

        has_pending_review = bool(mgr is not None and mgr.mode == DiffMode.AI_REVIEW and mgr.locked_ai_paths())
        keep_btn.display = status == "pending" and has_pending_review
        keep_btn.disabled = not keep_btn.display
        revert_btn.display = status != "reverted"
        revert_btn.disabled = status == "reverted"
        actions.display = keep_btn.display or revert_btn.display

    @on(OptionList.OptionSelected, "#ai-review-files")
    def _open_turn_file(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        chat = self.chat
        if (
            chat is None
            or not chat.last_turn_home
            or not event.option.id
            or not any(option is event.option for option in event.option_list.options)
        ):
            return
        self.app.open_dbt_file(chat.last_turn_home, event.option.id)

    @on(Button.Pressed, "#ai-keep-turn")
    def _keep_turn_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.app.diff_controller.handle_bar_action("accept-all")
        self._draw_chat()

    @on(Button.Pressed, "#ai-revert-turn")
    def _revert_turn_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        chat = self.chat
        if chat is None or not chat.last_turn_id or not chat.last_turn_home:
            return
        if self.app.diff_controller.revert_omp_turn(chat.last_turn_home, chat.last_turn_id):
            chat.last_turn_status = "reverted"
            chat.status_text = "Reverted last AI turn to its pre-turn ShadowGit baseline."
            self.manager.persist(chat)
            self._draw_chat()

    def _draw_controls(self, chat: AIChat | None, current: AITarget, *, matching: bool) -> None:
        busy = self.busy
        attached = chat.attachment if chat else None
        waiting = bool(chat and chat.ui_request)
        composer = self.query_one("#ai-input", TextArea)
        send = self.query_one("#ai-send", Button)
        cancel = self.query_one("#ai-cancel", Button)
        attach = self.query_one("#ai-evidence", Button)
        restore_focus = cancel.has_focus or self.query_one(ActivityToggle).has_focus or (
            not composer.display and self.has_focus_within
        )
        composer.display = send.display = not waiting
        send.disabled = waiting or not matching or bool(current.unavailable) or self.manager.closing
        send.label = "Send" if not busy else "Replace" if attached else "Steer"
        composer.border_title = "" if not busy else "Replace question" if attached else "Steer active turn"
        self._composer_hint()
        self.query_one("#conversation-new").disabled = waiting or self.manager.closing
        cancel.display = busy
        cancel.disabled = not busy
        attach.display = not busy and bool(attached or current.dbt_home and not current.unavailable and matching)
        attach.disabled = busy or not matching
        attach.label = "Detach" if attached else "Attach"
        attach.tooltip = "Remove evidence from this chat" if attached else "Review a dbt object to attach as evidence"
        self.query_one("#ai-model-pick", Button).disabled = busy or not matching
        if restore_focus and not waiting and not busy and self.screen is self.app.screen:
            composer.focus()

    @on(events.DescendantFocus, "#ai-input")
    @on(events.DescendantBlur, "#ai-input")
    def _composer_hint(self) -> None:
        composer = self._composer
        if composer is None:
            return
        if not composer.has_focus:
            composer.border_subtitle = ""
        elif self.busy and self.chat and not self.chat.attachment:
            composer.border_subtitle = "Enter: steer"
        else:
            composer.border_subtitle = "Shift+Enter: newline" if self.size.width < 39 else "Enter: send · Shift+Enter: newline"

    def _draw_transcript(self, chat: AIChat, *, streaming: bool = False) -> None:
        text = chat.transcript
        activity = chat.activity
        self._rendered_chars = activity.reply.tell() if activity else 0
        if activity and self._rendered_chars:
            text += f"Assistant: {activity.reply.getvalue()}"
        transcript = self.query_one("#ai-transcript", Static)
        if transcript.content != text:
            conversation = self.query_one("#ai-conversation", VerticalScroll)
            follow = not streaming or conversation.is_vertical_scroll_end
            transcript.update(text)
            if follow:
                conversation.scroll_end(animate=False)

    def action_toggle_activity(self) -> None:
        chat = self.chat
        if chat and chat.activity and not chat.ui_request:
            chat.activity_hidden = not chat.activity_hidden
            self._sync_activity(chat)

    def _sync_activity(self, chat: AIChat | None) -> None:
        activity = chat.activity if chat and not chat.ui_request else None
        toggle = self.query_one(ActivityToggle)
        toggle.display = activity is not None
        line = self.query_one("#ai-activity", Static)
        stream_box = self.query_one("#ai-stream-box", VerticalScroll)
        stream = self.query_one("#ai-stream", Static)
        show_live = bool(activity and chat and not chat.activity_hidden)
        line.display = show_live
        if activity and chat:
            action = "Show" if chat.activity_hidden else "Hide"
            toggle.label = action + (" activity" if self.size.width >= 25 else "")
        if not line.display and line.content:
            line.update("")
        if show_live and activity is not None:
            self._draw_stream_box(activity)
        else:
            stream_box.display = False
            self._rendered_stream_version = -1
            if stream.content:
                stream.update("")
        if activity and self.display:
            if self._stream_timer is None:
                self._stream_timer = self.set_interval(0.1, self._refresh_stream)
            if line.display:
                self._draw_activity_line(activity)
        else:
            self._stop_stream_timer()

    def _draw_stream_box(self, activity: _TurnActivity) -> None:
        stream_box = self.query_one("#ai-stream-box", VerticalScroll)
        stream = self.query_one("#ai-stream", Static)
        text = activity.stream_text()
        self._rendered_stream_version = activity.stream_version
        if not text:
            stream_box.display = False
            if stream.content:
                stream.update("")
            return
        was_hidden = not stream_box.display
        follow = was_hidden or stream_box.is_vertical_scroll_end
        stream_box.display = True
        if stream.content != text:
            stream.update(text)
            if follow:
                stream_box.scroll_end(animate=False)

    def _stop_stream_timer(self) -> None:
        if self._stream_timer is not None:
            self._stream_timer.stop()
            self._stream_timer = None

    def on_hide(self) -> None:
        self._stop_stream_timer()

    def on_show(self) -> None:
        if self._ready:
            self._sync_activity(self.chat)

    def _draw_activity_line(self, activity: _TurnActivity) -> None:
        self._activity_painted = monotonic()
        line = self.query_one("#ai-activity", Static)
        text = activity.summary()
        if line.content != text:
            line.update(text)

    def _refresh_stream(self) -> None:
        chat = self.chat
        if not chat or not chat.activity or chat.ui_request:
            return
        activity = chat.activity
        reply_changed = activity.reply.tell() != self._rendered_chars
        stream_changed = not chat.activity_hidden and activity.stream_version != self._rendered_stream_version
        painted = self._activity_painted
        update_line = not chat.activity_hidden and (
            (activity.last_event or activity.started) > painted
            or int(monotonic() - activity.started) != int(painted - activity.started)
        )
        if not (reply_changed or stream_changed or update_line) or not self.manager._foreground(chat, self):
            return
        if reply_changed:
            self._draw_transcript(chat, streaming=True)
        if stream_changed:
            self._draw_stream_box(activity)
        if update_line:
            self._draw_activity_line(activity)

    def _draw_chat(self) -> None:
        if not self._ready:
            return
        chat = self.chat
        current = self.snapshot()
        self._draw_target(chat, current)
        self._draw_turn_changes(chat)
        matching = chat is None or chat.matches_target(current)
        self._draw_controls(chat, current, matching=matching)
        self._sync_activity(chat)
        if chat is None:
            self.query_one("#ai-transcript", Static).update("")
            self._draw_status(current.unavailable)
            self.query_one("#ai-question").display = False
            self.query_one("#ai-question-other", Input).value = ""
            self.query_one("#ai-question-options", OptionList).clear_options()
            self.query_one(AnswerButton).patch = None
            return

        stale = chat.target is not None and not self.manager._provider_current(chat)
        self._draw_transcript(chat)
        status = chat.status_text
        if chat.ui_request and status in (_WAITING_FOR_APPROVAL, _WAITING_FOR_ANSWER):
            status = ""
        if status == _REPLY_COMPLETE or (status and chat.transcript.endswith(f"DataPug: {status}\n\n")):
            status = ""
        if not matching:
            status += "\nSaved chat for another target · history only. New chat uses the current editor."
        elif chat.ui_request is not None and stale:
            status += "\nAI settings changed. Cancel this turn and send again."
        if current.unavailable and current.unavailable != status:
            status += "\n" + current.unavailable
        if chat.save_error:
            status += "\n" + chat.save_error
        self._draw_status(status.strip())
        self._draw_ui_prompt(chat, matching=matching, stale=stale)

    def on_resize(self) -> None:
        if self._ready:
            self._fit_header()
            self._composer_hint()
            self._sync_activity(self.chat)

    def _fit_header(self) -> None:
        picker = self.query_one("#ai-model-pick", Button)
        controls = max(6, Content.from_text(picker.label).cell_length) + 3 + 6
        context = self.query_one("#ai-target", Static)
        stacked = Content(str(context.content)).cell_length + 1 + controls > self.size.width
        self.query_one("#ai-header").set_class(stacked, "stacked")
        self.query_one("#ai-pickers").styles.width = "100%" if stacked else controls

    def _draw_target(self, chat: AIChat | None, current: AITarget) -> None:
        matching = chat is None or chat.matches_target(current)
        running = chat is not None and chat.worker is not None
        target = chat.target if chat and (running or not matching) else current
        config = (
            chat.provider_snapshot[2] if chat and running and chat.provider_snapshot
            else self.manager.effective_config(chat)
        )
        provider_id = (chat.provider_override if chat else "") or self.session.active_ai_provider
        providers = self.session.ai_providers
        provider = next((p["name"] for p in providers if p["id"] == provider_id), "")
        if not provider and chat and chat.provider_override:
            provider_id = self.session.active_ai_provider
            provider = next((p["name"] for p in providers if p["id"] == provider_id), "")
        configured = bool(config.model and config.base_url)
        model = " · ".join(filter(None, (config.model, provider))) if configured else "No provider configured"
        if provider and self.session.ai_provider_missing_secrets(provider_id):
            model = "Locked · " + model
        if configured and chat and chat.status_text == _SETUP_REQUIRED:
            chat.status_text = ""
        model_changed = self._model_summary != model
        if model_changed:
            self._model_summary = model
            picker = self.query_one("#ai-model-pick", Button)
            picker.label = Content(model + " ▾" if configured else "Set up AI…")
            picker.tooltip = Content(
                f"{model}\nChoose the provider and model for this chat" if configured
                else "Choose a provider URL and model. Setup does not send your draft."
            )

        if chat and chat.attachment:
            summary = f"Attached: {chat.attachment.label}"
        elif target is None:
            assert chat is not None
            summary = f"Saved: {chat.target_label}"
        elif target.model_folder is not None:
            summary = f"{target.page_label} · No page attached"
        elif target.parameters is not None:
            summary = f"Function: {target.page_label}"
        elif target.identity[-1]:
            summary = f"Chat · {target.page_label}"
        else:
            summary = "Workspace · No page attached"
        header = self.query_one("#ai-target", Static)
        if model_changed or self._context_summary != summary:
            self._context_summary = summary
            label = summary
            if target and target.dbt_file and not (chat and chat.attachment):
                label = f"Chat · {Path(target.dbt_file[1]).name}"
            header.update(label)
            header.tooltip = Content(summary)
            self._fit_header()

        tier = self.query_one("#ai-tier", Static)
        auto_approve = self.session.ai_auto_approve_tools
        auto_apply = self.session.ai_auto_accept
        restricted = bool(chat and (chat.attachment or (running and chat.advice_only)))
        if restricted:
            badge = "Evidence only · No page, history or tools" if chat and chat.attachment else "Advice only · No tools"
        elif target and target.dbt_home:
            parts = [
                "OMP native",
                "Auto-approve" if auto_approve else "Ask before writes",
                "Auto-apply" if auto_apply else "Review diffs",
            ]
            badge = " · ".join(parts)
        else:
            badge = "SQL / DB tools only · No host shell"
        tier.set_class(not auto_approve and not restricted and bool(target and target.dbt_home), "caution")
        if tier.content != badge:
            tier.update(badge)

        self.query_one("#ai-input", TextArea).placeholder = (
            "Draft here · Set up AI above to send" if not configured else
            "Ask about this evidence…" if chat and chat.attachment else
            "Describe the model or paste SQL…" if current.model_folder is not None else
            "Ask about this function…" if current.parameters is not None else
            "Ask about this file…" if current.dbt_file else
            "Ask about this query… · \\fn functions" if current.identity[-1] else
            "Ask about this workspace…"
        )

    def _draw_ui_prompt(self, chat: AIChat, *, matching: bool, stale: bool) -> None:
        card = self.query_one("#ai-question", Vertical)
        submit = self.query_one(AnswerButton)
        req = chat.ui_request
        inline = req is not None and req.method in {"select", "input"}
        return_to_input = card.has_focus_within and not inline and self.screen is self.app.screen
        card.display = inline
        if not inline or req is None:
            if submit.patch is not None:
                submit.patch = None
                with self.prevent(Input.Changed):
                    self.query_one("#ai-question-other", Input).value = ""
            if return_to_input:
                self.query_one("#ai-input").focus()
            return
        options = self.query_one("#ai-question-options", OptionList)
        other = self.query_one("#ai-question-other", Input)
        heading = self.query_one("#ai-question-heading", Static)
        hint = self.query_one("#ai-question-hint", Static)
        fresh = submit.patch is not req
        if fresh:
            submit.patch = req
            submit.approval_choice = None
            heading.update("Approval required" if req.approval else (req.title or "Clarification"))
            message = req.message if not req.raw.get("prefill") else ""
            self.query_one("#ai-question-text", Static).update(message or (req.title if req.approval else ""))
            other.password = req.secret
            other.placeholder = req.placeholder or ("Enter secret value…" if req.secret else "Type your own answer…")
            if req.method == "select":
                prompts = []
                for choice in req.options:
                    prompt = Text(choice.label, style="bold")
                    if choice.description:
                        prompt.append("\n" + choice.description, style="dim")
                    prompts.append(Option(prompt))
                if not req.approval:
                    prompts.append(Option(Text.assemble(("Other", "bold"), ("\nType your own answer", "dim"))))
                with self.prevent(OptionList.OptionHighlighted, Input.Changed):
                    options.clear_options()
                    options.add_options(prompts)
                    options.highlighted = min(max(chat.ui_choice, 0), max(0, len(prompts) - 1))
                    other.value = chat.ui_other
                hint.update("↑/↓ · Enter to select, then confirm" if req.approval else "↑/↓ choose · Enter answer")
            else:
                with self.prevent(Input.Changed):
                    options.clear_options()
                    other.value = chat.ui_other
                hint.update("Enter to submit" + (" (masked)" if req.secret else ""))
        can_answer = (
            matching
            and not stale
            and not self.manager.closing
            and chat.ui_answer is not None
            and not chat.ui_answer.done()
        )
        submit.label = "Confirm choice" if req.approval else "Answer"
        if req.method == "select":
            options.display = True
            custom = (not req.approval) and (chat.ui_choice == len(req.options))
            options.disabled = not can_answer
            other.display = custom
            other.disabled = not can_answer
            submit.display = req.approval or custom
            if submit.approval_choice != options.highlighted or not can_answer:
                submit.approval_choice = None
            submit.disabled = (
                not can_answer
                or (custom and not chat.ui_other.strip())
                or (req.approval and submit.approval_choice is None)
            )
            if fresh and can_answer and self.display and self.screen is self.app.screen:
                (other if custom else options).focus()
        else:
            options.display = False
            other.display = True
            other.disabled = not can_answer
            submit.display = True
            submit.disabled = not can_answer or not chat.ui_other.strip()
            if fresh and can_answer and self.display and self.screen is self.app.screen:
                other.focus()

    @on(OptionList.OptionHighlighted, "#ai-question-options")
    def _question_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if (
            self.chat is not None
            and self.chat.ui_request is not None
            and event.option_list.highlighted_option is event.option
        ):
            self.chat.ui_choice = event.option_index
            self._draw_chat()

    @on(OptionList.OptionSelected, "#ai-question-options")
    def _question_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if (
            self.chat is None
            or self.chat.ui_request is None
            or event.option_list.disabled
            or event.option_list.highlighted_option is not event.option
        ):
            return
        req = self.chat.ui_request
        self.chat.ui_choice = event.option_index
        if req.approval:
            self.query_one(AnswerButton).approval_choice = event.option_index
        self._draw_chat()
        if req.approval:
            self.query_one(AnswerButton).focus()
        elif event.option_index == len(req.options):
            self.query_one("#ai-question-other", Input).focus()
        else:
            self.action_answer_question()

    @on(Input.Changed, "#ai-question-other")
    def _question_other_changed(self, event: Input.Changed) -> None:
        event.stop()
        if self.chat is not None and self.chat.ui_request is not None and event.value == event.input.value:
            self.chat.ui_other = event.value
            self._draw_chat()

    @on(Input.Submitted, "#ai-question-other")
    def _question_other_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.display and not event.input.disabled and event.input.value == event.value:
            self.action_answer_question()

    @on(AnswerButton.Requested)
    def _answer_requested(self, event: AnswerButton.Requested) -> None:
        event.stop()
        button = self.query_one(AnswerButton)
        if button.disabled or button.patch is not event.request:
            return
        if event.request.approval and event.choice != self.query_one("#ai-question-options", OptionList).highlighted:
            return
        self.action_answer_question()

    def action_answer_question(self) -> None:
        chat = self.chat
        if chat is None or chat.ui_request is None:
            return
        req = chat.ui_request
        if (
            self.query_one(AnswerButton).patch is not req
            or not self.manager._foreground(chat, self)
            or not self.manager._provider_current(chat)
        ):
            self._draw_chat()
            return
        other = self.query_one("#ai-question-other", Input)
        if req.method == "input":
            chat.ui_other = other.value
            self.manager.answer_ui_request(chat, other.value)
            return
        options = self.query_one("#ai-question-options", OptionList)
        choice = options.highlighted
        if choice is None:
            return
        chat.ui_choice = choice
        if not req.approval and choice == len(req.options):
            chat.ui_other = other.value
            self.manager.answer_ui_request(chat, other.value, is_other=True)
        elif 0 <= choice < len(req.options):
            self.manager.answer_ui_request(chat, req.options[choice].value)

    def action_next_control(self) -> None:
        self._focus_control(1)

    def action_previous_control(self) -> None:
        self._focus_control(-1)

    def _focus_control(self, direction: int) -> None:
        names = ("question-options", "question-other", "question-submit") if self.query_one("#ai-question").display else ()
        names += (
            "review-files", "keep-turn", "revert-turn",
            "input", "send", "cancel", "activity-toggle", "evidence",
            "more", "model-pick", "conversation",
        )
        controls = [self.query_one(f"#ai-{name}") for name in names]
        controls.append(self.query_one("#conversation-new"))
        controls = [widget for widget in controls if widget.display and not widget.disabled]
        if not controls:
            return
        focused = self.screen.focused
        index = controls.index(focused) if focused in controls else -1
        controls[(index + direction) % len(controls)].focus()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        actions = {
            "ai-send": self.action_send,
            "conversation-new": self.action_clear,
            "ai-cancel": self.action_cancel,
            "ai-activity-toggle": self.action_toggle_activity,
            "ai-more": self.action_more,
            "ai-evidence": self.action_evidence,
            "ai-model-pick": self.action_model_pick,
        }
        action = actions.get(event.button.id) if event.button.id is not None else None
        if action is not None:
            event.stop()
            action()

    @on(ComposerArea.Submitted)
    def _submitted(self, event: ComposerArea.Submitted) -> None:
        event.stop()
        self.action_send()

    @on(ComposerArea.FunctionsRequested)
    def _functions_requested(self, event: ComposerArea.FunctionsRequested) -> None:
        event.stop()
        self.target_changed()
        self._request_functions()

    def _function_pick_snapshot(self) -> tuple | None:
        composer, chat = self._composer, self.chat
        if (
            not self._ready
            or not self.is_mounted
            or not self.display
            or self.manager.closing
            or composer is None
            or composer.read_only
            or chat is None
            or chat.closed
        ):
            return None
        target = self.snapshot()
        source = self.session.sources.get(target.source_id)
        if source is None or not chat.matches_target(target):
            return None
        return (
            composer,
            composer.document,
            id(composer.document),
            composer.text,
            composer.selection,
            chat.id,
            id(chat),
            chat.generation,
            target.key,
            source,
            id(source),
            tuple(self.session.functions_for(target.source_id).values()),
        )

    def _request_functions(self) -> bool:
        if self._composer is None or (span := self._composer.function_command_span()) is None:
            return False
        self._capture_input()
        snapshot = self._function_pick_snapshot()
        if snapshot is None:
            self._status("Open a chat for the current target before choosing a function.")
            return True
        from .fn import FunctionPicker

        functions = tuple(self.session.functions_for(self.snapshot().source_id).values())
        self.app.push_screen(FunctionPicker(functions), partial(self._function_picked, snapshot, span))
        return True

    def _function_picked(self, snapshot: tuple, span: tuple[int, int], fn: FnDef | None) -> None:
        if fn is None:
            if self._ready and self.is_mounted and not self.manager.closing:
                self.return_focus()
            return
        if snapshot != self._function_pick_snapshot():
            if self._ready and self.is_mounted:
                self._status("Chat, draft or source changed; reopen the function picker.")
            return
        composer = self._composer
        assert composer is not None and isinstance(composer.document, Document)
        start, end = span
        composer.history.checkpoint()
        composer.replace(
            fn.name + "()",
            composer.document.get_location_from_index(start),
            composer.document.get_location_from_index(end),
            maintain_selection_offset=False,
        )
        composer.move_cursor(composer.document.get_location_from_index(start + len(fn.name) + (1 if fn.params else 2)))
        composer.history.checkpoint()
        composer.focus()
        self._flush_chat()
        self._status(f"Inserted {fn.name} · chat draft only, not sent")

    def action_more(self) -> None:
        chat, target = self.chat, self.snapshot()
        summary = f"{self._model_summary}\n{self._context_summary}"
        if chat and chat.attachment:
            summary += "\nOnly the reviewed evidence and question."
        elif not (chat and chat.worker and chat.advice_only):
            grants = [name for name, enabled in (
                ("schema", self.session.ai_allow_schema_refreshes),
                ("sample rows", self.session.ai_allow_sample_data),
                ("query history", self.session.chat_history_grant() is not None),
            ) if enabled]
            summary += "\nOptional sharing: " + (", ".join(grants) or "off")

        def selected(choice: str | None) -> None:
            if (
                not choice
                or not self.is_mounted
                or self.manager.closing
                or self.chat is not chat
                or self.snapshot() != target
            ):
                return
            if choice == "ai-close-tab" and chat is not None:
                self.manager.close_tab(chat.id)
                return
            if choice == "ai-open-model":
                self.app.action_open_chat_model()
                return
            actions = {
                "ai-settings": self.action_settings,
                "ai-reasoning": self.action_reasoning,
                "ai-usage": self.action_usage,
                "ai-logs": self.action_logs,
                "ai-history": self.action_history,
            }
            actions[choice]()

        self.app.push_screen(ChatMore(chat, target, summary), selected)

    def action_history(self) -> None:
        self._flush_chat()
        self.app.push_screen(ConversationHistory(self.manager), self._history_selected)

    def _history_selected(self, chat_id: str | None) -> None:
        if chat_id is not None:
            self.app.open_ai_chat(chat_id)

    def action_logs(self) -> None:
        if self.chat is not None:
            self.app.push_screen(AIDiagnosticsScreen(self.chat.diagnostics))

    def action_settings(self) -> None:
        from .settings import AIProviderScreen

        self._flush_chat()
        self.app.push_screen(AIProviderScreen(self.app), lambda _: self.target_changed())

    def action_model_pick(self) -> None:
        self.target_changed()
        if not self.session.ai_providers:
            self.action_settings()
            return
        self._capture_input()
        if self.chat is None:
            chat = self.manager.create(self.snapshot(), visible=self.display, placeholder=True)
            self.chat_id = chat.id
        else:
            chat = self.chat
        if chat.worker is not None or not chat.matches_target(self.snapshot()):
            return

        def saved(choice: tuple[str, str] | None) -> None:
            if (
                choice is not None
                and self.chat is chat
                and chat.worker is None
                and chat.matches_target(self.snapshot())
            ):
                chat.provider_override, chat.model_override = choice
                self.manager.persist(chat)
                self.manager.changed(chat)

        self.app.push_screen(ChatModelScreen(chat, self.session), saved)

    def action_reasoning(self) -> None:
        self.target_changed()
        self._capture_input()
        if self.chat is None:
            chat = self.manager.create(self.snapshot(), visible=self.display, placeholder=True)
            self.chat_id = chat.id
        else:
            chat = self.chat
        if chat.worker is not None or not chat.matches_target(self.snapshot()):
            return

        def saved(result: tuple[bool, str | None] | None) -> None:
            if (
                result is not None
                and result[0]
                and self.chat is chat
                and chat.worker is None
                and chat.matches_target(self.snapshot())
            ):
                chat.effort = result[1]
                self.manager.persist(chat)
                self.manager.changed(chat)

        self.app.push_screen(ChatReasoningScreen(chat, self.manager.effective_config(chat)), saved)

    def action_usage(self) -> None:
        self.app.push_screen(AIUsageScreen(self.session, self.session.source_key()))

    def action_send(self) -> None:
        self.target_changed()
        if self.query_one("#ai-send").disabled:
            return
        self._capture_input()
        if self._request_functions():
            return
        prompt = self._composer.text.strip() if self._composer is not None else ""
        if not prompt:
            self._status("Enter a question or describe the change you want.")
            return
        if self.chat is None:
            return
        target = self.snapshot()
        if not self.chat.attachment and target.dbt_file and target.dbt_home:
            self.app._flush_workspace()
            target = self.snapshot()
        if self.manager.start(self.chat, target, prompt):
            self._set_input("")

    def action_cancel(self) -> None:
        if self.chat is not None:
            self.manager.cancel(self.chat)

    def action_clear(self) -> None:
        if not self.query_one("#conversation-new").disabled:
            self.new_chat(self._editor_target())

    def new_chat(self, target: AITarget, *, draft: str = "") -> None:
        if self.manager.closing or not self._set_visible(True, persist=True):
            return
        self._flush_chat()
        self._show_chat(self.manager.create(target, visible=True, draft=draft, placeholder=not draft), target)

    def start_new_prompt(self, prompt: str) -> None:
        """Open a fresh AI chat for the current target and submit the user's prompt."""
        text = prompt.strip()
        if not text or self.manager.closing:
            return
        self.target_changed()
        if not self._set_visible(True, persist=True):
            return
        self._flush_chat()
        target = self._editor_target()
        chat = self.manager.create(target, visible=True, draft=text)
        self._show_chat(chat, target)
        if target.dbt_file and target.dbt_home:
            self.app._flush_workspace()
            target = self._editor_target()
        if self.manager.start(chat, target, text):
            self._set_input("")

    def start_follow_up(self, prompt: str) -> None:
        """Open the AI sidebar pre-filled with a hunk Follow Up draft."""
        text = prompt.strip()
        if not text or self.manager.closing:
            return
        self.target_changed()
        if not self._set_visible(True, persist=True):
            return
        self._flush_chat()
        target = self._editor_target()
        chat = self.chat if (self.chat is not None and self.chat.matches_target(target)) else None
        if chat is None:
            chat = self.manager.for_target(target) or self.manager.create(target, visible=True, placeholder=True)
        self._show_chat(chat, target)
        self._set_input(text)
        if self._composer is not None:
            self._composer.move_cursor(self._composer.document.end)
            self._composer.focus()

    def action_close(self) -> None:
        if self._set_visible(False, persist=True) and self.chat is not None:
            self.chat.visible = False
        self._flush_chat()
        self.return_focus()

    def on_unmount(self) -> None:
        self._ready = False
        self._stop_stream_timer()
        self._flush_chat()
        self._composer = None
