"""Mouse reporting, editor selection and explorer hit testing on macOS and Linux."""
from __future__ import annotations

import asyncio
import os
import signal
import sys
from contextlib import ExitStack
from io import StringIO

import pytest
from textual import events
from textual.widgets import Input, TabbedContent, Tree

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session


@pytest.mark.skipif(os.name != "posix", reason="Exercises Textual's macOS/Linux terminal driver")
@pytest.mark.parametrize("program", ["ghostty", "WezTerm"])
def test_terminal_clicks_select_text_and_navigate_explorer(parquet_source, monkeypatch, program):
    monkeypatch.setenv("TERM_PROGRAM", program)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("GHOSTTY_RESOURCES_DIR", raising=False)
    monkeypatch.setenv("COLUMNS", "110")
    monkeypatch.setenv("LINES", "35")
    read_fd, write_fd = os.pipe()
    with ExitStack() as stack:
        stdin = stack.enter_context(os.fdopen(read_fd))
        terminal = stack.enter_context(os.fdopen(write_fd, "wb", buffering=0))

        written: list[str] = []

        class TerminalOutput(StringIO):
            shift_capture = False

            def write(self, data):
                written.append(data)
                # This terminal advertises in-band resizing but delivers cell mouse
                # coordinates. Enabling 2048 produces an immediate pixel-size report.
                if program == "ghostty" and "\x1b[?2048$p" in data:
                    terminal.write(b"\x1b[?2048;2$y")
                if program == "ghostty" and "\x1b[?2048h" in data:
                    terminal.write(b"\x1b[48;35;110;1120;1760t")
                if "\x1b[>1s" in data:
                    self.shift_capture = True
                if "\x1b[>0s" in data:
                    self.shift_capture = False
                return len(data)

        monkeypatch.setattr(sys, "__stdin__", stdin)
        console = TerminalOutput()
        monkeypatch.setattr(sys, "__stderr__", console)
        for sig in (signal.SIGTSTP, signal.SIGCONT, signal.SIGWINCH):
            stack.callback(signal.signal, sig, signal.getsignal(sig))

        async def exercise():
            app = DataPugApp(Session({parquet_source.id: parquet_source}))
            clicked = asyncio.Event()

            def observe(message):
                if isinstance(message, events.MouseUp) and not message.is_forwarded:
                    clicked.set()

            # Mount at the size the Linux driver will report, not the compact 80x24 default.
            async with app.run_test(headless=False, size=(110, 35), message_hook=observe) as pilot:
                async def click(widget, point=None, *, modifiers=0):
                    x, y = map(int, point if point is not None else widget.region.center)
                    assert app.get_widget_at(x, y)[0] is widget
                    clicked.clear()
                    report = f"\x1b[<{modifiers};{x+1};{y+1}"
                    terminal.write(f"{report}M{report}m".encode())
                    await asyncio.wait_for(clicked.wait(), timeout=3)
                    await pilot.pause()

                editor = app.editor
                editor.load_text("-- start\nSELECT id\nFROM data;")
                editor.move_cursor((1, 7))
                await pilot.press("ctrl+space")
                assert app.palette.suggestions_visible
                x = editor.content_region.x + editor.gutter_width
                y = editor.content_region.y
                await click(editor, (x + 3, y))
                assert not app.palette.is_open
                if program == "ghostty":
                    # With default capture settings, Ghostty would keep Shift+click
                    # for itself unless the application first requested it.
                    assert console.shift_capture
                await click(editor, (x + 4, y + 2), modifiers=4)  # Shift
                assert editor.selected_text == "start\nSELECT id\nFROM"
                selection = editor.get_component_rich_style("text-area--selection")
                assert any(seg.text == "SELECT" and seg.style and seg.style.bgcolor == selection.bgcolor
                           for seg in editor.render_line(1))
                await click(editor, (x + 4, y + 2))
                await click(editor, (x + 3, y), modifiers=8)  # Option/Alt
                assert editor.selected_text == "start\nSELECT id\nFROM"
                await pilot.press("ctrl+c")
                assert app.clipboard == editor.selected_text

                await pilot.press("ctrl+f")
                field = app.query_one("#find-query", Input)
                field.value = "alpha beta"
                await pilot.pause()
                x, y = field.content_region.offset
                await click(field, (x + 6, y))
                await click(field, (x + 10, y), modifiers=8)
                assert field.selected_text == "beta"
                await pilot.press("escape")
                editor.load_text("")
                await pilot.pause()

                tabs = app.query_one("#explorer-tabs", TabbedContent)
                await click(tabs.get_tab("tab-pages"))
                assert tabs.active == "tab-pages"
                await click(tabs.get_tab("tab-schema"))
                tree = app.query_one("#schema-tree", Tree)
                table = tree.root.children[0]
                await click(tree, (tree.content_region.x + 8, tree.content_region.y + table.line))
                assert tree.has_focus and table.is_expanded
                await pilot.press("down")
                assert tree.cursor_node is table.children[0]

                await click(app.query_one("#explorer-close"))
                assert not app.query_one("#explorer-slot").display and app.editor.has_focus
                await pilot.press(*r"\schema", app.session.completion_keys["completion_accept"])
                assert app.query_one("#explorer-slot").display
            assert not console.shift_capture

        asyncio.run(exercise())
        output = "".join(written)
        assert "\x1b[>1s" in output and "\x1b[>0s" in output


@pytest.mark.skipif(os.name != "posix", reason="POSIX terminal driver")
def test_posix_driver_requests_and_resets_shift_escape(monkeypatch):
    from textual.app import App

    from datapug.tui.ghostty import DataPugPosixDriver

    for var in ("TERM_PROGRAM", "GHOSTTY_RESOURCES_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert DataPugApp(Session()).get_driver_class() is DataPugPosixDriver

    async def exercise():
        written: list[str] = []
        driver = DataPugPosixDriver(App(), mouse=True)
        driver.write = written.append  # type: ignore[method-assign]
        driver.flush = lambda: None  # type: ignore[method-assign]
        driver._enable_mouse_support()
        assert "\x1b[>1s" in "".join(written)
        written.clear()
        driver._disable_mouse_support()
        assert "\x1b[>0s" in "".join(written)

    asyncio.run(exercise())
