"""Exercise the laid-out activity faces without starting a query or waiting on a clock."""
from pathlib import Path

import pytest
from textual.app import App, ComposeResult
from textual.containers import Horizontal
from textual.widgets import Button, Static

from datapug.themes import CUSTOM_THEMES
from datapug.tui import query_activity
from datapug.tui.query_activity import ActivityOutput, OrbitMark, QueryRunButton, QueryStatus
from datapug.tui.query_toolbar import QueryToolbar, RunSplitButton
from tests.test_native_tui import async_test


class ActivityApp(App):
    CSS_PATH = Path(query_activity.__file__).with_name("app.tcss")

    def compose(self) -> ComposeResult:
        with QueryToolbar(id="query-toolbar"):
            with Horizontal(id="run-tools"):
                yield Button("+", id="toolbar-new-query", compact=True)
                split = RunSplitButton("Run choices")
                split.main.disabled = split.arrow.disabled = True
                yield split
        with Horizontal(id="output-controls", classes="pane-controls"):
            yield ActivityOutput("Output", classes="pane-title")
            yield Button("Close", id="output-close", classes="pane-close", compact=True)
        yield OrbitMark("▤", id="file-mark")
        yield QueryStatus("Ready", id="status", markup=False)


def line(widget):
    return widget.render_line(0).text.strip()


def cell_styles(widget):
    return [(segment.style.color, segment.style.bgcolor) if segment.style else None
            for segment in widget.render_line(0) for _ in segment.text]


@pytest.mark.parametrize("theme", CUSTOM_THEMES, ids=lambda theme: theme.name)
@async_test
async def test_activity_animates_only_its_cells_in_both_palettes(theme, monkeypatch):
    now = 100.5
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(query_activity, "monotonic", lambda: now)
    app = ActivityApp()
    app.register_theme(theme)
    app.theme = theme.name
    app.animation_level = "full"
    async with app.run_test(size=(85, 12)) as pilot:
        await pilot.pause()
        run, output, mark, status = [app.query_one(kind) for kind in
                                     (QueryRunButton, ActivityOutput, OrbitMark, QueryStatus)]
        mode = app.query_one("#run-arrow")
        close = app.query_one("#output-close")
        detail = "[bold]source[/bold] · F8 to cancel"
        status.update(detail)
        regions = (run.region, mode.region, output.region, close.region)
        for widget in (run, output, mark, status):
            widget.set_activity(100.0)
        await pilot.pause()

        orbit = line(mark)
        assert len(orbit) == 1 and 0x2800 <= ord(orbit) <= 0x28FF
        assert line(run) == f"{orbit} Busy" and str(run.label) == "Run" and run.disabled
        echo = line(output)
        assert echo.startswith("Output  ") and output.region.height == 1
        message = line(status)
        assert message == f"Running query 0:00 · {detail}"
        styles = cell_styles(status)
        now = 100.875
        for widget in (run, output, mark, status):
            widget.automatic_refresh()
        assert line(mark) != orbit and line(run) == f"{line(mark)} Busy"
        assert line(output).startswith("Output  ") and line(output) != echo
        assert line(status) == message
        new_styles = cell_styles(status)
        heading_end = len("Running query")
        assert new_styles[:heading_end] != styles[:heading_end]
        assert new_styles[heading_end:] == styles[heading_end:]
        assert (run.region, mode.region, output.region, close.region) == regions

        # Changing run mode or reporting a result during cleanup must not restore stale labels.
        run.label = "Connect to run"
        status.update("[green]done[/green]")
        for widget in (run, output, mark, status):
            widget.set_activity(None)
        await pilot.pause()
        assert [line(widget) for widget in (run, output, mark, status)] == [
            "Connect to run", "Output", "▤", "[green]done[/green]",
        ]
        assert run.disabled and all(w.auto_refresh is None for w in (run, output, mark, status))


@async_test
async def test_reduced_motion_keeps_elapsed_and_cancellation_literal(monkeypatch):
    now = 120.0
    monkeypatch.setattr(query_activity, "monotonic", lambda: now)
    app = ActivityApp()
    app.animation_level = "none"
    async with app.run_test(size=(76, 12)) as pilot:
        run, output, mark, status = [app.query_one(kind) for kind in
                                     (QueryRunButton, ActivityOutput, OrbitMark, QueryStatus)]
        for widget in (run, output, mark, status):
            widget.set_activity(1.0)
        assert "Busy" in line(run) and "Busy" in line(output)
        stills = [line(w) for w in (run, output, mark)]
        assert all(w.auto_refresh is None for w in (run, output, mark))
        assert status.auto_refresh == 1 and line(status) == "Running query 1:59 · Ready"

        now += 1
        status.automatic_refresh()
        assert line(status) == "Running query 2:00 · Ready"
        now = 6002.0
        status.update("waiting for [server]")
        status.set_activity(1.0, cancelling=True)
        assert line(status) == "Cancelling query 100:01 · waiting for [server]"
        assert [line(w) for w in (run, output, mark)] == stills
        status.display = False
        await pilot.pause()
        assert status.auto_refresh is None
        now += 60
        status.display = True
        await pilot.pause()
        assert status.auto_refresh == 1 and "101:01" in line(status)
        await status.remove()
        assert status.auto_refresh is None


@async_test
async def test_small_toolbar_keeps_busy_command_and_neighbor_in_place():
    app = ActivityApp()
    async with app.run_test(size=(27, 10)) as pilot:
        await pilot.pause()  # Let the toolbar apply its initial tiny/stacked layout.
        run = app.query_one(QueryRunButton)
        mode = app.query_one("#run-arrow")
        toolbar = app.query_one(QueryToolbar)
        idle = (run.region, mode.region)
        run.set_activity(0.0)
        await pilot.pause()
        assert "Busy" in line(run)
        assert (run.region, mode.region) == idle and run.region.right <= mode.region.x
        assert all(toolbar.region.contains_region(region) for region in idle)
