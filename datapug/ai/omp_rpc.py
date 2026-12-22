"""Protocol v2 JSONL RPC client and isolated process manager for OMP.

Wire protocol contract derived from can1357/oh-my-pi (MIT License, docs/rpc.md).
DataPug never loads a user's ambient OMP extensions, MCP servers, rules, skills,
auth store, or host-project working directory into an agent worker.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from typing import Any, Protocol
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import yaml

from datapug.process import _WindowsJob
from datapug.omp_bundle import OMP_VERSION, OMP_VERSION_TUPLE, OmpBundleError, is_bundled_omp, managed_omp

MIN_OMP_VERSION = (19, 0, 0)
DEFAULT_MAX_FRAME_BYTES = 4_194_304
DEFAULT_MAX_REASSEMBLED_BYTES = 268_435_456
NATIVE_OMP_TOOLS: tuple[str, ...] = (
    "read", "edit", "write", "bash", "grep", "glob", "todo", "ask", "task",
)
VALID_APPROVAL_MODES: frozenset[str] = frozenset({"yolo", "write", "always-ask-cached", "always-ask"})
_RUNTIME_CHECK_LOCK = threading.Lock()
_RUNTIME_CHECK_CACHE: dict[tuple[str, int, int, int, int, bool, str], OmpRuntimeInfo] = {}
_VERSION_RE = re.compile(r"\b(?:omp/|omp\s+v?)(\d+)\.(\d+)\.(\d+)(?:[-+][^\s]+)?", re.IGNORECASE)
_SENSITIVE_ENV_PREFIXES = (
    "PI_", "OMP_", "DATAPUG_", "ANTHROPIC_", "OPENAI_", "GEMINI_", "AZURE_OPENAI_",
    "OPENROUTER_", "GROQ_", "CEREBRAS_", "XAI_", "MISTRAL_", "ZAI_", "MINIMAX_",
    "YOLO_", "COPILOT_", "CURSOR_", "CLINE_", "OPENCODE_", "KILO_", "STEPFUN_",
    "AWS_", "GOOGLE_", "EXA_", "BRAVE_", "PERPLEXITY_", "TAVILY_", "TINYFISH_",
    "KEENABLE_", "SOFYA_", "FIRECRAWL_", "TYPESAFE_", "CLAUDE_", "CODEX_",
    "GITHUB_TOKEN", "GH_TOKEN", "CLOUDFLARE_", "PGPASSWORD", "PGPASSFILE",
    "DATABASE_URL", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
)


class OmpRpcError(RuntimeError):
    """Safe, user-facing OMP RPC or runtime error."""

    def __init__(self, message: str, *, code: str = "", command: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.command = command


class OmpProtocolError(OmpRpcError):
    """Malformed or disallowed RPC frame or chunk sequence."""


@dataclass(frozen=True)
class OmpRuntimeInfo:
    available: bool
    path: str = ""
    version: str = ""
    version_tuple: tuple[int, int, int] | None = None
    compatible: bool = False
    error: str = ""
    managed: bool = False
    source: str = ""

    @property
    def summary(self) -> str:
        if not self.available:
            return self.error or "OMP runtime not found"
        if not self.compatible:
            return self.error or f"OMP {self.version or 'unknown'} is incompatible (need >= {'.'.join(map(str, MIN_OMP_VERSION))})"
        if self.managed and self.source == "bundled":
            return f"OMP {self.version} (bundled)"
        if self.managed:
            return f"OMP {self.version} (managed · {self.path})"
        return f"OMP {self.version} ({self.path})"


@dataclass(frozen=True)
class ReadyInfo:
    protocol_version: int = 1
    supported_versions: tuple[int, ...] = (1,)
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
    max_reassembled_bytes: int = DEFAULT_MAX_REASSEMBLED_BYTES
    supports_bash_exclude: bool = False


@dataclass(frozen=True)
class PromptOutcome:
    id: str
    agent_invoked: bool
    status: str  # "completed" | "aborted" | "error"
    session_settled: bool
    error_message: str = ""
    error_code: str = ""
    retryable: bool = False


@dataclass(frozen=True)
class HostToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    label: str = ""
    load_mode: str = "essential"
    hidden: bool = False

    def to_wire(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "loadMode": self.load_mode,
        }
        if self.label:
            payload["label"] = self.label
        if self.hidden:
            payload["hidden"] = True
        return payload


@dataclass(frozen=True)
class HostToolResult:
    text: str
    is_error: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_wire(self, request_id: str) -> dict[str, Any]:
        result: dict[str, Any] = {"content": [{"type": "text", "text": self.text}]}
        if self.details:
            result["details"] = self.details
        payload: dict[str, Any] = {
            "type": "host_tool_result",
            "id": request_id,
            "result": result,
        }
        if self.is_error:
            payload["isError"] = True
        return payload


class OmpTransport(Protocol):
    """Bidirectional line-oriented JSON transport (real subprocess or test harness)."""

    async def start(self) -> None: ...
    async def write_line(self, line: bytes) -> None: ...
    async def read_line(self) -> bytes: ...
    async def close_stdin(self) -> None: ...
    async def terminate(self) -> None: ...
    async def wait(self) -> int: ...
    def read_stderr_tail(self) -> str: ...


def _resolve_omp_binary(
    configured_path: str = "",
    *,
    data_dir: Path | None = None,
    download: bool = False,
    progress: Callable[[int], None] | None = None,
) -> tuple[str | None, bool, str, str]:
    """Resolve explicit override (DATAPUG_OMP_BIN / setting) or DataPug's pinned managed OMP."""
    env_bin = os.environ.get("DATAPUG_OMP_BIN", "").strip()
    if env_bin:
        path = Path(env_bin).expanduser()
        if path.is_file():
            return str(path.resolve()), False, "override", ""
        if found := shutil.which(env_bin):
            return found, False, "override", ""
        return None, False, "override", f"Configured DATAPUG_OMP_BIN was not found: {env_bin}"

    cfg_bin = configured_path.strip()
    if cfg_bin:
        path = Path(cfg_bin).expanduser()
        if path.is_file():
            return str(path.resolve()), False, "override", ""
        if found := shutil.which(cfg_bin):
            return found, False, "override", ""
        return None, False, "override", f"Configured OMP binary override was not found: {cfg_bin}"

    try:
        managed = managed_omp(data_dir=data_dir, download=download, progress=progress)
    except OmpBundleError as exc:
        return None, True, "managed", str(exc)
    source = "bundled" if is_bundled_omp(managed) else "managed"
    return str(managed.resolve()), True, source, ""


def discover_omp_binary(
    configured_path: str = "",
    *,
    data_dir: Path | None = None,
    download: bool = False,
    progress: Callable[[int], None] | None = None,
) -> str | None:
    """Resolve OMP executable: DATAPUG_OMP_BIN -> setting override -> bundled/managed pinned OMP."""
    binary, _, _, _ = _resolve_omp_binary(
        configured_path,
        data_dir=data_dir,
        download=download,
        progress=progress,
    )
    return binary


def parse_omp_version(output: str) -> tuple[str, tuple[int, int, int] | None]:
    match = _VERSION_RE.search(output or "")
    if match is None:
        return "", None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    return f"{major}.{minor}.{patch}", (major, minor, patch)


def check_omp_runtime(
    configured_path: str = "",
    *,
    data_dir: Path | None = None,
    download: bool = False,
    progress: Callable[[int], None] | None = None,
    timeout: float = 15.0,
    force: bool = False,
) -> OmpRuntimeInfo:
    """Verify explicit OMP override or DataPug's pinned bundled/managed OMP; never contacts a model provider."""
    binary, managed, source, err = _resolve_omp_binary(
        configured_path,
        data_dir=data_dir,
        download=download,
        progress=progress,
    )
    if not binary:
        return OmpRuntimeInfo(
            available=False,
            managed=managed,
            source=source,
            error=err or f"Managed OMP {OMP_VERSION} is unavailable. Run Check OMP runtime online or configure an override in Settings.",
        )
    cache_key: tuple[str, int, int, int, int, bool, str] | None = None
    try:
        st = Path(binary).stat()
        cache_key = (binary, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, managed, source)
    except OSError:
        cache_key = None
    if not force and cache_key is not None:
        with _RUNTIME_CHECK_LOCK:
            cached = _RUNTIME_CHECK_CACHE.get(cache_key)
            if cached is not None:
                return cached
    try:
        env = {k: v for k, v in os.environ.items() if not _is_sensitive_env(k)}
        env["NO_COLOR"] = "1"
        env["CI"] = "1"
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return OmpRuntimeInfo(
            available=False,
            path=binary,
            managed=managed,
            source=source,
            error="Could not execute the OMP binary.",
        )
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    version, parsed = parse_omp_version(text)
    if proc.returncode != 0 or parsed is None:
        return OmpRuntimeInfo(
            available=True,
            path=binary,
            version=version,
            compatible=False,
            managed=managed,
            source=source,
            error="OMP did not report a recognized version.",
        )
    if managed:
        compatible = parsed == OMP_VERSION_TUPLE
        mismatch_error = (
            f"Managed OMP {version} is out of sync with DataPug's pinned OMP {OMP_VERSION}. "
            "Reinstall DataPug or re-run Check OMP runtime."
        )
    else:
        compatible = parsed >= MIN_OMP_VERSION
        min_str = ".".join(map(str, MIN_OMP_VERSION))
        mismatch_error = f"OMP {version} is older than DataPug's required minimum ({min_str})."
    result = OmpRuntimeInfo(
        available=True,
        path=binary,
        version=version,
        version_tuple=parsed,
        compatible=compatible,
        managed=managed,
        source=source,
        error="" if compatible else mismatch_error,
    )
    if cache_key is not None and result.available and result.compatible:
        with _RUNTIME_CHECK_LOCK:
            _RUNTIME_CHECK_CACHE[cache_key] = result
    return result


def _is_sensitive_env(name: str) -> bool:
    upper = name.upper()
    return any(upper == prefix or upper.startswith(prefix) for prefix in _SENSITIVE_ENV_PREFIXES)


def build_omp_env(agent_dir: Path) -> dict[str, str]:
    """Build a scrubbed environment isolating OMP from ambient user state and secrets."""
    env = {k: v for k, v in os.environ.items() if not _is_sensitive_env(k)}
    env["PI_CODING_AGENT_DIR"] = str(agent_dir.resolve())
    env["PI_NO_PTY"] = "1"
    env["PI_NO_TITLE"] = "1"
    env["NO_COLOR"] = "1"
    env["CI"] = "1"
    return env


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=f".{path.name}-", suffix=".tmp", delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(data)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass


def write_isolated_agent_config(
    agent_dir: Path,
    *,
    proxy_base_url: str,
    proxy_nonce: str,
    model_id: str,
    provider_name: str = "datapug-proxy",
    max_tokens: int | None = None,
    context_window: int = 1_000_000,
    reasoning: bool = True,
    supports_usage: bool = False,
    available_models: tuple[str, ...] = (),
    restricted_folders: tuple[str, ...] = (),
) -> None:
    """Write isolated OMP models.yml and config.yml containing ZERO real credentials.

    Declares compat.thinkingFormat='openai' and supportsReasoningEffort=True so OMP
    never blocks Turn 1 firing 6-14 live thinking_capability probe completions.
    """
    agent_dir.mkdir(parents=True, exist_ok=True)
    model_ids = list(dict.fromkeys([model_id, *available_models]))
    model_entries = []
    for mid in model_ids:
        compat: dict[str, Any] = {
            "thinkingFormat": "openai",
            "supportsReasoningEffort": True,
        }
        if supports_usage:
            compat["supportsUsageInStreaming"] = True
        entry: dict[str, Any] = {
            "id": mid,
            "name": mid,
            "reasoning": bool(reasoning),
            "input": ["text"],
            "contextWindow": int(context_window),
            "maxTokens": int(max_tokens) if max_tokens and max_tokens > 0 else 1_000_000,
            "compat": compat,
        }
        model_entries.append(entry)
    models_doc = {
        "providers": {
            provider_name: {
                "baseUrl": proxy_base_url,
                "api": "openai-completions",
                "apiKey": proxy_nonce,
                "authHeader": True,
                "models": model_entries,
            }
        }
    }
    tools_cfg: dict[str, Any] = {"commands": False}
    if restricted_folders:
        tools_cfg["restrictedFolders"] = [str(f) for f in restricted_folders if str(f).strip()]
    config_doc = {
        "bash": {"direnv": "off"},
        "tools": tools_cfg,
        "providers": {"cacheWarming": "off"},
        "memory": {"enabled": False},
        "advisor": {"enabled": False},
    }
    _atomic_write_text(agent_dir / "models.yml", yaml.safe_dump(models_doc, sort_keys=False))
    _atomic_write_text(agent_dir / "config.yml", yaml.safe_dump(config_doc, sort_keys=False))


def canonical_omp_session_id(session_id: str) -> str:
    """Return a canonical lowercase UUID required by OMP --session-id / open_session."""
    raw = str(session_id or "").strip()
    if not raw:
        return ""
    try:
        return str(UUID(raw))
    except ValueError:
        return str(uuid5(NAMESPACE_URL, f"datapug:omp-session:{raw}"))


def build_omp_command(
    binary: str,
    *,
    cwd: Path,
    session_dir: Path,
    model_id: str,
    provider_name: str = "datapug-proxy",
    append_system_prompt: str = "",
    system_prompt: str = "",
    session_id: str = "",
    resume: bool = False,
    thinking: str = "",
    allowed_tools: tuple[str, ...] = (),
    approval_mode: str = "yolo",
    load_context_files: bool = False,
) -> list[str]:
    """Build isolated omp --mode rpc-ui argv with explicit native tool allowlist & approval mode."""
    mode = approval_mode if approval_mode in VALID_APPROVAL_MODES else "yolo"
    cmd = [
        binary,
        "--mode", "rpc-ui",
        "--no-tools",
        "--no-extensions",
        "--no-skills",
        "--no-rules",
        "--no-lsp",
        "--no-pty",
        "--no-title",
        "--offline",
        "--cwd", str(cwd.resolve()),
        "--session-dir", str(session_dir.resolve()),
        "--model", f"{provider_name}/{model_id}",
        "--approval-mode", mode,
    ]
    if not load_context_files:
        cmd.append("--no-context-files")
    if allowed_tools:
        filtered = [t for t in allowed_tools if t in NATIVE_OMP_TOOLS]
        if filtered:
            cmd.extend(["--tools", ",".join(filtered)])
    if append_system_prompt:
        cmd.extend(["--append-system-prompt", append_system_prompt])
    elif system_prompt:
        cmd.extend(["--system-prompt", system_prompt])
    canonical_sid = canonical_omp_session_id(session_id) if session_id else ""
    if resume and canonical_sid:
        cmd.extend(["--resume", canonical_sid])
    elif canonical_sid:
        cmd.extend(["--session-id", canonical_sid])
    if thinking:
        cmd.extend(["--thinking", thinking])
    return cmd


class RpcFrameDecoder:
    """Protocol v1/v2 JSONL frame decoder with strict rpc_chunk reassembly."""

    def __init__(
        self,
        *,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        max_reassembled_bytes: int = DEFAULT_MAX_REASSEMBLED_BYTES,
    ) -> None:
        self.max_frame_bytes = max_frame_bytes
        self.max_reassembled_bytes = max_reassembled_bytes
        self._chunk_id: str | None = None
        self._chunk_count: int = 0
        self._chunk_expected_bytes: int = 0
        self._chunk_next_index: int = 0
        self._chunk_buf = bytearray()

    def reset_chunks(self) -> None:
        self._chunk_id = None
        self._chunk_count = 0
        self._chunk_expected_bytes = 0
        self._chunk_next_index = 0
        self._chunk_buf.clear()

    @property
    def in_chunk_sequence(self) -> bool:
        return self._chunk_id is not None

    def feed_line(self, raw: bytes) -> dict[str, Any] | None:
        """Decode one JSONL line. Returns None while accumulating an incomplete rpc_chunk."""
        if not raw or not raw.strip():
            return None
        if len(raw) > self.max_frame_bytes * 2:
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC frame exceeded physical frame size limit.")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC emitted invalid UTF-8.") from None
        try:
            obj = json.loads(text)
        except ValueError:
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC emitted malformed JSON.") from None
        if not isinstance(obj, dict):
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC frame must be a JSON object.")
        if obj.get("type") == "rpc_chunk":
            return self._consume_chunk(obj)
        if self._chunk_id is not None:
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC interrupted an active rpc_chunk sequence.")
        return obj

    def _consume_chunk(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        chunk_id = frame.get("chunkId")
        index = frame.get("index")
        count = frame.get("count")
        byte_length = frame.get("byteLength")
        data = frame.get("data")
        if (
            not isinstance(chunk_id, str) or not chunk_id
            or type(index) is not int or index < 0
            or type(count) is not int or count < 1 or index >= count
            or type(byte_length) is not int or byte_length < 1
            or byte_length > self.max_reassembled_bytes
            or not isinstance(data, str)
        ):
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC emitted an invalid rpc_chunk header.")
        if self._chunk_id is None:
            if index != 0:
                raise OmpProtocolError("OMP RPC chunk sequence did not start at index 0.")
            self._chunk_id = chunk_id
            self._chunk_count = count
            self._chunk_expected_bytes = byte_length
            self._chunk_next_index = 0
            self._chunk_buf.clear()
        elif (
            chunk_id != self._chunk_id
            or count != self._chunk_count
            or byte_length != self._chunk_expected_bytes
            or index != self._chunk_next_index
        ):
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC emitted interleaved or out-of-order rpc_chunk frames.")
        try:
            decoded = base64.b64decode(data.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC emitted invalid base64 in rpc_chunk.") from None
        if len(self._chunk_buf) + len(decoded) > self._chunk_expected_bytes:
            self.reset_chunks()
            raise OmpProtocolError("OMP RPC rpc_chunk bytes exceeded declared byteLength.")
        self._chunk_buf.extend(decoded)
        self._chunk_next_index += 1
        if self._chunk_next_index < self._chunk_count:
            return None
        payload = bytes(self._chunk_buf)
        expected = self._chunk_expected_bytes
        self.reset_chunks()
        if len(payload) != expected:
            raise OmpProtocolError("OMP RPC reassembled chunk length did not match byteLength.")
        try:
            assembled = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise OmpProtocolError("OMP RPC reassembled chunk payload was not valid UTF-8 JSON.") from None
        if not isinstance(assembled, dict):
            raise OmpProtocolError("OMP RPC reassembled payload must be a JSON object.")
        return assembled


class SubprocessOmpTransport:
    """Real subprocess transport with Windows Job object / POSIX process-group teardown."""

    def __init__(self, command: list[str], *, env: dict[str, str], cwd: Path) -> None:
        self._command = list(command)
        self._env = dict(env)
        self._cwd = Path(cwd)
        self._proc: asyncio.subprocess.Process | None = None
        self._job: _WindowsJob | None = None
        self._stderr_buf = bytearray()
        self._stderr_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._cwd.mkdir(parents=True, exist_ok=True)
        job = _WindowsJob() if os.name == "nt" else None
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "env": self._env,
            "cwd": str(self._cwd),
            "limit": DEFAULT_MAX_FRAME_BYTES * 2,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            proc = await asyncio.create_subprocess_exec(*self._command, **kwargs)
        except OSError as exc:
            if job is not None:
                job.close()
            raise OmpRpcError(f"Could not start OMP process: {exc}") from None
        if job is not None:
            try:
                job.assign(proc.pid)
            except OSError:
                job.close()
                job = None
        self._proc = proc
        self._job = job
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        try:
            while True:
                chunk = await self._proc.stderr.read(8192)
                if not chunk:
                    break
                if len(self._stderr_buf) < 32_768:
                    self._stderr_buf.extend(chunk[: 32_768 - len(self._stderr_buf)])
        except asyncio.CancelledError:
            pass

    async def write_line(self, line: bytes) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise OmpRpcError("OMP RPC stdin is closed.")
        try:
            self._proc.stdin.write(line)
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError):
            raise OmpRpcError("OMP RPC process disconnected while sending a command.") from None

    async def read_line(self) -> bytes:
        if self._proc is None or self._proc.stdout is None:
            return b""
        try:
            return await self._proc.stdout.readline()
        except ValueError:
            raise OmpProtocolError("OMP RPC line exceeded buffer limit.") from None

    async def close_stdin(self) -> None:
        if self._proc is not None and self._proc.stdin is not None:
            try:
                self._proc.stdin.close()
            except OSError:
                pass

    async def terminate(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if self._job is not None and self._job.assigned:
                self._job.terminate()
            elif sys.platform != "win32" and proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif proc.returncode is None:
                proc.kill()
        except OSError:
            pass

    async def wait(self) -> int:
        proc = self._proc
        if proc is None:
            return 0
        try:
            code = await proc.wait()
        finally:
            if self._stderr_task is not None:
                self._stderr_task.cancel()
                try:
                    await self._stderr_task
                except asyncio.CancelledError:
                    pass
                self._stderr_task = None
            if self._job is not None:
                self._job.close()
                self._job = None
        return code

    def read_stderr_tail(self) -> str:
        return self._stderr_buf.decode("utf-8", errors="replace").strip()


EventHandler = Callable[[dict[str, Any]], Awaitable[None] | None]
HostToolHandler = Callable[[str, str, dict[str, Any]], Awaitable[HostToolResult]]
UIRequestHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


class OmpRpcClient:
    """Async Protocol v2 RPC client managing one live OMP session process."""

    def __init__(
        self,
        transport: OmpTransport,
        *,
        on_event: EventHandler | None = None,
        on_host_tool: HostToolHandler | None = None,
        on_ui_request: UIRequestHandler | None = None,
        ready_timeout: float = 15.0,
    ) -> None:
        self._transport = transport
        self._on_event = on_event
        self._on_host_tool = on_host_tool
        self._on_ui_request = on_ui_request
        self._ready_timeout = ready_timeout
        self._decoder = RpcFrameDecoder()
        self._write_lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None
        self._ready_event = asyncio.Event()
        self._ready_info = ReadyInfo()
        self._protocol_version = 1
        self._pending_responses: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._pending_prompts: dict[str, asyncio.Future[PromptOutcome]] = {}
        self._host_tool_tasks: dict[str, asyncio.Task[None]] = {}
        self._ui_tasks: dict[str, asyncio.Task[None]] = {}
        self._settled_event = asyncio.Event()
        self._settled_event.set()
        self._closed = False
        self._error: OmpRpcError | None = None
        self._available_commands: list[dict[str, Any]] = []
        self._req_seq = 0

    @property
    def ready_info(self) -> ReadyInfo:
        return self._ready_info

    @property
    def protocol_version(self) -> int:
        return self._protocol_version

    @property
    def is_settled(self) -> bool:
        return self._settled_event.is_set()

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def available_commands(self) -> list[dict[str, Any]]:
        return list(self._available_commands)

    def set_handlers(
        self,
        *,
        on_event: EventHandler | None = None,
        on_host_tool: HostToolHandler | None = None,
        on_ui_request: UIRequestHandler | None = None,
    ) -> None:
        self._on_event = on_event
        self._on_host_tool = on_host_tool
        self._on_ui_request = on_ui_request

    async def start(self) -> ReadyInfo:
        await self._transport.start()
        self._reader_task = asyncio.create_task(self._read_loop())
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=self._ready_timeout)
        except TimeoutError:
            await self.close(force=True)
            raise OmpRpcError("Timed out waiting for OMP RPC ready frame.") from None
        if self._error is not None:
            err = self._error
            await self.close(force=True)
            raise err
        if 2 in self._ready_info.supported_versions:
            try:
                data = await self.request("negotiate_protocol", protocolVersion=2)
                if isinstance(data, dict) and data.get("protocolVersion") == 2:
                    self._protocol_version = 2
            except OmpRpcError:
                self._protocol_version = 1
        try:
            await self.request("set_event_filter", events=None, messageUpdates="delta")
        except OmpRpcError:
            pass
        return self._ready_info

    def _next_id(self, prefix: str = "dp") -> str:
        self._req_seq += 1
        return f"{prefix}-{self._req_seq}-{uuid4().hex[:8]}"

    async def _send_raw(self, payload: dict[str, Any]) -> None:
        if self._closed:
            raise OmpRpcError("OMP RPC client is closed.")
        encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > self._ready_info.max_frame_bytes:
            raise OmpProtocolError("Outbound OMP RPC command exceeded frame size limit.")
        async with self._write_lock:
            await self._transport.write_line(encoded)

    async def request(self, command: str, *, timeout: float = 120.0, **params: Any) -> Any:
        req_id = self._next_id("cmd")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_responses[req_id] = fut
        try:
            await self._send_raw({"id": req_id, "type": command, **params})
            response = await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError:
            self._pending_responses.pop(req_id, None)
            raise OmpRpcError(f"OMP command '{command}' timed out.", command=command) from None
        except BaseException:
            self._pending_responses.pop(req_id, None)
            raise
        if not response.get("success", False):
            raise OmpRpcError(
                str(response.get("error") or f"OMP command '{command}' failed."),
                code=str(response.get("code") or ""),
                command=command,
            )
        return response.get("data")

    async def set_host_tools(self, tools: list[HostToolSpec]) -> list[str]:
        data = await self.request("set_host_tools", tools=[t.to_wire() for t in tools])
        if isinstance(data, dict) and isinstance(data.get("toolNames"), list):
            return [str(name) for name in data["toolNames"]]
        return []

    async def get_state(self) -> dict[str, Any]:
        data = await self.request("get_state")
        return data if isinstance(data, dict) else {}

    async def get_session_stats(self) -> dict[str, Any]:
        data = await self.request("get_session_stats")
        return data if isinstance(data, dict) else {}

    async def get_available_commands(self) -> list[dict[str, Any]]:
        data = await self.request("get_available_commands")
        if isinstance(data, dict) and isinstance(data.get("commands"), list):
            self._available_commands = list(data["commands"])
        return list(self._available_commands)

    async def get_available_thinking_levels(self) -> list[str]:
        data = await self.request("get_available_thinking_levels")
        if isinstance(data, dict) and isinstance(data.get("levels"), list):
            return [str(v) for v in data["levels"]]
        return []

    async def get_available_models(self) -> list[dict[str, Any]]:
        data = await self.request("get_available_models")
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            return list(data["models"])
        return []

    async def get_model_picker(self, query: str = "", limit: int = 50) -> dict[str, Any]:
        data = await self.request("get_model_picker", query=query, limit=limit)
        return data if isinstance(data, dict) else {"rows": [], "recent": 0, "total": 0}

    async def set_model(
        self, provider: str, model_id: str, *, thinking_level: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"provider": provider, "modelId": model_id}
        if thinking_level:
            params["thinkingLevel"] = thinking_level
        data = await self.request("set_model", **params)
        return data if isinstance(data, dict) else {}

    async def set_thinking_level(self, level: str) -> None:
        await self.request("set_thinking_level", level=level)

    async def set_auto_retry(self, enabled: bool) -> None:
        await self.request("set_auto_retry", enabled=enabled)

    async def set_auto_compaction(self, enabled: bool) -> None:
        await self.request("set_auto_compaction", enabled=enabled)

    async def compact(self, custom_instructions: str | None = None) -> Any:
        params: dict[str, Any] = {}
        if custom_instructions:
            params["customInstructions"] = custom_instructions
        return await self.request("compact", timeout=600.0, **params)

    async def open_session(
        self,
        *,
        session_dir: str | None = None,
        session_id: str | None = None,
        provider: str | None = None,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.is_settled:
            raise OmpRpcError("Cannot switch sessions while an OMP worker is busy.", code="session_busy")
        params: dict[str, Any] = {}
        if session_dir:
            params["sessionDir"] = session_dir
        if session_id:
            params["sessionId"] = canonical_omp_session_id(session_id)
        if provider and model_id:
            params["provider"] = provider
            params["modelId"] = model_id
        data = await self.request("open_session", **params)
        return data if isinstance(data, dict) else {}

    async def clear_context(self) -> dict[str, Any]:
        data = await self.request("clear_context")
        return data if isinstance(data, dict) else {}

    async def abort(self) -> None:
        await self.request("abort", timeout=15.0)

    async def steer(self, message: str) -> None:
        await self.request("steer", message=message)

    async def follow_up(self, message: str) -> None:
        await self.request("follow_up", message=message)

    async def prompt(
        self,
        message: str,
        *,
        abort_existing: bool = False,
        streaming_behavior: str | None = None,
    ) -> asyncio.Future[PromptOutcome]:
        """Dispatch a prompt (or abort_and_prompt) and return its PromptOutcome future."""
        req_id = self._next_id("prompt")
        loop = asyncio.get_running_loop()
        resp_fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        outcome_fut: asyncio.Future[PromptOutcome] = loop.create_future()
        self._pending_responses[req_id] = resp_fut
        self._pending_prompts[req_id] = outcome_fut
        self._settled_event.clear()
        command = "abort_and_prompt" if abort_existing else "prompt"
        payload: dict[str, Any] = {"id": req_id, "type": command, "message": message}
        if streaming_behavior and not abort_existing:
            payload["streamingBehavior"] = streaming_behavior
        try:
            await self._send_raw(payload)
            response = await asyncio.wait_for(resp_fut, timeout=120.0)
        except BaseException as exc:
            self._pending_responses.pop(req_id, None)
            self._pending_prompts.pop(req_id, None)
            if not outcome_fut.done():
                outcome_fut.cancel()
            if isinstance(exc, TimeoutError):
                raise OmpRpcError(f"OMP '{command}' admission timed out.", command=command) from None
            raise
        if not response.get("success", False):
            self._pending_prompts.pop(req_id, None)
            err = OmpRpcError(
                str(response.get("error") or f"OMP '{command}' rejected."),
                code=str(response.get("code") or ""),
                command=command,
            )
            if not outcome_fut.done():
                outcome_fut.set_exception(err)
            raise err
        data = response.get("data")
        if isinstance(data, dict) and data.get("agentInvoked") is False:
            self._pending_prompts.pop(req_id, None)
            if not outcome_fut.done():
                outcome_fut.set_result(
                    PromptOutcome(id=req_id, agent_invoked=False, status="completed", session_settled=True)
                )
            self._settled_event.set()
        return outcome_fut

    async def wait_settled(self, timeout: float | None = None) -> None:
        if timeout is None:
            await self._settled_event.wait()
        else:
            await asyncio.wait_for(self._settled_event.wait(), timeout=timeout)

    async def send_host_tool_update(self, request_id: str, text: str) -> None:
        if self._closed:
            return
        try:
            await self._send_raw({
                "type": "host_tool_update",
                "id": request_id,
                "partialResult": {"content": [{"type": "text", "text": text}]},
            })
        except OmpRpcError:
            pass

    async def send_ui_response(self, request_id: str, response: dict[str, Any]) -> None:
        if self._closed:
            return
        payload = {"type": "extension_ui_response", "id": request_id, **response}
        try:
            await self._send_raw(payload)
        except OmpRpcError:
            pass

    async def close(self, *, force: bool = False, drain_timeout: float = 5.0) -> None:
        if self._closed and not force:
            return
        self._closed = True
        for task in list(self._host_tool_tasks.values()):
            task.cancel()
        for task in list(self._ui_tasks.values()):
            task.cancel()
        self._host_tool_tasks.clear()
        self._ui_tasks.clear()
        if force:
            await self._transport.terminate()
        else:
            await self._transport.close_stdin()
        # Keep draining stdout through shutdown (docs/rpc.md).
        if self._reader_task is not None:
            try:
                await asyncio.wait_for(self._reader_task, timeout=drain_timeout)
            except (TimeoutError, asyncio.CancelledError):
                await self._transport.terminate()
                self._reader_task.cancel()
                try:
                    await self._reader_task
                except asyncio.CancelledError:
                    pass
            self._reader_task = None
        try:
            await asyncio.wait_for(self._transport.wait(), timeout=3.0)
        except TimeoutError:
            await self._transport.terminate()
            try:
                await asyncio.wait_for(self._transport.wait(), timeout=2.0)
            except TimeoutError:
                pass
        self._fail_pending(OmpRpcError("OMP RPC session closed."))

    def _fail_pending(self, exc: OmpRpcError) -> None:
        for fut in list(self._pending_responses.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_responses.clear()
        for fut in list(self._pending_prompts.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_prompts.clear()
        self._settled_event.set()
        if not self._ready_event.is_set():
            self._error = exc
            self._ready_event.set()

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._transport.read_line()
                if not raw:
                    break
                try:
                    frame = self._decoder.feed_line(raw)
                except OmpProtocolError as exc:
                    await self._emit_event({"type": "rpc_protocol_error", "error": str(exc)})
                    continue
                if frame is None:
                    continue
                await self._dispatch_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = OmpRpcError(f"OMP RPC reader failed: {type(exc).__name__}")
        finally:
            self._fail_pending(self._error or OmpRpcError("OMP RPC process exited unexpectedly."))

    async def _dispatch_frame(self, frame: dict[str, Any]) -> None:
        ftype = frame.get("type")
        if ftype == "ready":
            supported = frame.get("supportedProtocolVersions")
            versions = (
                tuple(v for v in supported if type(v) is int)
                if isinstance(supported, list) and supported
                else (int(frame.get("protocolVersion", 1)),)
            )
            max_frame = frame.get("maxFrameBytes")
            max_reassembled = frame.get("maxReassembledFrameBytes")
            self._ready_info = ReadyInfo(
                protocol_version=int(frame.get("protocolVersion", 1)),
                supported_versions=versions,
                max_frame_bytes=max_frame if type(max_frame) is int and max_frame > 0 else DEFAULT_MAX_FRAME_BYTES,
                max_reassembled_bytes=(
                    max_reassembled
                    if type(max_reassembled) is int and max_reassembled > 0
                    else DEFAULT_MAX_REASSEMBLED_BYTES
                ),
                supports_bash_exclude=bool(frame.get("supportsBashExcludeFromContext", False)),
            )
            self._decoder.max_frame_bytes = self._ready_info.max_frame_bytes
            self._decoder.max_reassembled_bytes = self._ready_info.max_reassembled_bytes
            self._ready_event.set()
            return

        if ftype == "response":
            req_id = frame.get("id")
            if isinstance(req_id, str) and (fut := self._pending_responses.pop(req_id, None)) is not None:
                if not fut.done():
                    fut.set_result(frame)
                return
            await self._emit_event(frame)
            return

        if ftype == "prompt_result":
            req_id = str(frame.get("id") or "")
            raw_err = frame.get("error")
            err_obj: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {}
            settled = bool(frame.get("sessionSettled", False))
            outcome = PromptOutcome(
                id=req_id,
                agent_invoked=bool(frame.get("agentInvoked", True)),
                status=str(frame.get("status") or "completed"),
                session_settled=settled,
                error_message=str(err_obj.get("message") or ""),
                error_code=str(err_obj.get("code") or ""),
                retryable=bool(err_obj.get("retryable", False)),
            )
            if settled:
                self._settled_event.set()
            else:
                self._settled_event.clear()
            if (fut := self._pending_prompts.pop(req_id, None)) is not None and not fut.done():
                fut.set_result(outcome)
            await self._emit_event(frame)
            return

        if ftype == "session_settled":
            self._settled_event.set()
            await self._emit_event(frame)
            return

        if ftype == "agent_start":
            self._settled_event.clear()
            await self._emit_event(frame)
            return

        if ftype == "available_commands_update":
            cmds = frame.get("commands")
            if isinstance(cmds, list):
                self._available_commands = list(cmds)
            await self._emit_event(frame)
            return

        if ftype == "host_tool_call":
            req_id = str(frame.get("id") or "")
            tool_name = str(frame.get("toolName") or "")
            raw_args = frame.get("arguments")
            arguments = raw_args if isinstance(raw_args, dict) else {}
            if req_id:
                task = asyncio.create_task(self._run_host_tool(req_id, tool_name, arguments))
                self._host_tool_tasks[req_id] = task
            return

        if ftype == "host_tool_cancel":
            target_id = str(frame.get("targetId") or "")
            if (task := self._host_tool_tasks.pop(target_id, None)) is not None:
                task.cancel()
            return

        if ftype == "extension_ui_request":
            method = str(frame.get("method") or "")
            if method == "cancel":
                target_id = str(frame.get("targetId") or "")
                if (task := self._ui_tasks.pop(target_id, None)) is not None:
                    task.cancel()
                await self._emit_event(frame)
                return
            if method in {"notify", "setStatus", "setWidget", "setTitle", "set_editor_text"}:
                await self._emit_event(frame)
                return
            req_id = str(frame.get("id") or "")
            if req_id:
                task = asyncio.create_task(self._run_ui_request(req_id, frame))
                self._ui_tasks[req_id] = task
                return
            await self._emit_event(frame)
            return

        await self._emit_event(frame)

    async def _run_host_tool(self, req_id: str, tool_name: str, arguments: dict[str, Any]) -> None:
        try:
            if self._on_host_tool is None:
                result = HostToolResult(f"Host tool '{tool_name}' is not available.", is_error=True)
            else:
                result = await self._on_host_tool(req_id, tool_name, arguments)
            if not self._closed:
                await self._send_raw(result.to_wire(req_id))
        except asyncio.CancelledError:
            if not self._closed:
                try:
                    await self._send_raw(HostToolResult("Host tool cancelled.", is_error=True).to_wire(req_id))
                except OmpRpcError:
                    pass
        except Exception as exc:
            if not self._closed:
                try:
                    await self._send_raw(
                        HostToolResult(f"Host tool '{tool_name}' failed: {type(exc).__name__}.", is_error=True).to_wire(req_id)
                    )
                except OmpRpcError:
                    pass
        finally:
            self._host_tool_tasks.pop(req_id, None)

    async def _run_ui_request(self, req_id: str, frame: dict[str, Any]) -> None:
        try:
            if self._on_ui_request is None:
                reply: dict[str, Any] = {"cancelled": True}
            else:
                answer = await self._on_ui_request(frame)
                reply = answer if isinstance(answer, dict) else {"cancelled": True}
            await self.send_ui_response(req_id, reply)
        except asyncio.CancelledError:
            await self.send_ui_response(req_id, {"cancelled": True})
        except Exception:
            await self.send_ui_response(req_id, {"cancelled": True})
        finally:
            self._ui_tasks.pop(req_id, None)

    async def _emit_event(self, frame: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            res = self._on_event(frame)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            pass
