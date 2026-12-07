"""Keep the updater outside the terminal UI and its loaded native libraries."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from .upgrade_checkout import checkout_root


def _lock_path() -> Path | None:
    root = checkout_root()
    prefix = Path(sys.prefix)
    if root is None and not (prefix / 'uv-receipt.toml').is_file():
        return None
    # A checkout and its editable tool share source, even with different data homes.
    return (root or prefix) / '.datapug' / 'update.lock'


def _lease(path: Path, *, exclusive: bool):
    """Shared while editing, exclusive while installing; process exit releases it."""
    if os.name == 'nt':
        import _winapi
        import msvcrt
        # Readers share read access. A writer requests no sharing. OPEN_ALWAYS = 4.
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0 if exclusive else 1,
                                    0, 4, 0, 0)
        return os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY), 'rb')
    import fcntl
    stream = os.fdopen(os.open(path, os.O_CREAT | os.O_RDONLY, 0o600), 'rb')
    try:
        fcntl.flock(stream, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        raise
    return stream


def run_terminal(project: str | None, *, setup: bool) -> int:
    from .cli import _open_workspace

    lock = _lock_path()
    if lock is None:
        return _open_workspace(project, setup=setup, startup_updates=False)[0]
    try:
        lock.parent.mkdir(mode=0o700, exist_ok=True)
        session = _lease(lock, exclusive=False)
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 32 or exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            print('DataPug is being updated. Open it again when the update finishes.', file=sys.stderr)
            return 1
        # A read-only installation can still run the editor, but cannot safely auto-update.
        return _open_workspace(project, setup=setup, startup_updates=False)[0]

    with session:
        if setup:
            return _open_workspace(project, setup=True, startup_updates=False)[0]
        with TemporaryDirectory(prefix='datapug-session-') as directory:
            handoff = Path(directory) / 'update'
            args = [sys.executable, '-I', '-m', 'datapug._terminal', str(handoff)]
            if project is not None:
                args.append(project)
            try:
                status = subprocess.run(args).returncode
            except KeyboardInterrupt:
                return 130
            if status:
                return status if status > 0 else 128 - status
            try:
                with handoff.open('rb') as f:
                    ticket = f.read(65)
            except FileNotFoundError:
                return 0
    if re.fullmatch(rb'[0-9a-f]{64}', ticket) is None:
        return 0

    try:
        installer = _lease(lock, exclusive=True)
    except OSError:
        print('Automatic update deferred: could not get exclusive use of this installation.', file=sys.stderr)
        return 0
    with installer:
        import asyncio
        from .update_check import available_update
        if asyncio.run(available_update()) != ticket.decode('ascii'):
            print('Automatic update deferred: the detected update could not be confirmed.', file=sys.stderr)
            return 0
        from .upgrade import upgrade
        print('Installing the DataPug update...', flush=True)
        return upgrade()


if __name__ == '__main__':
    from .cli import _open_workspace

    handoff, *project_args = sys.argv[1:]
    status, ticket = _open_workspace(project_args[0] if project_args else None, setup=False, startup_updates=True)
    if not status and ticket is not None:
        with Path(handoff).open('x', encoding='ascii') as f:
            f.write(ticket)
    raise SystemExit(status)
