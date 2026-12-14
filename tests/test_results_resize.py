"""Query results window resizing across small datasets, compact viewports, and tight heights."""
from __future__ import annotations

import pytest
from textual import events
from textual.widgets import TabbedContent

from datapug.tui.app import DataPugApp
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.test_native_tui import _pointer_event, async_test


@pytest.mark.parametrize(
    "sql,expected_rows",
    [
        ("SELECT id FROM data WHERE false", 0),
        ("SELECT 1 AS id, 'tiny' AS label", 1),
        ("SELECT i AS id FROM range(2) t(i) ORDER BY i", 2),
        ("SELECT * FROM missing_relation_xyz", 0),
    ],
)
@async_test
async def test_small_data_results_window_resizes_by_grip_drag_and_keyboard(parquet_source, tmp_path, sql, expected_rows):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(130, 42)) as pilot:
        app.editor.load_text(sql)
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()

        table = app.query_one("#results-table", ResultsTable)
        assert len(table.raw_rows) == expected_rows
        output = app.query_one("#output-slot")
        handle = app.query_one("#editor-splitter")
        grip = app.query_one("#output-splitter-grip")
        assert grip.display and grip.region.width >= 3
        splitter_strip = app.screen._compositor.render_strips(app.screen.size)[grip.region.y].text
        assert "─" in splitter_strip[grip.region.x : grip.region.right]

        # Dragging directly on the horizontal splitter grip grows and shrinks the results window.
        start_out = output.region.height
        x, y = grip.region.x + 2, grip.region.y
        await pilot.mouse_down(offset=(x, y))
        await pilot.hover(offset=(x, y - 5))
        await pilot.mouse_up(offset=(x, y - 5))
        await pilot.pause()
        assert output.region.height == start_out + 5

        x, y = grip.region.x + 2, grip.region.y
        await pilot.mouse_down(offset=(x, y))
        await pilot.hover(offset=(x, y + 8))
        await pilot.mouse_up(offset=(x, y + 8))
        await pilot.pause()
        assert output.region.height == start_out - 3

        # Keyboard resizing works directly from the focused results grid, even with 0 or 1 rows.
        table.focus()
        await pilot.pause()
        before = output.region.height
        await pilot.press("alt+up")
        await pilot.pause()
        assert output.region.height == before + 1
        await pilot.press("alt+shift+up")
        await pilot.pause()
        assert output.region.height == before + 6
        await pilot.press("alt+down")
        await pilot.pause()
        assert output.region.height == before + 5
        await pilot.press("alt+shift+down")
        await pilot.pause()
        assert output.region.height == before
        assert handle.preferred_size == session.pane_sizes["editor"]


@async_test
async def test_terminal_batched_drag_keeps_release_and_selection(parquet_source, tmp_path):
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path))
    async with app.run_test(size=(135, 43)) as pilot:
        app.editor.load_text("SELECT id FROM data ORDER BY id")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        table = app.query_one(ResultsTable)
        table.focus()
        await pilot.press("shift+space", "shift+down")
        assert table.selected_rows == {0, 1}
        output = app.query_one("#output-slot")
        initial = output.region.height
        for selector, delta in (("#output-splitter-grip", -4), ("#output-controls .pane-title", 4)):
            x, y = app.query_one(selector).region.center
            # Unlike Pilot.mouse_down, terminal input need not yield between events.
            for kind, dy in ((events.MouseDown, 0), (events.MouseMove, delta), (events.MouseUp, delta)):
                app.post_message(kind(None, x, y + dy, 0, 0, 1, False, False, False))
            await pilot.pause()
            initial -= delta
            assert output.region.height == initial
            assert app.mouse_captured is None
            assert app.session.pane_sizes["editor"] == app.query_one("#editor-slot").region.height
        assert table.selected_rows == {0, 1}


@pytest.mark.parametrize("width", [80, 120])
@async_test
async def test_short_terminal_can_still_adjust_results(parquet_source, tmp_path, width):
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path))
    async with app.run_test(size=(width, 18)) as pilot:
        app.editor.load_text("SELECT 123 AS tiny")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        table = app.query_one(ResultsTable)
        table.focus()
        await pilot.pause()
        output = app.query_one("#output-slot")
        if not app.query_one("#editor-slot").display:
            await pilot.press("alt+down")
        await pilot.press("alt+shift+down")
        before = output.region.height
        await pilot.press("alt+up")
        assert output.region.height == before + 1
        assert app.editor.is_on_screen and "123" in app.export_screenshot(simplify=True)


@async_test
async def test_pinned_and_auxiliary_result_tabs_resize_with_small_data(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(130, 42)) as pilot:
        app.editor.load_text("SELECT 42 AS answer")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.click("#results-pin")
        await pilot.pause()

        tabs = app.query_one("#result-tabs", TabbedContent)
        output = app.query_one("#output-slot")
        pinned_table = tabs.get_pane(tabs.active).query_one(ResultsTable)
        pinned_table.focus()
        await pilot.pause()
        start = output.region.height
        await pilot.press("alt+shift+up")
        await pilot.pause()
        assert output.region.height == start + 5

        # Switching to SQL tab still keeps the resize handle and Alt+Up/Down functional.
        await pilot.click(tabs.get_tab("tab-sql"))
        await pilot.pause()
        app.query_one("#sql-text").focus()
        await pilot.press("alt+shift+down")
        await pilot.pause()
        assert output.region.height == start


@pytest.mark.parametrize("size", [(80, 24), (96, 27)])
@async_test
async def test_compact_maximized_results_drag_and_keyboard_reveal_editor(parquet_source, tmp_path, size):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=size) as pilot:
        app.editor.load_text("SELECT 1 AS id, 'compact_row' AS name")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()

        editor = app.query_one("#editor-slot")
        output = app.query_one("#output-slot")
        handle = app.query_one("#editor-splitter")
        table = app.query_one("#results-table", ResultsTable)
        assert not editor.display and output.display and table.has_focus
        maximized_height = output.region.height
        saved = dict(session.pane_sizes)

        # Pressing Escape mid-drag cancels and restores maximized output without saving.
        x, y = handle.region.x + 2, handle.region.y
        await _pointer_event(pilot, events.MouseDown, (x, y))
        await _pointer_event(pilot, events.MouseMove, (x, y + 10))
        await pilot.pause()
        assert editor.display and output.region.height < maximized_height
        await pilot.press("escape")
        await _pointer_event(pilot, events.MouseUp, (x, y + 10))
        await pilot.pause()
        assert not editor.display and output.region.height == maximized_height
        assert session.pane_sizes == saved

        # Completing a downward drag reveals the editor and resizes the results window.
        x, y = handle.region.x + 2, handle.region.y
        await _pointer_event(pilot, events.MouseDown, (x, y))
        await _pointer_event(pilot, events.MouseMove, (x, y + 9))
        await _pointer_event(pilot, events.MouseUp, (x, y + 9))
        await pilot.pause()
        assert editor.display and editor.region.height == 9
        assert output.region.height < maximized_height
        assert session.pane_sizes["editor"] == 9

        # Re-maximize via compact toggle, then use keyboard Alt+Down from the grid to split & shrink.
        app.workspace_layout.show_output()
        await pilot.pause()
        assert not editor.display and table.has_focus
        await pilot.press("alt+down")
        await pilot.pause()
        assert editor.display and output.region.height < maximized_height
        assert session.pane_sizes["editor"] == editor.region.height


@pytest.mark.parametrize("size", [(120, 33), (120, 24)])
@async_test
async def test_tight_results_window_keeps_header_and_small_data_visible(parquet_source, tmp_path, size):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=size) as pilot:
        app.editor.load_text("SELECT 'TINY_VAL' AS small_col")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()

        output = app.query_one("#output-slot")
        assert output.region.height <= 6 and output.has_class("tight-output")
        rendered = app.export_screenshot(simplify=True)
        assert "small_col" in rendered and "TINY_VAL" in rendered

        # Growing the results pane above 6 rows exits tight-output chrome cleanly.
        table = app.query_one("#results-table", ResultsTable)
        table.focus()
        await pilot.press("alt+shift+up")
        await pilot.pause()
        assert output.region.height >= 7 and not output.has_class("tight-output")
        rendered_expanded = app.export_screenshot(simplify=True)
        assert "small_col" in rendered_expanded and "TINY_VAL" in rendered_expanded


@async_test
async def test_dragging_small_result_to_minimum_height_preserves_visible_row(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        app.editor.load_text("SELECT 'ONE_ROW' AS only_col")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()

        output = app.query_one("#output-slot")
        grip = app.query_one("#output-splitter-grip")
        assert output.region.height > 6 and not output.has_class("tight-output")

        x, y = grip.region.x + 2, grip.region.y
        await pilot.mouse_down(offset=(x, y))
        await pilot.hover(offset=(x, 42))
        await pilot.mouse_up(offset=(x, 42))
        await pilot.pause()

        assert output.region.height == 5 and output.has_class("tight-output")
        rendered = app.export_screenshot(simplify=True)
        assert "only_col" in rendered and "ONE_ROW" in rendered


@async_test
async def test_lineage_in_graph_editor_stays_bounded_when_results_resized(tmp_path, parquet_source):
    from tests.test_dbt_analysis import feedback_ready
    from tests.test_dbt_workspace import open_home
    from tests.test_lineage_workspace import lineage_project

    root, _ = lineage_project(tmp_path)
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
    app = DataPugApp(session)
    async with app.run_test(size=(145, 48)) as pilot:
        await open_home(app, pilot, root)
        app.action_lineage_graph()
        await feedback_ready(app, pilot)
        model_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "stg_orders")
        app.lineage.edit_node(model_key)
        await pilot.pause()

        app.editor.load_text("SELECT 1 AS tiny_lineage_row")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()

        editor_slot = app.query_one("#editor-slot")
        floating = app.query_one("#editor-window")
        output = app.query_one("#output-slot")
        grip = app.query_one("#output-splitter-grip")
        assert floating.has_class("in-graph") and output.display

        start_out = output.region.height
        x, y = grip.region.x + 2, grip.region.y
        await pilot.mouse_down(offset=(x, y))
        await pilot.hover(offset=(x, y - 6))
        await pilot.mouse_up(offset=(x, y - 6))
        await pilot.pause()
        await pilot.pause()
        assert output.region.height == start_out + 6
        assert floating.region.bottom <= editor_slot.region.bottom


@async_test
async def test_results_resize_works_from_anywhere_and_stays_unstuck_in_tight_or_wide_layouts(parquet_source, tmp_path):
    """Guard against results ever getting stuck: works from editor/explorer/AI, wide sidebars, and short terminals."""
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    session.update_settings(panes={"schema": True, "ai": True})
    app = DataPugApp(session)
    async with app.run_test(size=(160, 44)) as pilot:
        app.editor.load_text("SELECT id, label FROM data ORDER BY id")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()

        output = app.query_one("#output-slot")
        grip = app.query_one("#output-splitter-grip")
        # Even with both Explorer and AI open on 160x44, drag grip stays wide and obvious (>= 8 cells).
        assert grip.display and grip.region.width >= 8

        # 1) Focused in SQL Editor -> Alt+Shift+Up/Down resizes results directly!
        app.editor.focus()
        await pilot.pause()
        h0 = output.region.height
        await pilot.press("alt+shift+up")
        await pilot.pause()
        assert output.region.height == h0 + 5
        await pilot.press("alt+shift+down")
        await pilot.pause()
        assert output.region.height == h0

        # 2) Focused in Explorer -> Alt+Up/Down resizes results directly!
        app.query_one("#schema-tree").focus()
        await pilot.pause()
        await pilot.press("alt+up")
        await pilot.pause()
        assert output.region.height == h0 + 1
        await pilot.press("alt+down")
        await pilot.pause()
        assert output.region.height == h0

        # 3) Short non-compact terminal (160x14) -> results still resize instead of freezing at min_size!
        await pilot.resize_terminal(160, 14)
        await pilot.pause()
        h_short = output.region.height
        app.editor.focus()
        await pilot.press("alt+shift+up")
        await pilot.pause()
        assert output.region.height > h_short

        # 4) Short compact terminal (80x17) with maximized output -> dragging/Alt+Down still reveals editor!
        app.set_pane("ai", False)
        await pilot.resize_terminal(80, 17)
        await pilot.pause()
        app.workspace_layout.show_output()
        await pilot.pause()
        assert not app.query_one("#editor-slot").display
        await pilot.press("alt+down")
        await pilot.pause()
        assert app.query_one("#editor-slot").display and output.display

