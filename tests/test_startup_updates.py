"""Interactive update notices, durable consent, and the foreground installer handoff."""
import asyncio
from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from datapug import _terminal, cli, update_check, upgrade
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session


TICKET = 'a' * 64


@pytest.mark.parametrize(('mode', 'at_exit', 'code', 'expected'), [
    ('notify', 'notify', 0, None), ('auto', 'auto', 0, TICKET),
    ('auto', 'off', 0, None), ('auto', 'auto', 1, None),
])
def test_background_check_preserves_draft_and_requires_clean_authorized_quit(tmp_path, monkeypatch, mode, at_exit, code, expected):
    started, finish = asyncio.Event(), asyncio.Event()

    async def probe():
        started.set()
        await finish.wait()
        return TICKET

    monkeypatch.setattr(update_check, 'available_update', probe)
    session = Session(data_dir=tmp_path)
    session.update_settings(update_mode=mode)
    app = DataPugApp(session, startup_updates=True)

    async def drive():
        async with app.run_test(size=(100, 36)) as pilot:
            await asyncio.wait_for(started.wait(), 3)
            await pilot.press('a', 'b')
            assert app.editor.text == 'ab'
            finish.set()
            async with asyncio.timeout(4):
                while not any(note.title == 'DataPug update available' for note in app._notifications):
                    await pilot.pause(0.02)
            assert app.editor.has_focus and app.update_on_exit() is None
            session.update_settings(update_mode=at_exit)
            app.exit(return_code=code)

    asyncio.run(drive())
    assert app.update_on_exit() == expected
    assert Session(data_dir=tmp_path).workspace['document'] == 'ab'


@pytest.mark.parametrize('launch', ['off', 'setup', 'embedded'])
def test_suppressed_launch_never_probes(tmp_path, monkeypatch, launch):
    checked = Event()
    monkeypatch.setattr(update_check, 'available_update', lambda: asyncio.sleep(0, result=checked.set() or TICKET))
    session = Session(data_dir=tmp_path)
    session.update_settings(update_mode='off' if launch == 'off' else 'auto')
    app = DataPugApp(session, startup_updates=launch != 'embedded', start_setup=launch == 'setup')

    async def drive():
        async with app.run_test(size=(100, 36)) as pilot:
            await pilot.pause()
            app.exit()

    asyncio.run(drive())
    assert not checked.is_set() and app.update_on_exit() is None


def test_quitting_before_probe_finishes_reaps_it_without_scheduling_install(tmp_path, monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def checking():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(update_check, 'available_update', checking)
    session = Session(data_dir=tmp_path)
    session.update_settings(update_mode='auto')
    app = DataPugApp(session, startup_updates=True)

    async def drive():
        async with app.run_test(size=(100, 36)):
            await asyncio.wait_for(started.wait(), 3)
            app.exit()
        assert stopped.is_set() and app.update_on_exit() is None

    asyncio.run(drive())


@pytest.mark.parametrize('outcome', ['other-session', 'changed-target', 'failed-editor', 'no-ticket', 'invalid-ticket', 'failed-install'])
def test_supervisor_defers_unsafe_install_and_propagates_real_failure(tmp_path, monkeypatch, outcome):
    lock = tmp_path / 'sessions' / 'update.lock'
    lock.parent.mkdir()
    monkeypatch.setattr(_terminal, '_lock_path', lambda: lock)
    attempts = []

    def editor(argv):
        # The launched workspace owns a reader lease, including during shutdown.
        with pytest.raises(OSError):
            _terminal._lease(lock, exclusive=True).close()
        if outcome != 'no-ticket':
            Path(argv[4]).write_text('bad' if outcome == 'invalid-ticket' else TICKET, encoding='ascii')
        return subprocess.CompletedProcess(argv, 2 if outcome == 'failed-editor' else 0)

    def install():
        with pytest.raises(OSError):
            _terminal._lease(lock, exclusive=False).close()
        attempts.append('install')
        return 17

    monkeypatch.setattr(subprocess, 'run', editor)
    monkeypatch.setattr(upgrade, 'upgrade', install)
    monkeypatch.setattr(update_check, 'available_update', lambda: asyncio.sleep(0, result='b' * 64 if outcome == 'changed-target' else TICKET))
    with (_terminal._lease(lock, exclusive=False) if outcome == 'other-session' else nullcontext()):
        status = _terminal.run_terminal(None, setup=False)
    assert status == {'failed-editor': 2, 'failed-install': 17}.get(outcome, 0)
    assert attempts == (['install'] if outcome == 'failed-install' else [])


def test_update_in_progress_does_not_start_workspace(tmp_path, monkeypatch):
    lock = tmp_path / 'update.lock'
    monkeypatch.setattr(_terminal, '_lock_path', lambda: lock)
    monkeypatch.setattr(cli, '_open_workspace', lambda *a, **kw: pytest.fail('opened during installation'))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('opened during installation'))
    with _terminal._lease(lock, exclusive=True):
        assert _terminal.run_terminal('.', setup=True) != 0


# Drive the same editor child as a real terminal, substituting only its terminal input
# and the remote answer. The subprocess must finish and the draft must be durable
# before the parent can acquire the installer lease.
_PILOT_CHILD = '''
import asyncio, runpy, sys
from datapug import update_check
from datapug.tui.app import DataPugApp
update_check.available_update = lambda: asyncio.sleep(0, result='a' * 64)
async def terminal_input(app):
    async with app.run_test(size=(100, 36)) as pilot:
        async with asyncio.timeout(4):
            while not app._update_ticket:
                await pilot.pause(0.02)
        await pilot.press('s', 'q', 'l')
        app.exit()
DataPugApp.run = lambda app: asyncio.run(terminal_input(app))
runpy.run_module('datapug._terminal', run_name='__main__')
'''


def test_saved_auto_choice_hands_off_after_real_editor_process_exits(tmp_path, monkeypatch):
    data = tmp_path / 'isolated state'
    monkeypatch.setenv('DATAPUG_DATA_DIR', str(data))
    Session(data_dir=data).update_settings(update_mode='auto')
    lock = tmp_path / 'sessions' / 'update.lock'
    monkeypatch.setattr(_terminal, '_lock_path', lambda: lock)
    system_run = subprocess.run

    def run(argv):
        return system_run([sys.executable, '-I', '-c', _PILOT_CHILD, *argv[4:]], cwd=tmp_path,
                          env=dict(os.environ), check=True, timeout=15)

    installed_for = []
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(update_check, 'available_update', lambda: asyncio.sleep(0, result=TICKET))
    monkeypatch.setattr(upgrade, 'upgrade', lambda: installed_for.append(Session(data_dir=data).workspace['document']) or 0)
    assert _terminal.run_terminal(None, setup=False) == 0
    assert installed_for == ['sql']
