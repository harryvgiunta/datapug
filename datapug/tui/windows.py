"""Preserve modified Enter from Windows console records before Textual parsing."""
from __future__ import annotations

import asyncio
from ctypes import byref, wintypes
from collections.abc import Callable
from typing import IO, cast

from textual import constants
from textual._xterm_parser import XTermParser
from textual.drivers import win32
from textual.drivers._writer_thread import WriterThread
from textual.drivers.windows_driver import WindowsDriver
from textual.message import Message


_MODIFIER_VK_CODES = frozenset({0x10, 0x11, 0x12, 0x14, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5})


def _key_text(record) -> str:
    if not record.bKeyDown or record.dwControlKeyState and record.wVirtualKeyCode == 0:
        return ""
    char = record.uChar.UnicodeChar
    state = record.dwControlKeyState
    # Only physical Enter records: leave encoded VT sequences and paste untouched.
    if record.wVirtualKeyCode == 0x0D and char in {"\r", "\n", "\x00"}:
        shift = bool(state & 0x10)
        alt = bool(state & 0x03)
        ctrl = bool(state & 0x0C)
        if shift or alt or ctrl:
            return f"\x1b[13;{1 + shift + 2 * alt + 4 * ctrl}u"
    if char == "\x00" and record.wVirtualKeyCode in _MODIFIER_VK_CODES:
        return ""
    return char


class _EventMonitor(win32.EventMonitor):
    def run(self) -> None:
        # Textual 8.2's monitor feeds only UnicodeChar to XTermParser, losing
        # physical Ctrl/Shift+Enter. Keep its batching, parser and resize behavior.
        parser = XTermParser(debug=constants.DEBUG)
        count = wintypes.DWORD(0)
        handle = win32.GetStdHandle(win32.STD_INPUT_HANDLE)
        records = (win32.INPUT_RECORD * 1024)()
        emit = cast(Callable[[Message], None], self.process_event)
        while not self.exit_event.is_set():
            for event in parser.tick():
                emit(event)
            if win32.wait_for_handles([handle], 100) is None:
                continue
            win32.KERNEL32.ReadConsoleInputW(handle, byref(records), 1024, byref(count))
            keys = []
            size = None
            for index in range(count.value):
                record = records[index]
                if record.EventType == 0x0001:
                    text = _key_text(record.Event.KeyEvent)
                    if text:
                        keys.append(text)
                elif record.EventType == 0x0004:
                    dimensions = record.Event.WindowBufferSizeEvent.dwSize
                    size = dimensions.X, dimensions.Y
            if keys:
                text = "".join(keys).encode("utf-16", "surrogatepass").decode("utf-16")
                for event in parser.feed(text):
                    emit(event)
            if size is not None:
                self.on_size_change(*size)


class DataPugWindowsDriver(WindowsDriver):
    def _enable_mouse_support(self) -> None:
        super()._enable_mouse_support()
        if self._mouse:
            # Request xterm XTSHIFTESCAPE so compatible terminals pass Shift+Click through.
            self.write("\x1b[>1s")
            self.flush()

    def _disable_mouse_support(self) -> None:
        if self._mouse:
            self.write("\x1b[>0s")
        super()._disable_mouse_support()

    def start_application_mode(self) -> None:
        # Same lifecycle as WindowsDriver, with the modifier-preserving monitor.
        loop = asyncio.get_running_loop()
        self._restore_console = win32.enable_application_mode()
        self._writer_thread = WriterThread(cast(IO[str], self._file))
        self._writer_thread.start()
        self.write("\x1b[?1049h")
        self._enable_mouse_support()
        self.write("\x1b[?25l")
        self.write("\x1b[?1004h")
        self.write("\x1b[>1u")
        self.flush()
        self._enable_bracketed_paste()
        self._event_thread = _EventMonitor(loop, self._app, self.exit_event, self.process_message)
        self._event_thread.start()
