"""OMP-native session lifecycle manager, shared agent_dir, settled-worker pool, and budgeter.

Runs OMP natively in project_root (for enabled dbt workspaces) or a scratch dir (for
non-dbt SQL workspaces) using one shared isolated agent_dir (no per-chat models.db
rebuilds, no 6-14 live thinking_capability probe storms), persistent resumable OMP
sessions per chat, and a pooled settled-worker cache reused via open_session.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re
from time import monotonic
from typing import Any

from datapug.omp_bundle import OMP_VERSION, OMP_VERSION_TUPLE

from .client import AIConfig, AIError, AIUsage, UsageCallback
from .host_tools import HostToolBroker
from .omp_rpc import (
    HostToolResult,
    NATIVE_OMP_TOOLS,
    OmpRpcClient,
    OmpRpcError,
    OmpRuntimeInfo,
    OmpTransport,
    PromptOutcome,
    SubprocessOmpTransport,
    build_omp_command,
    build_omp_env,
    check_omp_runtime,
    write_isolated_agent_config,
)
from .proxy import LoopbackProviderProxy, ProxyGrant
from .tasks import DEFAULT_TASK_ELAPSED_SECONDS, TaskEnvelope, build_append_system_prompt

RuntimeEventCallback = Callable[["RuntimeEvent"], None]
UIRequestCallback = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]
DiagnosticCallback = Callable[[str, str], None]
TransportFactory = Callable[[list[str], dict[str, str], Path], OmpTransport]

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_MAX_IDLE_POOL = 2


@dataclass(frozen=True)
class RuntimeEvent:
    kind: str  # "text_delta"|"thinking_delta"|"tool_start"|"tool_end"|"status"|"retry"|"compaction"|"queue_update"|"yielded"|"settled"|"error"|"diagnostic"
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class _ChatWorker:
    chat_id: str
    source_key: str
    client: OmpRpcClient
    grant: ProxyGrant
    agent_dir: Path
    cwd: Path
    session_dir: Path
    signature: tuple[Any, ...]
    effort: str = ""
    busy: bool = False
    settled: bool = True
    provider_revision: int = 0
    seen_message_usage_ids: set[str] = field(default_factory=set)
    last_tool_wire: list[dict[str, Any]] | None = None
    ui_wait_started: float | None = None
    ui_wait_accumulated: float = 0.0
    turn_started: float = 0.0


def _source_slug(source_key: str) -> str:
    return hashlib.sha256((source_key or "default").encode("utf-8")).hexdigest()[:24]


def _effort_to_omp_thinking(effort: str) -> str:
    val = (effort or "").strip().lower()
    if val in {"off", "minimal", "low", "medium", "high", "xhigh", "max", "auto"}:
        return val
    if val == "none":
        return "off"
    return ""


def _valid_session_id(chat_id: str) -> str:
    low = (chat_id or "").strip().lower()
    return low if _UUID_RE.fullmatch(low) else ""


def _has_session_file(session_dir: Path, session_id: str) -> bool:
    if not session_id or not session_dir.is_dir():
        return False
    try:
        return any(session_dir.glob(f"*{session_id}*"))
    except OSError:
        return False


class OmpSessionRuntime:
    """App-owned OMP runtime manager shared across all source-scoped chats."""

    def __init__(
        self,
        data_dir: Path,
        *,
        configured_omp_bin: str = "",
        transport_factory: TransportFactory | None = None,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.configured_omp_bin = configured_omp_bin
        self._transport_factory = transport_factory
        self._proxy = LoopbackProviderProxy()
        self._workers: dict[str, _ChatWorker] = {}
        self._idle_pool: list[_ChatWorker] = []
        self._lock = asyncio.Lock()
        self._provider_revision = 0
        self._closing = False

    def check_runtime(
        self,
        *,
        download: bool = False,
        progress: Callable[[int], None] | None = None,
        force: bool = False,
    ) -> OmpRuntimeInfo:
        if self._transport_factory is not None:
            return OmpRuntimeInfo(
                available=True, path="<injected-test-transport>", version=OMP_VERSION,
                version_tuple=OMP_VERSION_TUPLE, compatible=True, managed=True, source="test",
            )
        return check_omp_runtime(
            self.configured_omp_bin,
            data_dir=self.data_dir,
            download=download,
            progress=progress,
            force=force,
        )

    def _shared_agent_dir(self) -> Path:
        agent_dir = self.data_dir / "omp" / "agent"
        agent_dir.mkdir(parents=True, exist_ok=True)
        return agent_dir

    def _source_dirs(self, source_key: str) -> tuple[Path, Path, Path]:
        slug = _source_slug(source_key)
        agent_dir = self._shared_agent_dir()
        scratch_cwd = self.data_dir / "omp" / "scratch" / slug
        session_dir = self.data_dir / "omp" / "sessions" / slug
        scratch_cwd.mkdir(parents=True, exist_ok=True)
        session_dir.mkdir(parents=True, exist_ok=True)
        return agent_dir, scratch_cwd, session_dir

    def is_chat_busy(self, chat_id: str) -> bool:
        w = self._workers.get(chat_id)
        return w is not None and (w.busy or not w.settled)

    def available_commands(self, chat_id: str) -> list[dict[str, Any]]:
        w = self._workers.get(chat_id)
        return w.client.available_commands if w is not None else []

    async def get_model_picker(self, chat_id: str, query: str = "") -> dict[str, Any]:
        w = self._workers.get(chat_id)
        if w is None or w.client.is_closed:
            return {"rows": [], "recent": 0, "total": 0}
        try:
            return await w.client.get_model_picker(query=query)
        except OmpRpcError:
            return {"rows": [], "recent": 0, "total": 0}

    async def get_thinking_levels(self, chat_id: str) -> list[str]:
        w = self._workers.get(chat_id)
        if w is None or w.client.is_closed:
            return ["off", "minimal", "low", "medium", "high", "xhigh"]
        try:
            levels = await w.client.get_available_thinking_levels()
            return levels or ["off", "minimal", "low", "medium", "high", "xhigh"]
        except OmpRpcError:
            return ["off", "minimal", "low", "medium", "high", "xhigh"]

    def _resolve_worker_launch(self, envelope: TaskEnvelope, scratch_cwd: Path) -> tuple[Path, tuple[str, ...], bool]:
        """Resolve (cwd, native_allowed_tools, load_context_files) respecting dbt_enabled boundary."""
        if (
            envelope.dbt_enabled
            and not envelope.advice_only
            and envelope.project_root
            and Path(envelope.project_root).expanduser().is_dir()
        ):
            cwd = Path(envelope.project_root).expanduser().resolve()
            tools = tuple(t for t in envelope.allowed_native_tools if t in NATIVE_OMP_TOOLS)
            return cwd, tools, True
        ask_only = (
            ("ask",)
            if (envelope.request_class == "agent" and "ask" in envelope.allowed_native_tools)
            else ()
        )
        return scratch_cwd, ask_only, False

    async def _ensure_worker(
        self,
        *,
        chat_id: str,
        envelope: TaskEnvelope,
        config: AIConfig,
        effort: str,
        on_diagnostic: DiagnosticCallback | None,
        on_usage: UsageCallback | None,
        on_event: RuntimeEventCallback | None = None,
    ) -> _ChatWorker:
        async with self._lock:
            agent_dir, scratch_cwd, session_dir = self._source_dirs(envelope.source_key)
            cwd, native_tools, load_context = self._resolve_worker_launch(envelope, scratch_cwd)
            approval_mode = envelope.approval_mode or "yolo"
            restricted = tuple(envelope.restricted_folders)
            # Signature excludes ephemeral per-turn context (which goes in prompt) so workers stay warm.
            signature = (
                str(cwd),
                native_tools,
                approval_mode,
                load_context,
                restricted,
                envelope.dialect,
                bool(envelope.dbt_enabled and not envelope.advice_only),
                bool(envelope.advice_only),
            )

            existing = self._workers.get(chat_id)
            if (
                existing is not None
                and not existing.client.is_closed
                and existing.source_key == envelope.source_key
                and existing.provider_revision == self._provider_revision
                and existing.signature == signature
                and self._proxy.matches_config(existing.grant.nonce, config)
            ):
                return existing
            if existing is not None:
                self._workers.pop(chat_id, None)
                self._proxy.revoke(existing.grant.nonce)
                await existing.client.close(force=True)

            session_id = _valid_session_id(chat_id)

            # Reuse a compatible settled worker from the idle pool via open_session.
            for idx, pooled in enumerate(list(self._idle_pool)):
                if (
                    not pooled.client.is_closed
                    and pooled.client.is_settled
                    and pooled.source_key == envelope.source_key
                    and pooled.provider_revision == self._provider_revision
                    and pooled.signature == signature
                    and self._proxy.matches_config(pooled.grant.nonce, config)
                ):
                    self._idle_pool.pop(idx)
                    try:
                        await pooled.client.open_session(
                            session_dir=str(session_dir.resolve()),
                            session_id=session_id or None,
                        )
                        pooled.chat_id = chat_id
                        pooled.seen_message_usage_ids.clear()
                        self._workers[chat_id] = pooled
                        return pooled
                    except OmpRpcError:
                        self._proxy.revoke(pooled.grant.nonce)
                        await pooled.client.close(force=True)

            await self._proxy.start()
            grant = self._proxy.register(config, on_diagnostic=on_diagnostic, on_usage=on_usage)
            omp_thinking = _effort_to_omp_thinking(effort)
            write_isolated_agent_config(
                agent_dir,
                proxy_base_url=grant.base_url,
                proxy_nonce=grant.nonce,
                model_id=grant.model_id,
                max_tokens=config.max_output_tokens,
                reasoning=True,
                supports_usage=config.request_usage,
                restricted_folders=restricted,
            )
            append_prompt = build_append_system_prompt(envelope)
            resume = _has_session_file(session_dir, session_id)
            if self._transport_factory is not None:
                cmd = build_omp_command(
                    "omp",
                    cwd=cwd,
                    session_dir=session_dir,
                    model_id=grant.model_id,
                    append_system_prompt=append_prompt,
                    session_id=session_id,
                    resume=resume,
                    thinking=omp_thinking,
                    allowed_tools=native_tools,
                    approval_mode=approval_mode,
                    load_context_files=load_context,
                )
                transport = self._transport_factory(cmd, build_omp_env(agent_dir), cwd)
            else:
                loop = asyncio.get_running_loop()
                last_pct = -1

                def on_download_progress(pct: int) -> None:
                    nonlocal last_pct
                    clamped = max(0, min(100, int(pct)))
                    if clamped == last_pct:
                        return
                    last_pct = clamped
                    if on_event is not None:
                        loop.call_soon_threadsafe(
                            on_event,
                            RuntimeEvent("status", f"Downloading OMP {OMP_VERSION} ({clamped}%)…"),
                        )

                if on_event is not None:
                    on_event(RuntimeEvent("status", f"Checking OMP {OMP_VERSION} runtime…"))
                info = await asyncio.to_thread(self.check_runtime, download=True, progress=on_download_progress)
                if not info.available or not info.compatible:
                    self._proxy.revoke(grant.nonce)
                    raise AIError(info.error or "OMP runtime is unavailable or incompatible.")
                if on_event is not None:
                    on_event(RuntimeEvent("status", "Starting OMP agent…"))
                cmd = build_omp_command(
                    info.path,
                    cwd=cwd,
                    session_dir=session_dir,
                    model_id=grant.model_id,
                    append_system_prompt=append_prompt,
                    session_id=session_id,
                    resume=resume,
                    thinking=omp_thinking,
                    allowed_tools=native_tools,
                    approval_mode=approval_mode,
                    load_context_files=load_context,
                )
                transport = SubprocessOmpTransport(cmd, env=build_omp_env(agent_dir), cwd=cwd)
            client = OmpRpcClient(transport)
            try:
                await client.start()
            except OmpRpcError as exc:
                self._proxy.revoke(grant.nonce)
                raise AIError(str(exc)) from None
            worker = _ChatWorker(
                chat_id=chat_id,
                source_key=envelope.source_key,
                client=client,
                grant=grant,
                agent_dir=agent_dir,
                cwd=cwd,
                session_dir=session_dir,
                signature=signature,
                effort=omp_thinking,
                provider_revision=self._provider_revision,
            )
            self._workers[chat_id] = worker
            return worker

    async def run_turn(
        self,
        *,
        chat_id: str,
        envelope: TaskEnvelope,
        prompt: str,
        config: AIConfig,
        broker: HostToolBroker,
        on_event: RuntimeEventCallback,
        on_ui_request: UIRequestCallback | None = None,
        on_usage: UsageCallback | None = None,
        on_diagnostic: DiagnosticCallback | None = None,
        abort_existing: bool = False,
        effort: str = "",
    ) -> PromptOutcome:
        """Run one OMP agent turn, distinguishing yield (prompt_result) from quiescence."""
        worker = await self._ensure_worker(
            chat_id=chat_id,
            envelope=envelope,
            config=config,
            effort=effort,
            on_diagnostic=on_diagnostic,
            on_usage=on_usage,
            on_event=on_event,
        )
        worker.busy = True
        worker.settled = False
        worker.turn_started = monotonic()
        worker.ui_wait_accumulated = 0.0
        worker.ui_wait_started = None

        proxy_requests = 0
        proxy_usage_seen = 0
        rpc_usages: list[AIUsage] = []

        def _proxy_usage(event: str, usage: AIUsage | None) -> None:
            nonlocal proxy_requests, proxy_usage_seen
            if event == "request":
                proxy_requests += 1
            elif event == "usage" and usage is not None:
                proxy_usage_seen += 1
            if on_usage is not None:
                on_usage(event, usage)

        self._proxy.set_callbacks(
            worker.grant.nonce,
            on_diagnostic=on_diagnostic,
            on_usage=_proxy_usage,
        )
        self._proxy.update_effort(worker.grant.nonce, effort)

        async def _handle_host_tool(req_id: str, name: str, args: dict[str, Any]) -> HostToolResult:
            if on_diagnostic is not None:
                on_diagnostic("Host tool call", f"{name}({args})")
            return await broker.execute(req_id, name, args)

        async def _handle_ui(frame: dict[str, Any]) -> dict[str, Any] | None:
            # Pause elapsed active-task budget while awaiting human approval/UI input!
            worker.ui_wait_started = monotonic()
            try:
                if on_ui_request is None:
                    return {"cancelled": True}
                return await on_ui_request(frame)
            finally:
                if worker.ui_wait_started is not None:
                    worker.ui_wait_accumulated += monotonic() - worker.ui_wait_started
                    worker.ui_wait_started = None

        def _handle_event(frame: dict[str, Any]) -> None:
            ftype = str(frame.get("type") or "")
            if ftype == "message_update":
                ame = frame.get("assistantMessageEvent")
                if isinstance(ame, dict):
                    subtype = ame.get("type")
                    if subtype == "text_delta" and isinstance(ame.get("delta"), str):
                        on_event(RuntimeEvent("text_delta", ame["delta"]))
                    elif subtype == "thinking_delta" and isinstance(ame.get("delta"), str):
                        on_event(RuntimeEvent("thinking_delta", ame["delta"]))
            elif ftype == "message_end":
                msg = frame.get("message")
                msg_id = str(frame.get("messageId") or "")
                if (
                    isinstance(msg, dict)
                    and msg.get("role") == "assistant"
                    and isinstance(msg.get("usage"), dict)
                    and (not msg_id or msg_id not in worker.seen_message_usage_ids)
                ):
                    if msg_id:
                        worker.seen_message_usage_ids.add(msg_id)
                    raw_u = msg["usage"]
                    p_tok = raw_u.get("input") if type(raw_u.get("input")) is int else (
                        raw_u.get("prompt_tokens") if type(raw_u.get("prompt_tokens")) is int else None
                    )
                    c_tok = raw_u.get("output") if type(raw_u.get("output")) is int else (
                        raw_u.get("completion_tokens") if type(raw_u.get("completion_tokens")) is int else None
                    )
                    t_tok = raw_u.get("totalTokens") if type(raw_u.get("totalTokens")) is int else (
                        raw_u.get("total_tokens") if type(raw_u.get("total_tokens")) is int else None
                    )
                    parsed = AIUsage(prompt_tokens=p_tok, completion_tokens=c_tok, total_tokens=t_tok)
                    rpc_usages.append(parsed)
                    on_event(RuntimeEvent("usage_snapshot", data={"usage": parsed}))
            elif ftype == "tool_execution_start":
                on_event(RuntimeEvent("tool_start", str(frame.get("toolName") or ""), frame))
            elif ftype == "tool_execution_end":
                on_event(RuntimeEvent("tool_end", str(frame.get("toolName") or ""), frame))
            elif ftype in {"auto_retry_start", "auto_retry_end"}:
                on_event(RuntimeEvent("retry", ftype, frame))
            elif ftype in {"auto_compaction_start", "auto_compaction_end", "manual_compaction_start", "manual_compaction_end"}:
                on_event(RuntimeEvent("compaction", ftype, frame))
            elif ftype == "queue_update":
                on_event(RuntimeEvent("queue_update", "", frame))
            elif ftype == "session_settled":
                worker.settled = True
                on_event(RuntimeEvent("settled"))
            elif ftype in {"rpc_protocol_error", "rpc_frame_error"}:
                on_event(RuntimeEvent("error", str(frame.get("error") or "OMP RPC protocol error"), frame))

        worker.client.set_handlers(
            on_event=_handle_event,
            on_host_tool=_handle_host_tool,
            on_ui_request=_handle_ui,
        )
        try:
            specs = broker.tool_specs()
            wire = [s.to_wire() for s in specs]
            if wire != worker.last_tool_wire:
                await worker.client.set_host_tools(specs)
                worker.last_tool_wire = wire
            omp_thinking = _effort_to_omp_thinking(effort)
            if omp_thinking and omp_thinking != worker.effort:
                try:
                    await worker.client.set_thinking_level(omp_thinking)
                    worker.effort = omp_thinking
                except OmpRpcError:
                    pass
            elif not omp_thinking and worker.effort:
                worker.effort = ""
            on_event(RuntimeEvent("status", "Sending request to model…"))
            outcome_fut = await worker.client.prompt(prompt, abort_existing=abort_existing)
            raw_ceiling = envelope.task_elapsed_seconds
            ceiling = 0 if raw_ceiling == 0 else max(30, int(raw_ceiling or DEFAULT_TASK_ELAPSED_SECONDS))
            while not outcome_fut.done():
                if ceiling > 0:
                    paused = worker.ui_wait_accumulated + (
                        (monotonic() - worker.ui_wait_started) if worker.ui_wait_started is not None else 0.0
                    )
                    active_elapsed = (monotonic() - worker.turn_started) - paused
                    if active_elapsed >= ceiling:
                        try:
                            await worker.client.abort()
                        except OmpRpcError:
                            pass
                        raise AIError(
                            f"Agent task reached its active elapsed ceiling ({ceiling // 60} min). "
                            "Workspace changes remain on disk; send Continue to resume."
                        )
                done, _ = await asyncio.wait({outcome_fut}, timeout=0.5)
                if done:
                    break
            outcome = outcome_fut.result()
            if on_usage is not None:
                if proxy_requests == 0 and outcome.status == "completed":
                    for _ in range(max(1, len(rpc_usages))):
                        on_usage("request", None)
                    for parsed in rpc_usages:
                        on_usage("usage", parsed)
                elif proxy_requests > 0 and proxy_usage_seen == 0 and rpc_usages:
                    for parsed in rpc_usages:
                        on_usage("usage", parsed)
            worker.settled = outcome.session_settled
            on_event(RuntimeEvent("yielded", outcome.status, {"settled": outcome.session_settled, "error": outcome.error_message}))
            return outcome
        except OmpRpcError as exc:
            raise AIError(str(exc)) from None
        finally:
            worker.busy = False

    async def release_chat(self, chat_id: str) -> None:
        """Return a settled idle worker to the pool (e.g. on closing a chat tab)."""
        async with self._lock:
            w = self._workers.pop(chat_id, None)
            if w is None:
                return
            if not self._closing and not w.busy and w.settled and not w.client.is_closed and len(self._idle_pool) < _MAX_IDLE_POOL:
                w.client.set_handlers()
                self._proxy.set_callbacks(w.grant.nonce)
                self._idle_pool.append(w)
                return
        self._proxy.revoke(w.grant.nonce)
        await w.client.close(force=True)

    async def cancel_chat(self, chat_id: str) -> None:
        # Detach before awaiting abort so a replacement turn keeps its own binding.
        w = self._workers.pop(chat_id, None)
        if w is None:
            return
        self._proxy.revoke(w.grant.nonce)
        try:
            await w.client.abort()
        except OmpRpcError:
            pass
        await w.client.close(force=True)

    async def delete_chat(self, source_key: str, chat_id: str) -> None:
        await self.cancel_chat(chat_id)
        session_id = _valid_session_id(chat_id)
        if session_id:
            session_dir = self.data_dir / "omp" / "sessions" / _source_slug(source_key)
            if session_dir.is_dir():
                for item in list(session_dir.glob(f"*{session_id}*")):
                    try:
                        if item.is_file():
                            item.unlink(missing_ok=True)
                    except OSError:
                        pass

    async def providers_changed(self) -> None:
        self._provider_revision += 1
        self._proxy.revoke_all()
        workers = list(self._workers.values()) + list(self._idle_pool)
        self._workers.clear()
        self._idle_pool.clear()
        for w in workers:
            await w.client.close(force=True)

    async def shutdown(self) -> None:
        self._closing = True
        await self.providers_changed()
        await self._proxy.close()
