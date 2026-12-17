"""Real result widgets, clipboard payloads and explicitly requested files."""

from __future__ import annotations

import asyncio
import csv
import io
from datetime import date
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from textual.app import App, ComposeResult
import duckdb
import pytest
from textual.widgets import Button, Input, Log, RadioButton, Select, Static

from datapug.tui.results import DEFAULT_COLUMN_CAP, ExportModal, ResultsTable
from datapug.tui.session import PREVIEW_ROW_CAP, RunOutcome, Session


def outcome() -> RunOutcome:
    return RunOutcome(
        ok=True,
        columns=['[label]\t"name"', "amount", "day"],
        dtypes=["string", "decimal", "date"],
        rows=[
            ['first\t"quoted"\nline', Decimal("1.20"), date(2026, 9, 24)],
            ["café,second", None, date(2026, 9, 25)],
            ["third", Decimal("3.40"), None],
            ["fourth", Decimal("4.50"), None],
        ],
        total=PREVIEW_ROW_CAP + 3,
    )


class ResultsApp(App):
    CSS = "ResultsTable { height: 1fr; }"

    def __init__(self, result: RunOutcome, session: Session | None) -> None:
        super().__init__()
        self.result = result
        self.session = session

    def compose(self) -> ComposeResult:
        yield ResultsTable(id="grid", session=self.session, zebra_stripes=True, cursor_type="cell")

    def on_mount(self) -> None:
        table = self.query_one(ResultsTable)
        table.show_result(self.result)
        table.focus()

    def on_results_table_selection_changed(self, event: ResultsTable.SelectionChanged) -> None:
        self.selection = event.control.selection_size, bool(event.control.selected_rows)


def run_grid(scenario, result: RunOutcome | None = None, *, session: Session | None = None) -> None:
    app = ResultsApp(result if result is not None else outcome(), session)

    async def drive():
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            await scenario(app, pilot, app.query_one(ResultsTable))

    asyncio.run(drive())


def serialized_rows(result: RunOutcome, indices) -> list[list[str]]:
    return [result.columns] + [
        ["" if value is None else str(value) for value in result.rows[index]]
        for index in indices
    ]


def read_csv(path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.reader(stream))


async def save(pilot, app, button="#export-save") -> None:
    # The click effect debounces repeated clicks. Disable the cosmetic animation
    # for this control; real click dispatch and the export worker still run.
    app.screen.query_one(button, Button).active_effect_duration = 0
    await pilot.click(button)
    await app.workers.wait_for_complete()
    await pilot.pause()


def test_range_and_disjoint_selection_copy_raw_tsv_and_highlight_full_rows():
    result = outcome()

    async def scenario(app, pilot, table):
        await pilot.press("shift+space", "shift+down", "shift+down")
        assert table.selected_rows == {0, 1, 2}
        await pilot.press("shift+up")
        assert table.selected_rows == {0, 1}
        await pilot.press("down", "down", "right", "space")
        assert (table.cursor_row, table.cursor_column) == (3, 1)
        assert table.selected_rows == {0, 1, 3}

        # Inspect the rendered surface, not just the selected set: the noncursor
        # row's text and trailing blank space both differ from an unselected row.
        selected_line = list(table.render_line(1))
        plain_line = list(table.render_line(3))
        assert selected_line[0].style.bgcolor != plain_line[0].style.bgcolor
        assert selected_line[-1].style.bgcolor != plain_line[-1].style.bgcolor
        for segment in selected_line:
            if "1.20" in segment.text or "2026-09-24" in segment.text:
                assert segment.style.bold

        await pilot.press("ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == serialized_rows(result, [0, 1, 3])
        assert "decimal" not in app.clipboard

        await pilot.press("escape", "ctrl+c")
        assert not table.selected_rows
        assert app.clipboard == "4.50"

    run_grid(scenario, result)


def test_select_all_resets_on_new_result_and_resize_still_works():
    async def scenario(app, pilot, table):
        await pilot.press("ctrl+a")
        assert table.selected_rows == {0, 1, 2, 3}
        width = table.ordered_columns[0].get_render_width(table)
        await pilot.press("alt+right")
        assert table.ordered_columns[0].get_render_width(table) == width + 2
        await pilot.press("alt+left")
        assert table.ordered_columns[0].get_render_width(table) == width
        table.show_result(RunOutcome(ok=True, columns=["fresh"], rows=[[7]], total=1))
        await pilot.pause()
        assert not table.selected_rows
        assert table.row_count == 1
        await pilot.press("ctrl+c")
        assert app.clipboard == "7"

    run_grid(scenario)


def test_long_text_starts_compact_but_resize_copy_and_export_keep_full_value(tmp_path):
    value = "界" * 400
    result = RunOutcome(ok=True, columns=["notes", "id"], rows=[[value, 7]], total=1)

    async def scenario(app, pilot, table):
        column, short = table.ordered_columns
        padding = 2 * table.cell_padding
        assert column.get_render_width(table) == DEFAULT_COLUMN_CAP + padding
        assert short.get_render_width(table) < DEFAULT_COLUMN_CAP
        await pilot.press("alt+right", "ctrl+c")
        assert column.get_render_width(table) == DEFAULT_COLUMN_CAP + padding + 2
        assert app.clipboard == value
        table.action_export()
        await pilot.pause()
        destination = tmp_path / "long-text.csv"
        app.screen.query_one("#export-path", Input).value = str(destination)
        await save(pilot, app)
        assert read_csv(destination) == [["notes", "id"], [value, "7"]]

    run_grid(scenario, result)


def cell_offset(table, row, column):
    """Locate the actual rendered cell, including labels and scroll offsets."""
    for y in range(table.size.height):
        x = 0
        for segment in table.render_line(y):
            meta = segment.style.meta if segment.style else {}
            if meta.get("row") == row and meta.get("column") == column:
                return x + table.content_region.x - table.region.x, y + table.content_region.y - table.region.y
            x += segment.cell_length
    raise AssertionError(f"Cell {row}, {column} is not visible")


def test_cell_view_opens_only_for_data_and_closes_on_replacement():
    result = RunOutcome(ok=True, columns=["[name]", "value"], rows=[["first\n\n[bold]界", None], ["next", ""]], total=2)

    async def scenario(app, pilot, table):
        for row, column in [(-1, -1), (-1, 0), (0, -1)]:
            await pilot.click(table, offset=cell_offset(table, row, column), times=2)
            assert not app.query(".cell-view")
        target = cell_offset(table, 0, 0)
        await pilot.click(table, offset=target, times=2, button=3)
        await pilot.click(table, offset=target, times=2, shift=True)
        assert not app.query(".cell-view")
        await pilot.click(table, offset=target)
        assert not app.query(".cell-view")
        await pilot.click(table, offset=target, times=2)
        view = app.query_one(".cell-view")
        assert table.region.contains_region(view.region)
        assert list(view.query_one(Log).lines) == ["first", "", "[bold]界"]
        await pilot.press("ctrl+c")
        assert app.clipboard == result.rows[0][0]
        await pilot.click(".cell-close")
        assert not app.query(".cell-view") and table.has_focus
        await pilot.press("right", "enter")
        assert app.query_one(".cell-view Log", Log).render_line(0).text.strip() == "NULL"
        await pilot.press("ctrl+c")
        assert app.clipboard == ""
        table.show_result(RunOutcome(ok=True, columns=["replacement"], rows=[[7]], total=1))
        await pilot.pause()
        assert table.has_focus and not app.query(".cell-view")
        await pilot.press("ctrl+c")
        assert app.clipboard == "7"

    run_grid(scenario, result)


def test_cell_range_reverses_and_copies_only_highlighted_fields():
    async def scenario(app, pilot, table):
        await pilot.press("right", "shift+down", "shift+down", "shift+right", "shift+up", "ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == [
            ["amount", "day"], ["1.20", "2026-09-24"], ["", "2026-09-25"],
        ]
        # A noncursor cell in the range is painted; neighboring cells are not.
        cells = {segment.style.meta.get("column"): segment.style
                 for segment in table.render_line(1) if segment.style and segment.style.meta}
        assert cells[1].bgcolor != cells[0].bgcolor
        assert cells[2].bgcolor == cells[1].bgcolor
        await pilot.press("left", "ctrl+c")
        assert app.clipboard == ""
        await pilot.press("ctrl+space", "ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == [
            ["amount"], ["1.20"], [""], ["3.40"], ["4.50"],
        ]

    run_grid(scenario)


def test_mouse_drag_shift_click_and_row_column_headers():
    async def scenario(app, pilot, table):
        await pilot.click(table, offset=cell_offset(table, 0, 0))
        await pilot.press("ctrl+c")
        assert app.clipboard == 'first\t"quoted"\nline'
        await pilot.mouse_down(table, offset=cell_offset(table, 0, 1))
        await pilot.hover(table, offset=cell_offset(table, 2, 2))
        await pilot.mouse_up(table, offset=cell_offset(table, 2, 2))
        await pilot.press("ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == [
            ["amount", "day"], ["1.20", "2026-09-24"], ["", "2026-09-25"], ["3.40", ""],
        ]
        assert app.mouse_captured is None
        await pilot.click(table, offset=cell_offset(table, 1, 1), shift=True)
        await pilot.press("ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == [["amount"], ["1.20"], [""]]
        await pilot.click(table, offset=cell_offset(table, 1, -1))
        await pilot.click(table, offset=cell_offset(table, 3, -1), control=True)
        await pilot.press("ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == serialized_rows(outcome(), [1, 3])
        await pilot.click(table, offset=cell_offset(table, -1, 2))
        await pilot.press("ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == [
            ["day"], ["2026-09-24"], ["2026-09-25"], [""], [""],
        ]

    run_grid(scenario)


def test_range_scrolls_and_stays_within_buffer_then_resets():
    result = RunOutcome(ok=True, columns=["n", "other"], rows=[[i, -i] for i in range(80)], total=80)

    async def scenario(app, pilot, table):
        table.move_cursor(row=77, column=1)
        await pilot.press("shift+down", "shift+down", "shift+down", "shift+right", "ctrl+c")
        assert table.scroll_y > 0
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == [["other"], ["-77"], ["-78"], ["-79"]]
        await pilot.click(table, offset=cell_offset(table, 78, 0))
        await pilot.click(table, offset=cell_offset(table, 79, 1), shift=True)
        await pilot.press("ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == [["n", "other"], ["78", "-78"], ["79", "-79"]]
        table.show_result(RunOutcome(ok=True, columns=["new"], rows=[[42]], total=1))
        await pilot.pause()
        await pilot.press("ctrl+c")
        assert app.clipboard == "42"

    run_grid(scenario, result)


def test_selection_size_tracks_rectangle_disjoint_rows_and_reset():
    async def scenario(app, pilot, table):
        await pilot.press("right", "shift+down", "shift+right")
        assert app.selection == ((2, 2), False)
        await pilot.press("left")
        assert app.selection == ((0, 0), False)
        await pilot.press("space", "down", "down", "space")
        assert app.selection == ((2, 3), True)
        await pilot.press("escape")
        assert app.selection == ((0, 0), False)
        await pilot.click(table, offset=cell_offset(table, -1, 1))
        assert app.selection == ((4, 1), False)
        table.show_result(RunOutcome(ok=True, columns=["new"], rows=[[1]], total=1))
        await pilot.pause()
        assert app.selection == ((0, 0), False)

    run_grid(scenario)


def test_reversed_rectangle_exports_only_marked_fields_with_headers(tmp_path):
    result = outcome()
    # Duplicate names cannot be used to identify the selected columns.
    result.columns[0] = "day"

    async def scenario(app, pilot, table):
        await pilot.press("down", "right", "right", "shift+left", "shift+up")
        table.action_export()
        await pilot.pause()
        modal = app.screen
        cells = modal.query_one("#export-cells", RadioButton)
        assert cells.value and "amount, day" in cells.render_line(0).text
        assert "amount, day" in str(modal.query_one("#export-summary", Static).content)
        destination = tmp_path / "rectangle.csv"
        modal.query_one("#export-path", Input).value = str(destination)
        await save(pilot, app)
        assert read_csv(destination) == [["amount", "day"], ["1.20", "2026-09-24"], ["", "2026-09-25"]]

    run_grid(scenario, result)


def test_export_scope_shows_literal_aliases_and_bounds_wide_headers(tmp_path):
    result = outcome()
    result.columns[2] = "界" * 32

    async def scenario(app, pilot, table):
        await pilot.press("ctrl+space")
        table.action_export()
        await pilot.pause()
        choice = app.screen.query_one("#export-cells", RadioButton)
        assert r'[label]\t\"name\"' in choice.render_line(0).text
        await pilot.press("escape", "right", "right", "ctrl+space")
        table.action_export()
        await pilot.pause()
        assert "column 3" in app.screen.query_one("#export-cells", RadioButton).render_line(0).text
        target = tmp_path / "wide.csv"
        app.screen.query_one("#export-path", Input).value = str(target)
        await save(pilot, app)
        assert read_csv(target) == [[row[2]] for row in serialized_rows(result, range(4))]

    run_grid(scenario, result)


def test_export_selected_and_all_scopes_use_raw_values(tmp_path):
    result = outcome()

    async def scenario(app, pilot, table):
        await pilot.press("down", "space", "down", "down", "space")
        table.action_export()
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, ExportModal)
        summary = str(modal.query_one("#export-summary", Static).content)
        assert not list(modal.query("#export-cells"))
        assert modal.query_one("#export-selected", RadioButton).value
        assert "2 rows × all 3 fields" in summary
        selected_path = tmp_path / "selected.csv"
        modal.query_one("#export-path", Input).value = str(selected_path)
        await pilot.pause()
        assert not selected_path.exists()
        await save(pilot, app)
        assert read_csv(selected_path) == serialized_rows(result, [1, 3])

        table.action_export()
        await pilot.pause()
        modal = app.screen
        await pilot.click("#export-all")
        modal.query_one("#export-path", Input).value = str(tmp_path / "all.csv")
        await pilot.pause()
        assert "4 rows × all 3 fields" in str(modal.query_one("#export-summary", Static).content)
        await save(pilot, app)
        assert read_csv(tmp_path / "all.csv") == serialized_rows(result, range(4))

    run_grid(scenario, result)


def test_open_export_keeps_snapshot_when_result_and_nested_values_change(tmp_path):
    result = RunOutcome(ok=True, columns=["private", "value"], rows=[["omit", [1, 2]]], total=1)

    async def scenario(app, pilot, table):
        await pilot.click(table, offset=cell_offset(table, 0, 1))
        await pilot.press("ctrl+c")
        assert app.clipboard == "[1, 2]"  # Single-cell copy has no header; CSV does.
        table.action_export()
        await pilot.pause()
        modal = app.screen
        result.rows[0][1].append(3)
        table.show_result(RunOutcome(ok=True, columns=["new"], rows=[[99]], total=1))
        destination = tmp_path / "snapshot.csv"
        modal.query_one("#export-path", Input).value = str(destination)
        await pilot.pause()
        await save(pilot, app)
        assert read_csv(destination) == [["value"], ["[1, 2]"]]

    run_grid(scenario, result)


def test_existing_file_requires_overwrite_and_escape_writes_nothing(tmp_path):
    destination = tmp_path / "existing.csv"
    destination.write_text("keep this file", encoding="utf-8")

    async def scenario(app, pilot, table):
        table.action_export()
        await pilot.pause()
        modal = app.screen
        modal.query_one("#export-path", Input).value = str(destination)
        await pilot.pause()
        await save(pilot, app)
        assert destination.read_text(encoding="utf-8") == "keep this file"
        assert modal.query_one("#export-overwrite", Button).display
        assert "Nothing was written" in str(modal.query_one("#export-message", Static).content)
        await pilot.press("escape")
        assert not isinstance(app.screen, ExportModal)
        assert destination.read_text(encoding="utf-8") == "keep this file"

        table.action_export()
        await pilot.pause()
        app.screen.query_one("#export-path", Input).value = str(destination)
        await pilot.pause()
        await save(pilot, app)
        await save(pilot, app, "#export-overwrite")
        assert read_csv(destination) == serialized_rows(app.result, range(4))

    run_grid(scenario)


def test_destination_change_revokes_overwrite_confirmation_and_cancel_does_not_create(tmp_path):
    first, second = tmp_path / "first.csv", tmp_path / "second.csv"
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")

    async def scenario(app, pilot, table):
        table.action_export()
        await pilot.pause()
        modal = app.screen
        modal.query_one("#export-path", Input).value = str(first)
        await pilot.pause()
        await save(pilot, app)
        modal.query_one("#export-path", Input).value = str(second)
        await pilot.pause()
        assert not modal.query_one("#export-overwrite", Button).display
        await save(pilot, app)
        assert first.read_text(encoding="utf-8") == "first"
        assert second.read_text(encoding="utf-8") == "second"
        modal.query_one("#export-path", Input).value = str(tmp_path / "cancelled.csv")
        await pilot.pause()
        await pilot.click("#export-cancel")
        assert not isinstance(app.screen, ExportModal)
        assert not (tmp_path / "cancelled.csv").exists()

    run_grid(scenario)


def test_export_errors_stay_in_modal_and_header_only_result_can_be_exported(tmp_path):
    result = RunOutcome(ok=True, columns=['empty,"header"'], total=0)

    async def scenario(app, pilot, table):
        table.action_export()
        await pilot.pause()
        modal = app.screen
        assert "Headers only" in str(modal.query_one("#export-summary", Static).content)
        assert [option.id for option in modal.query(RadioButton)] == ["export-all"]
        modal.query_one("#export-path", Input).value = str(tmp_path / "missing" / "out.csv")
        await pilot.pause()
        await save(pilot, app)
        assert app.screen is modal
        assert "CSV export failed:" in str(modal.query_one("#export-message", Static).content)
        assert not (tmp_path / "missing").exists()
        destination = tmp_path / "headers.csv"
        modal.query_one("#export-path", Input).value = str(destination)
        await pilot.pause()
        await save(pilot, app)
        assert read_csv(destination) == [result.columns]

    run_grid(scenario, result)


def test_full_export_failing_on_later_page_preserves_destination(tmp_path, d1_source, d1_harness):
    session = Session({d1_source.id: d1_source})
    session.update_settings(default_rows=1)
    # The preview and its lookahead succeed. Fetching row 3 overflows in SQLite.
    result = session.run("SELECT id, CASE WHEN id=3 THEN abs(-9223372036854775808) END FROM records ORDER BY id")
    assert result.capped
    destination = tmp_path / "existing.csv"
    destination.write_text("keep this file", encoding="utf-8")

    async def scenario(app, pilot, table):
        requests = len(d1_harness.requests)
        table.action_export()
        await pilot.pause()
        modal = app.screen
        assert modal.query_one("#export-full", RadioButton).value
        assert "ORDER BY" in str(modal.query_one("#export-summary", Static).content)
        modal.query_one("#export-path", Input).value = str(destination)
        await pilot.pause()
        await save(pilot, app)
        assert len(d1_harness.requests) == requests  # No re-read before confirmation.
        await save(pilot, app, "#export-overwrite")
        assert app.screen is modal and not session.busy
        assert "CSV export failed:" in str(modal.query_one("#export-message", Static).content)
        assert destination.read_text(encoding="utf-8") == "keep this file"
        new_file = tmp_path / "new.csv"
        modal.query_one("#export-path", Input).value = str(new_file)
        await pilot.pause()
        await save(pilot, app)
        assert not new_file.exists()
        assert table.raw_rows == ((1, None),)

    run_grid(scenario, result, session=session)


def test_full_export_checks_original_source_and_busy_state_again_before_writing(
    tmp_path, d1_source, d1_harness, parquet_source,
):
    session = Session({d1_source.id: d1_source})
    result = session.run("SELECT id FROM records ORDER BY id")
    destination = tmp_path / "busy.csv"
    requests = len(d1_harness.requests)

    async def busy(app, pilot, table):
        table.action_export()
        await pilot.pause()
        app.screen.query_one("#export-path", Input).value = str(destination)
        await pilot.click("#export-full")
        session.busy = "Query running"
        await save(pilot, app)
        assert "Query running" in str(app.screen.query_one("#export-message", Static).content)
        assert session.busy == "Query running" and not destination.exists()
        await pilot.press("escape")

    async def different_connection(app, pilot, table):
        table.action_export()
        await pilot.pause()
        assert not list(app.screen.query("#export-full"))
        await pilot.press("escape")

    run_grid(busy, result, session=session)
    run_grid(different_connection, result, session=Session({parquet_source.id: parquet_source}))
    assert len(d1_harness.requests) == requests


def test_export_path_completion_browser_and_heading_change_revoke_overwrite(tmp_path):
    folder = tmp_path / "exports here"
    folder.mkdir()
    destination = folder / "results.csv"
    destination.write_bytes(b"original")

    async def scenario(app, pilot, table):
        table.action_export()
        await pilot.pause()
        modal = app.screen
        field = modal.query_one("#export-path", Input)
        field.value = str(tmp_path / "exp")
        field.cursor_position = len(field.value)
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("right")
        assert Path(field.value) == folder
        await pilot.click("#export-browse")
        await pilot.click("#export-up")
        await pilot.press("escape")
        assert app.screen is modal and Path(field.value) == folder
        await pilot.click("#export-browse")
        await pilot.click("#export-use-folder")
        assert Path(field.value) == destination
        await save(pilot, app)
        assert modal.query_one("#export-overwrite").is_on_screen
        await pilot.click("#export-headings")
        assert not modal.query_one("#export-overwrite").display
        assert destination.read_bytes() == b"original"
        await save(pilot, app)
        await save(pilot, app, "#export-overwrite")
        assert read_csv(destination) == serialized_rows(app.result, range(4))[1:]

    run_grid(scenario)


@pytest.mark.parametrize("headings", [True, False])
def test_parquet_export_full_and_selected_typed_values(tmp_path, parquet_source, headings):
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(default_rows=1)
    result = session.run("SELECT id, label, id::DECIMAL(9,2) AS amount FROM data ORDER BY id")
    assert result.capped

    async def scenario(app, pilot, table):
        await pilot.press("right", "shift+right")
        table.action_export()
        await pilot.pause()
        modal = app.screen
        target = tmp_path / "typed.parquet"
        field = modal.query_one("#export-path", Input)
        field.value = str(target.with_suffix(".csv"))
        modal.query_one("#export-format", Select).focus()
        await pilot.press("enter", "down", "enter")
        assert Path(field.value) == target
        if not headings:
            await pilot.click("#export-cells")
            await pilot.click("#export-headings")
        await save(pilot, app)
        assert app.screen is not modal and not session.busy
        with duckdb.connect() as reader:
            data = reader.read_parquet(str(target))
            if headings:
                assert data.columns == ["id", "label", "amount"]
                assert data.fetchall() == [(1, "alpha", Decimal("1.00")), (2, "beta", Decimal("2.00")),
                                           (3, None, Decimal("3.00"))]
            else:
                assert data.columns == ["column_1", "column_2"]
                assert data.fetchall() == [("alpha", Decimal("1.00"))]

    run_grid(scenario, result, session=session)


def test_parquet_empty_duplicate_columns_and_protected_source(tmp_path, parquet_source):
    session = Session({parquet_source.id: parquet_source})
    result = session.run("SELECT id, id FROM data WHERE false")

    async def scenario(app, pilot, table):
        table.action_export()
        await pilot.pause()
        modal = app.screen
        await pilot.click("#export-all")
        modal.query_one("#export-format", Select).value = "Parquet"
        field = modal.query_one("#export-path", Input)
        field.value = parquet_source.connection_key
        await save(pilot, app)
        assert not modal.query_one("#export-overwrite").display
        assert "open as a source" in str(modal.query_one("#export-message", Static).content)
        target = tmp_path / "empty.parquet"
        field.value = str(target)
        await save(pilot, app)
        with duckdb.connect() as reader:
            data = reader.read_parquet(str(target))
            assert data.columns == ["id", "id_2"] and data.fetchall() == []
            assert list(map(str, data.types)) == ["BIGINT", "BIGINT"]

    run_grid(scenario, result, session=session)


@pytest.mark.parametrize("headings", [True, False])
def test_excel_export_keeps_literal_text_and_all_pages(tmp_path, d1_source, headings):
    session = Session({d1_source.id: d1_source})
    session.update_settings(default_rows=1)
    result = session.run("SELECT id, '=1+2' AS formula, label FROM records ORDER BY id LIMIT 2")

    async def scenario(app, pilot, table):
        table.action_export()
        await pilot.pause()
        modal = app.screen
        target = tmp_path / "report.xlsx"
        field = modal.query_one("#export-path", Input)
        field.value = str(target.with_suffix(".csv"))
        Path(field.value).write_bytes(b"original")
        await save(pilot, app)
        assert modal.query_one("#export-overwrite").display
        modal.query_one("#export-format", Select).value = "Excel"
        await pilot.pause()
        assert not modal.query_one("#export-overwrite").display
        assert Path(field.value) == target
        if not headings:
            await pilot.click("#export-headings")
        await save(pilot, app)
        assert target.with_suffix(".csv").read_bytes() == b"original"
        with ZipFile(target) as workbook:
            root = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
        assert root.find(".//{*}f") is None
        rows = [["".join(cell.itertext()) for cell in row] for row in root.findall(".//{*}row")]
        assert rows == ([result.columns] if headings else []) + [["1", "=1+2", "alpha"], ["2", "=1+2", "beta"]]

    run_grid(scenario, result, session=session)


def test_excel_oversize_cell_preserves_confirmed_destination(tmp_path):
    target = tmp_path / "large.xlsx"
    target.write_bytes(b"original")

    async def scenario(app, pilot, table):
        table.action_export()
        await pilot.pause()
        modal = app.screen
        modal.query_one("#export-format", Select).value = "Excel"
        modal.query_one("#export-path", Input).value = str(target)
        await save(pilot, app)
        await save(pilot, app, "#export-overwrite")
        assert "32,767" in str(modal.query_one("#export-message", Static).content)
        assert target.read_bytes() == b"original"

    run_grid(scenario, RunOutcome(ok=True, columns=["text"], rows=[["a" * 32768]], total=1))


def test_no_result_has_no_export_and_copy_does_not_destroy_clipboard():
    async def scenario(app, pilot, table):
        app.copy_to_clipboard("keep clipboard")
        await pilot.press("shift+space", "ctrl+space", "space", "shift+left", "shift+right",
                          "shift+up", "shift+down", "ctrl+a", "alt+left", "alt+right",
                          "ctrl+f", "f3", "shift+f3", "ctrl+c")
        table.action_export()
        await pilot.pause()
        assert app.screen.focused is table and table.row_count == 0
        assert not table.ordered_columns and not table.selected_rows
        assert table.cursor_coordinate == (0, 0)
        assert app.clipboard == "keep clipboard"

    run_grid(scenario, RunOutcome(status="Transaction committed", ok=True))
