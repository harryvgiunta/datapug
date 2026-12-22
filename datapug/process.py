"""Cross-platform subprocess lifecycle and executable verification primitives."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import signal
import sys
from typing import Any


def _environment_of(executable: Path) -> Path | None:
    parent = executable.parent
    for candidate in (parent, parent.parent):
        if (candidate / "pyvenv.cfg").is_file() or (candidate / "conda-meta").is_dir():
            return candidate
    return None


def is_native_executable(path: Path) -> bool:
    """True when ``path`` is a real executable binary (rejecting Windows batch shims)."""
    try:
        if not path.is_file():
            return False
        if os.name != "nt":
            return os.access(path, os.X_OK)
        if path.suffix.lower() != ".exe":
            return False  # In particular do not let CreateProcess run a batch shim.
        with path.open("rb") as handle:
            header = handle.read(64)
            if len(header) != 64 or header[:2] != b"MZ":
                return False
            handle.seek(int.from_bytes(header[60:64], "little"))
            pe = handle.read(24)
        return (len(pe) == 24 and pe[:4] == b"PE\0\0" and
                int.from_bytes(pe[22:24], "little") & 0x2002 == 0x0002)
    except OSError:
        return False


class _WindowsJob:
    """The parent owns this handle even if the child launcher has already exited."""

    api: Any
    handle: Any
    assigned: bool = False

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        import ctypes
        from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, args, result in (("CreateJobObjectW", (LPVOID, LPCWSTR), HANDLE),
                                   ("AssignProcessToJobObject", (HANDLE, HANDLE), BOOL),
                                   ("TerminateJobObject", (HANDLE, DWORD), BOOL)):
            func = getattr(self.api, name)
            func.argtypes, func.restype = args, result
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.assigned = False

    def assign(self, pid: int) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        import _winapi
        import ctypes

        handle = _winapi.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
        try:
            if not self.api.AssignProcessToJobObject(self.handle, handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self.assigned = True
        finally:
            _winapi.CloseHandle(handle)

    def terminate(self) -> None:
        if sys.platform != "win32":
            raise OSError("Windows Job Objects require Windows")
        import ctypes

        if not self.api.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        if sys.platform != "win32":
            return
        import _winapi

        _winapi.CloseHandle(self.handle)


# A new Windows process can spawn children before its parent assigns it to a
# job. Start only this isolated gate; release it after assignment succeeds.
_WINDOWS_GATE = ("import subprocess,sys; sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL) "
                 "if sys.stdin.buffer.read(1) == b'x' else 1)")


def _stop_process_tree(process: asyncio.subprocess.Process, job: _WindowsJob | None) -> None:
    try:
        if job is None:
            if sys.platform != "win32":
                os.killpg(process.pid, signal.SIGKILL)  # The group may outlive its leader.
            elif process.returncode is None:
                process.kill()
        elif job.assigned:
            job.terminate()
        elif process.returncode is None:
            process.kill()  # The gate has never been released.
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def _kill_and_reap(spawn: asyncio.Task[asyncio.subprocess.Process], job: _WindowsJob | None) -> None:
    try:
        process = await spawn
    except (OSError, ValueError, NotImplementedError):
        return  # Failed before a child existed.
    _stop_process_tree(process, job)
    try:
        if process.stdout:
            while await process.stdout.read(64 * 1024):
                pass  # Flush the pipe so wait() can complete after kill().
    finally:
        await process.wait()
