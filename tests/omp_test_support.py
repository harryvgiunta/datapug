"""Shared deterministic OMP Protocol v2 transport and host-tool helpers for tests."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from datapug.ai.client import AIConfig
from datapug.ai.host_tools import HostToolBroker
from datapug_dbt.dbt_run import find_dbt_runtime
from datapug.tui.session import Session

DEFAULT_TEST_AI = AIConfig("https://provider.invalid/v1", "test-model", "test-secret-key")


class ScriptedOmpTransport:
    """Deterministic in-memory OMP Protocol v2 transport for TUI and runtime tests.

    Turn handlers receive ``(transport, prompt_frame)`` and can call:
      - ``await transport.emit_text("...")``
      - ``await transport.emit_native_tool("edit", {"path": "models/a.sql"})``
      - ``result = await transport.call_host_tool("inspect_schema", {...})``
      - ``reply = await transport.ask_ui("select", title=..., message=..., options=[...], approval=True)``
      - ``await transport.finish_turn(prompt_id, status="completed", settled=True)``
    """

    def __init__(
        self,
        turn_handler: Callable[[ScriptedOmpTransport, dict[str, Any]], Awaitable[None]],
        *,
        cmd: list[str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        thinking_levels: list[str] | None = None,
    ) -> None:
        self._turn_handler = turn_handler
        self.cmd = list(cmd or [])
        self.env = dict(env or {})
        self.cwd = cwd or ""
        self.thinking_levels = list(thinking_levels or ["off", "minimal", "low", "medium", "high", "xhigh"])
        self.q: asyncio.Queue[bytes] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.host_tools: list[dict[str, Any]] = []
        self.aborted: bool = False
        self.closed: bool = False
        self._tool_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._ui_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._active_turn_task: asyncio.Task[None] | None = None
        self._call_seq = 0
        self._ui_seq = 0

    async def start(self) -> None:
        await self.push({
            "type": "ready",
            "protocolVersion": 1,
            "supportedProtocolVersions": [1, 2],
            "maxFrameBytes": 1_048_576,
            "maxReassembledFrameBytes": 67_108_864,
        })

    async def write_line(self, line: bytes) -> None:
        frame = json.loads(line.decode("utf-8"))
        self.sent.append(frame)
        ft = frame.get("type")
        fid = frame.get("id")
        if ft == "negotiate_protocol":
            await self.push({"id": fid, "type": "response", "command": ft, "success": True, "data": {"protocolVersion": 2}})
        elif ft == "set_host_tools":
            self.host_tools = list(frame.get("tools") or [])
            await self.push({"id": fid, "type": "response", "command": ft, "success": True, "data": {}})
        elif ft in {"set_event_filter", "set_thinking_level", "set_model", "new_session", "open_session"}:
            await self.push({"id": fid, "type": "response", "command": ft, "success": True, "data": {}})
        elif ft == "get_available_thinking_levels":
            await self.push({
                "id": fid, "type": "response", "command": ft, "success": True,
                "data": {"levels": list(self.thinking_levels)},
            })
        elif ft == "get_available_commands":
            await self.push({
                "id": fid, "type": "response", "command": ft, "success": True,
                "data": {"commands": []},
            })
        elif ft == "host_tool_result":
            call_id = str(frame.get("id") or "")
            fut = self._tool_waiters.pop(call_id, None)
            if fut is not None and not fut.done():
                fut.set_result(frame)
        elif ft == "extension_ui_response":
            req_id = str(frame.get("id") or "")
            fut = self._ui_waiters.pop(req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(frame)
        elif ft == "abort":
            self.aborted = True
            if self._active_turn_task is not None and not self._active_turn_task.done():
                self._active_turn_task.cancel()
            await self.push({"id": fid, "type": "response", "command": ft, "success": True, "data": {}})
        elif ft in {"prompt", "abort_and_prompt"}:
            if ft == "abort_and_prompt" and self._active_turn_task is not None and not self._active_turn_task.done():
                self._active_turn_task.cancel()
            await self.push({"id": fid, "type": "response", "command": ft, "success": True, "data": {}})
            await self.push({"type": "agent_start"})
            self._active_turn_task = asyncio.create_task(self._run_handler(frame))

    async def _run_handler(self, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        try:
            await self._turn_handler(self, frame)
        except asyncio.CancelledError:
            await self.push({
                "type": "prompt_result", "id": pid, "agentInvoked": True,
                "status": "aborted", "sessionSettled": True,
            })
            await self.push({"type": "session_settled"})
            raise
        except Exception as exc:
            await self.push({
                "type": "prompt_result", "id": pid, "agentInvoked": True,
                "status": "error", "error": str(exc), "sessionSettled": True,
            })
            await self.push({"type": "session_settled"})

    async def emit_text(self, text: str, *, message_id: str = "m1") -> None:
        await self.push({
            "type": "message_update",
            "messageId": message_id,
            "assistantMessageEvent": {"type": "text_delta", "delta": text},
        })

    async def emit_native_tool(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        *,
        is_error: bool = False,
    ) -> None:
        """Emit OMP native tool_execution_start/end events for activity & live refresh testing."""
        self._call_seq += 1
        call_id = f"ntc-{self._call_seq}"
        await self.push({
            "type": "tool_execution_start",
            "toolCallId": call_id,
            "toolName": tool_name,
            "args": args or {},
        })
        await self.push({
            "type": "tool_execution_end",
            "toolCallId": call_id,
            "toolName": tool_name,
            "args": args or {},
            "isError": is_error,
        })

    async def emit_usage(self, prompt_tokens: int = 0, completion_tokens: int = 0, total_tokens: int | None = None) -> None:
        usage: dict[str, Any] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        }
        if total_tokens is not None:
            usage["total_tokens"] = total_tokens
        await self.push({"type": "message_end", "message": {"role": "assistant", "usage": usage}})

    async def call_host_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        self._call_seq += 1
        call_id = f"htc-{self._call_seq}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._tool_waiters[call_id] = fut
        await self.push({
            "type": "host_tool_call",
            "id": call_id,
            "toolCallId": call_id,
            "toolName": tool_name,
            "arguments": arguments or {},
        })
        frame = await fut
        result = frame.get("result") or {}
        content = result.get("content") or []
        text = content[0].get("text", "") if content and isinstance(content[0], dict) else ""
        try:
            parsed = json.loads(text) if text else {}
        except ValueError:
            parsed = {"raw": text}
        return {"is_error": bool(result.get("isError")), "text": text, "data": parsed, "frame": frame}

    async def ask_ui(self, method: str, **payload: Any) -> dict[str, Any]:
        self._ui_seq += 1
        req_id = str(payload.pop("id", f"ui-{self._ui_seq}"))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._ui_waiters[req_id] = fut
        await self.push({"type": "extension_ui_request", "id": req_id, "method": method, **payload})
        return await fut

    async def finish_turn(
        self,
        prompt_id: str,
        *,
        status: str = "completed",
        settled: bool = True,
        error: str = "",
    ) -> None:
        msg: dict[str, Any] = {
            "type": "prompt_result",
            "id": prompt_id,
            "agentInvoked": True,
            "status": status,
            "sessionSettled": settled,
        }
        if error:
            msg["error"] = error
        await self.push(msg)
        if settled:
            await self.push({"type": "session_settled"})

    async def emit_settled(self) -> None:
        await self.push({"type": "session_settled"})

    async def read_line(self) -> bytes:
        return await self.q.get()

    async def push(self, obj: dict[str, Any]) -> None:
        await self.q.put((json.dumps(obj) + "\n").encode("utf-8"))

    def _fail_waiters(self) -> None:
        for waiters in (self._tool_waiters, self._ui_waiters):
            for fut in list(waiters.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("transport closed"))
            waiters.clear()

    async def close_stdin(self) -> None:
        self.closed = True
        self._fail_waiters()
        await self.q.put(b"")

    async def terminate(self) -> None:
        self.closed = True
        self._fail_waiters()
        if self._active_turn_task is not None and not self._active_turn_task.done():
            self._active_turn_task.cancel()
        await self.q.put(b"")

    async def wait(self) -> int:
        return 0

    def read_stderr_tail(self) -> str:
        return ""


def install_omp(
    session: Session,
    turn_handler: Callable[[ScriptedOmpTransport, dict[str, Any]], Awaitable[None]],
    *,
    config: AIConfig | None = DEFAULT_TEST_AI,
) -> list[ScriptedOmpTransport]:
    """Wire a scripted OMP transport into ``session`` and return created transports."""
    transports: list[ScriptedOmpTransport] = []
    if config is not None:
        session.update_settings(ai=config, remember_ai_key=False)

    def factory(cmd: list[str], env: dict[str, str], cwd: str) -> ScriptedOmpTransport:
        t = ScriptedOmpTransport(turn_handler, cmd=cmd, env=env, cwd=cwd)
        transports.append(t)
        return t

    session.omp_transport_factory = factory
    return transports


async def broker_call(
    session: Session,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    source_id: str | None = None,
    allowed_tools: frozenset[str] | None = None,
    read_current_sql_cb: Callable[[], dict[str, Any]] | None = None,
    edit_current_sql_cb: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
    create_sql_page_cb: Callable[[str, str, str], Awaitable[dict[str, Any]]] | None = None,
    edit_function_draft_cb: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    save_function_cb: Callable[..., Awaitable[tuple[bool, str]]] | None = None,
    refresh_schema_cb: Callable[[], Awaitable[str | None]] | None = None,
) -> dict[str, Any]:
    """Invoke a real HostToolBroker tool against a Session and return parsed JSON."""
    sid = source_id or session.active_id
    src = session.sources[sid]
    skey = session.source_key(sid)
    broker = HostToolBroker(
        session=session,
        source=src,
        source_key=skey,
        generation_check=lambda: True,
        allowed_tools=allowed_tools,
        read_current_sql_cb=read_current_sql_cb,
        edit_current_sql_cb=edit_current_sql_cb,
        create_sql_page_cb=create_sql_page_cb,
        edit_function_draft_cb=edit_function_draft_cb,
        save_function_cb=save_function_cb,
        refresh_schema_cb=refresh_schema_cb,
    )
    res = await broker.execute("test-call", tool_name, arguments or {})
    return json.loads(res.text)


def script_steps(
    tool_calls: list[tuple[str, dict[str, Any]]] | None = None,
    *,
    disk_writes: dict[str, str] | None = None,
    reply: str = "Done.",
    usage: tuple[int, int, int] | None = None,
) -> Callable[[ScriptedOmpTransport, dict[str, Any]], Awaitable[None]]:
    """Build a deterministic OMP turn handler executing host tools / native writes then replying."""
    steps = list(tool_calls or ())
    writes = dict(disk_writes or {})

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        for name, args in steps:
            await transport.call_host_tool(name, args)
        for rel_path, content in writes.items():
            full = Path(transport.cwd) / rel_path
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(content, encoding="utf-8", newline="\n")
            await transport.emit_native_tool("write", {"path": rel_path})
        if reply:
            await transport.emit_text(reply)
        if usage is not None:
            await transport.emit_usage(*usage)
        await transport.finish_turn(pid, status="completed", settled=True)

    return handler


def project_app(
    tmp_path: Path,
    home: Path,
    turn_handler: Callable[[ScriptedOmpTransport, dict[str, Any]], Awaitable[None]] | None = None,
    *,
    auto_accept: bool = True,
    auto_approve: bool = True,
):
    """Create a DataPugApp rooted on a dbt project with optional scripted OMP transport."""
    from datapug.tui.app import DataPugApp

    session = Session(data_dir=tmp_path / "app-state", dbt_root=home)
    session.update_settings(
        ai=DEFAULT_TEST_AI,
        remember_ai_key=False,
        ai_auto_accept=auto_accept,
        ai_auto_approve_tools=auto_approve,
        ai_allow_schema_refreshes=True,
    )
    if turn_handler is not None:
        install_omp(session, turn_handler, config=None)
    return DataPugApp(session)


async def finish_chat(app: Any, pilot: Any, *, timeout: float = 5.0) -> None:
    """Wait until all active AI chat workers and Textual workers finish."""
    await pilot.pause(0.05)
    async with asyncio.timeout(timeout):
        while any(c.worker is not None for c in app.ai_chats.chats.values()):
            await pilot.pause(0.02)
        await app.workers.wait_for_complete()
        await pilot.pause(0.05)


async def send_chat(app: Any, pilot: Any, prompt: str) -> None:
    """Open AI panel, enter prompt, submit, and await turn completion."""
    from textual.widgets import TextArea

    app.action_ai()
    await pilot.pause()
    field = app.ai_panel.query_one("#ai-input", TextArea)
    field.load_text(prompt)
    app.ai_panel.action_send()
    await finish_chat(app, pilot)


def offline_manifest(tmp_path: Path, home: Path) -> dict[str, Any]:
    """Generate a real dbt parse manifest.json against an unreachable offline profile."""
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    (profiles_dir / "profiles.yml").write_text(
        "demo:\n  target: offline\n  outputs:\n    offline:\n"
        "      type: postgres\n      host: 127.0.0.1\n      port: 1\n      user: offline\n"
        "      password: unused\n      dbname: offline\n      schema: public\n      threads: 1\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("DBT_")}
    env.update(DBT_SEND_ANONYMOUS_USAGE_STATS="false", DBT_UPLOAD_TO_ARTIFACTS_INGEST_API="false")
    subprocess.run(
        [*find_dbt_runtime(home, sys.prefix).argv, "parse", "--profiles-dir", str(profiles_dir)],
        cwd=home,
        env=env,
        check=True,
        capture_output=True,
        timeout=30,
    )
    return json.loads((home / "target/manifest.json").read_bytes())
