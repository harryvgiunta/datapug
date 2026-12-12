"""Tier 2 container-backed AI execution sandbox and Tier 3 Trusted Host runner.

Tier 1 ('overlay') never executes shell commands and requires zero containers.
Tier 2 ('sandbox') runs isolated commands inside Docker or Podman over a synced
copy of the authorized WorkspaceOverlay with bounded CPU/RAM/PIDs/time and
default-deny networking, never silently falling back to host execution.
Tier 3 ('trusted_host') is an explicit per-workspace opt-in that runs host
commands with scrubbed provider credentials and OS process-tree teardown.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from typing import Any, Literal

from datapug.dbt_run import _WindowsJob
from .omp_rpc import _is_sensitive_env
from .overlay import OverlayError, WorkspaceOverlay

ExecutionMode = Literal["overlay", "sandbox", "trusted_host"]
EXECUTION_MODES: tuple[ExecutionMode, ...] = ("overlay", "sandbox", "trusted_host")

DEFAULT_SANDBOX_IMAGE = "python:3.13-slim"
DEFAULT_SANDBOX_CPUS = 4
DEFAULT_SANDBOX_MEMORY_MB = 4096
DEFAULT_SANDBOX_DISK_MB = 16384
DEFAULT_COMMAND_TIMEOUT = 600
MAX_OUTPUT_BYTES = 2_097_152


@dataclass(frozen=True)
class SandboxLimits:
    cpus: int = DEFAULT_SANDBOX_CPUS
    memory_mb: int = DEFAULT_SANDBOX_MEMORY_MB
    disk_mb: int = DEFAULT_SANDBOX_DISK_MB
    command_timeout: int = DEFAULT_COMMAND_TIMEOUT
    network_enabled: bool = False
    image: str = DEFAULT_SANDBOX_IMAGE


@dataclass(frozen=True)
class SandboxBackendInfo:
    available: bool
    backend: str = ""  # "docker" | "podman" | ""
    executable: str = ""
    version: str = ""
    error: str = ""

    @property
    def summary(self) -> str:
        if not self.available:
            return self.error or "No container runtime (Docker/Podman) detected"
        return f"{self.backend} {self.version}".strip()


@dataclass(frozen=True)
class CommandOutcome:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    truncated: bool = False
    changed_files: tuple[str, ...] = ()
    limiting_resource: str = ""


def detect_sandbox_backend(*, timeout: float = 4.0) -> SandboxBackendInfo:
    """Probe local Docker or Podman availability without starting daemons or containers."""
    for backend in ("docker", "podman"):
        exe = shutil.which(backend)
        if not exe:
            continue
        try:
            proc = subprocess.run(
                [exe, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            ver = (proc.stdout or "").strip().splitlines()[0] if (proc.stdout or "").strip() else ""
            return SandboxBackendInfo(available=True, backend=backend, executable=exe, version=ver)
    return SandboxBackendInfo(
        available=False,
        error="No running container backend (Docker/Podman) found. Tier 1 confined overlay remains available without Docker.",
    )


def _scrubbed_host_env(extra_secrets: tuple[str, ...] = ()) -> dict[str, str]:
    """Remove provider/DB/OMP/SSH secrets from Trusted Host subprocess environments."""
    secret_set = {s for s in extra_secrets if s}
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if _is_sensitive_env(k):
            continue
        if secret_set and any(s in v for s in secret_set):
            continue
        env[k] = v
    env["NO_COLOR"] = "1"
    env["CI"] = "1"
    return env


async def _run_bounded_process(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[int, str, str, bool, bool]:
    job = _WindowsJob() if os.name == "nt" else None
    kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "cwd": str(cwd),
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
    if job is not None:
        try:
            job.assign(proc.pid)
        except OSError:
            job.close()
            job = None

    out_buf = bytearray()
    err_buf = bytearray()
    truncated = False

    async def _drain(stream: asyncio.StreamReader | None, target: bytearray) -> None:
        nonlocal truncated
        if stream is None:
            return
        while True:
            chunk = await stream.read(8192)
            if not chunk:
                break
            remaining = MAX_OUTPUT_BYTES - len(target)
            if remaining > 0:
                target.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True

    def _kill_tree() -> None:
        try:
            if job is not None and job.assigned:
                job.terminate()
            elif sys.platform != "win32" and proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif proc.returncode is None:
                proc.kill()
        except OSError:
            pass

    timed_out = False
    t_out = asyncio.create_task(_drain(proc.stdout, out_buf))
    t_err = asyncio.create_task(_drain(proc.stderr, err_buf))
    try:
        try:
            await asyncio.wait_for(asyncio.gather(t_out, t_err, proc.wait()), timeout=timeout)
        except TimeoutError:
            timed_out = True
            _kill_tree()
            t_out.cancel()
            t_err.cancel()
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except TimeoutError:
                pass
    except asyncio.CancelledError:
        _kill_tree()
        t_out.cancel()
        t_err.cancel()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            pass
        raise
    finally:
        if job is not None:
            job.close()
    code = proc.returncode if proc.returncode is not None else -1
    return (
        code,
        out_buf.decode("utf-8", errors="replace"),
        err_buf.decode("utf-8", errors="replace"),
        timed_out,
        truncated,
    )


def build_container_run_args(
    backend: SandboxBackendInfo,
    *,
    staging_dir: Path,
    command: str,
    limits: SandboxLimits,
) -> list[str]:
    """Build hardened non-privileged container argv over staging_dir only (never real host repo)."""
    if not backend.available or not backend.executable:
        raise OverlayError(backend.error or "Container sandbox backend is unavailable.")
    args = [
        backend.executable,
        "run",
        "--rm",
        "--init",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        f"--cpus={max(1, min(limits.cpus, 16))}",
        f"--memory={max(256, min(limits.memory_mb, 32768))}m",
        "--pids-limit=256",
        "--read-only",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
        "--network", "bridge" if limits.network_enabled else "none",
        "-e", "CI=1",
        "-e", "NO_COLOR=1",
        "-e", "HOME=/tmp",
        "-v", f"{staging_dir.resolve()}:/workspace:rw",
        "-w", "/workspace",
        limits.image,
        "sh", "-c", command,
    ]
    return args


class SandboxRunner:
    """Executes Tier 2 container commands or Tier 3 trusted host commands cleanly."""

    def __init__(
        self,
        mode: ExecutionMode,
        overlay: WorkspaceOverlay,
        *,
        limits: SandboxLimits | None = None,
        backend: SandboxBackendInfo | None = None,
        scrub_secrets: tuple[str, ...] = (),
    ) -> None:
        self.mode: ExecutionMode = mode
        self.overlay = overlay
        self.limits = limits or SandboxLimits()
        self._backend = backend
        self._scrub_secrets = scrub_secrets
        self._staging_dir: Path | None = None

    @property
    def backend(self) -> SandboxBackendInfo:
        if self._backend is None:
            self._backend = detect_sandbox_backend()
        return self._backend

    def cleanup(self) -> None:
        if self._staging_dir is not None:
            shutil.rmtree(self._staging_dir, ignore_errors=True)
            self._staging_dir = None

    def recreate(self, *, force: bool = False) -> None:
        if not force and self.overlay.has_changes():
            raise OverlayError(
                "Unpublished overlay changes exist. Review/Apply or discard them before recreating the sandbox."
            )
        self.cleanup()

    async def run_command(self, command: str, *, timeout: int | None = None) -> CommandOutcome:
        if not isinstance(command, str) or not command.strip():
            raise OverlayError("Command must be nonempty.")
        if self.mode == "overlay":
            raise OverlayError(
                "Shell execution is disabled in Tier 1 (Confined overlay). "
                "Enable Container sandbox or Trusted host in Settings → Runtime & Sandbox, "
                "or use host file/SQL/dbt tools."
            )
        effective_timeout = max(1, min(int(timeout or self.limits.command_timeout), max(self.limits.command_timeout, 600)))
        if self.mode == "sandbox":
            if not self.backend.available:
                raise OverlayError(
                    "Tier 2 container sandbox is unavailable (no running Docker/Podman backend). "
                    "DataPug never silently falls back to host execution."
                )
            if self._staging_dir is None or not self._staging_dir.is_dir():
                self._staging_dir = Path(tempfile.mkdtemp(prefix="datapug-sandbox-"))
            baseline = set(self.overlay.sync_to_directory(self._staging_dir))
            argv = build_container_run_args(
                self.backend,
                staging_dir=self._staging_dir,
                command=command,
                limits=self.limits,
            )
            code, out, err, timed_out, truncated = await _run_bounded_process(
                argv, cwd=self._staging_dir, env=_scrubbed_host_env(self._scrub_secrets), timeout=effective_timeout
            )
            changed = tuple(self.overlay.ingest_from_directory(self._staging_dir, baseline))
            limiting = "command_timeout" if timed_out else ("memory" if code == 137 else "")
            return CommandOutcome(
                exit_code=code,
                stdout=out,
                stderr=err,
                timed_out=timed_out,
                truncated=truncated,
                changed_files=changed,
                limiting_resource=limiting,
            )

        # Tier 3: Trusted host — explicit opt-in, scrubbed provider secrets.
        cwd = self.overlay.project_root if (self.overlay.dbt_enabled and self.overlay.project_root) else Path.cwd()
        shell_argv = ["powershell", "-NoProfile", "-Command", command] if os.name == "nt" else ["sh", "-c", command]
        code, out, err, timed_out, truncated = await _run_bounded_process(
            shell_argv, cwd=cwd, env=_scrubbed_host_env(self._scrub_secrets), timeout=effective_timeout
        )
        limiting = "command_timeout" if timed_out else ""
        return CommandOutcome(
            exit_code=code,
            stdout=out,
            stderr=err,
            timed_out=timed_out,
            truncated=truncated,
            limiting_resource=limiting,
        )
