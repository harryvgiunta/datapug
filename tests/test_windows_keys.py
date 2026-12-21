"""Physical Windows console records must retain Enter modifiers through dispatch."""
from __future__ import annotations

import asyncio
import os
import threading
from types import SimpleNamespace

import pytest
from textual import events
from textual._xterm_parser import XTermParser
from textual.app import App

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows console records")


def record(char="\r", state=0, code=13, down=True):
    from textual.drivers import win32
    item = win32.INPUT_RECORD()
    item.EventType = 1
    key = item.Event.KeyEvent
    key.bKeyDown = down
    key.wVirtualKeyCode = code
    key.dwControlKeyState = state
    key.uChar.UnicodeChar = char
    return item


@pytest.mark.parametrize("state,expected", [(0,"enter"),(4,"ctrl+enter"),(8,"ctrl+enter"),
                                           (0x14,"ctrl+shift+enter"),(0x18,"ctrl+shift+enter"),
                                           (0x10,"shift+enter"),(0x48,"ctrl+enter")])
def test_console_monitor_retains_enter_modifiers(monkeypatch, state, expected):
    from datapug.tui import windows
    received = []
    stopped = threading.Event()
    item = record(state=state)

    def read_console(handle, buffer, maximum, count):
        buffer._obj[0] = item
        count._obj.value = 1
        stopped.set()
        return 1

    monkeypatch.setattr(windows.win32, "GetStdHandle", lambda _: 1)
    monkeypatch.setattr(windows.win32, "wait_for_handles", lambda *args: 1)
    monkeypatch.setattr(windows.win32, "KERNEL32", SimpleNamespace(ReadConsoleInputW=read_console))
    with asyncio.Runner() as runner:
        monitor = windows._EventMonitor(runner.get_loop(), App(), stopped, received.append)
        monitor.run()
    assert [event.key for event in received if isinstance(event, events.Key)] == [expected]


def test_console_keyup_paste_and_encoded_sequences_are_not_rewritten():
    from datapug.tui.windows import _key_text
    assert _key_text(record(state=8, down=False).Event.KeyEvent) == ""
    assert _key_text(record(char="\x1b",state=8).Event.KeyEvent) == "\x1b"
    assert _key_text(record(char="\r",code=0).Event.KeyEvent) == "\r"
    assert _key_text(record(char="x",code=88,state=8).Event.KeyEvent) == "x"
    parser = XTermParser()
    events_seen = list(parser.feed("\x1b[200~line\rnext\x1b[201~"))
    assert len(events_seen) == 1 and isinstance(events_seen[0], events.Paste)
    assert events_seen[0].text == "line\rnext"


def test_physical_ctrl_enter_on_focused_run_button_executes_query_not_button(tmp_path, parquet_source):
    from textual.widgets import Button

    from datapug.tui.app import DataPugApp
    from datapug.tui.session import Session
    from datapug.tui.windows import DataPugWindowsDriver, _key_text

    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path))
    button_runs = []
    original = app.action_run_selected

    def selected():
        button_runs.append(True)
        original()

    app.action_run_selected = selected

    async def scenario():
        async with app.run_test(size=(110,36)) as pilot:
            assert app.get_driver_class() is DataPugWindowsDriver
            app.editor.load_text("select 17 as physical_enter")
            await pilot.pause()
            app.query_one("#run-query", Button).focus()
            parser = XTermParser()
            for event in parser.feed(_key_text(record(state=8).Event.KeyEvent)):
                app.post_message(event)
            async with asyncio.timeout(5):
                while app._main_outcome is None:
                    await pilot.pause(.01)
            assert app._main_outcome.rows == [[17]] and not button_runs
            for event in parser.feed(_key_text(record(state=0x18).Event.KeyEvent)):
                app.post_message(event)
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert button_runs == [True] and len(app.session.history) == 2

    asyncio.run(scenario())


def test_windows_driver_requests_shift_escape_and_ignores_bare_modifier_keys():
    from datapug.tui.windows import DataPugWindowsDriver, _key_text

    # Bare physical modifier key-downs must not inject stray null bytes (Key('ctrl+@')).
    for vk in (0x10, 0x11, 0x12, 0xA0, 0xA1):
        assert _key_text(record(char="\x00", state=0x10, code=vk).Event.KeyEvent) == ""

    async def exercise():
        written: list[str] = []
        driver = DataPugWindowsDriver(App(), mouse=True)
        driver.write = written.append  # type: ignore[method-assign]
        driver.flush = lambda: None  # type: ignore[method-assign]
        driver._enable_mouse_support()
        assert "\x1b[>1s" in "".join(written)
        written.clear()
        driver._disable_mouse_support()
        assert "\x1b[>0s" in "".join(written)

    asyncio.run(exercise())
