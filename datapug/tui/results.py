"""Buffered result selection and explicit result exports."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal
from weakref import ref

from rich.cells import cell_len, chop_cells
from rich.measure import Measurement
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.coordinate import Coordinate
from textual.geometry import Size
from textual.message import Message
from textual.screen import ModalScreen
from textual.suggester import Suggester
from textual.widget import Widget
from textual.widgets import Button, DataTable, DirectoryTree, Input, Log, RadioButton, RadioSet, Select, Static, Switch, TabPane, Tree

from datapug.export import ExportFormat, export_file

from .plans import ESTIMATES, KEYS, QUALS, PlanComparison, PlanSnapshot
from .session import ResultPage, RunOutcome, Session

MIN_COLUMN_WIDTH = 4
DEFAULT_COLUMN_CAP = 40


class ResultText(Text):
    """Limit DataTable's preferred width, not the renderable or its raw value."""

    def __rich_measure__(self, console, options) -> Measurement:
        return super().__rich_measure__(console, options).with_maximum(DEFAULT_COLUMN_CAP)


def result_cell(value: object) -> ResultText:
    return ResultText("NULL" if value is None else str(value), style="dim" if value is None else "",
                      no_wrap=True, overflow="ellipsis")


_PLAN_WHITESPACE = str.maketrans({"\n": r"\n", "\r": r"\r", "\t": r"\t"})


def _plan_label(node: dict, actual: bool) -> Text:
    label = Text(node["Node Type"], style="bold")
    if join := node.get("Join Type"):
        label.append(f" · {join} join")
    if index := node.get("Index Name"):
        label.append(f" using {index}")
    relation = node.get("Relation Name") or node.get("CTE Name") or node.get("Function Name")
    if relation:
        label.append(f" on {relation}")
        if (alias := node.get("Alias")) and alias != relation:
            label.append(f" as {alias}")
    if subplan := node.get("Subplan Name"):
        label.append(f" · {subplan}")
    label.plain = label.plain.translate(_PLAN_WHITESPACE)
    if "Plan Rows" in node:
        label.append(f'  rows={node["Plan Rows"]:,}', "dim")
    if "Startup Cost" in node and "Total Cost" in node:
        label.append(f'  cost={node["Startup Cost"]:,.2f}..{node["Total Cost"]:,.2f}', "dim")
    if actual:
        if node.get("Actual Loops") == 0:
            label.append("  never executed (loops=0)")
        elif "Actual Rows" in node and "Actual Loops" in node:
            label.append(f'  actual rows/loop={node["Actual Rows"]:,}  loops={node["Actual Loops"]:,}')
            if "Actual Total Time" in node:
                label.append(f'  actual time/loop={node["Actual Total Time"]:,} ms')
        else:
            label.append("  actual metrics not reported")
    return label


class PlanTree(Tree[tuple[tuple[int, ...], dict]]):
    """An in-memory view of the engine's bounded EXPLAIN (FORMAT JSON) result."""

    DEFAULT_CSS = "PlanTree { height: 1fr; }"
    BINDINGS = [
        Binding("pageup", "page_up", "Plan page up", show=False),
        Binding("pagedown", "page_down", "Plan page down", show=False),
        Binding("home", "scroll_home", "First plan line", show=False),
        Binding("end", "scroll_end", "Last plan line", show=False),
        Binding("left", "scroll_left", "Scroll plan left", show=False),
        Binding("right", "scroll_right", "Scroll plan right", show=False),
        Binding("ctrl+c,super+c", "copy_plan", "Copy raw plan JSON"),
        Binding("p", "pin_plan", "Pin estimate"),
        Binding("c", "compare_plan", "Compare estimates"),
        Binding("a", "review_node", "Review node attachment"),
    ]

    _current: PlanSnapshot | None = None
    _pinned: PlanSnapshot | None = None
    _comparison: PlanComparison | None = None
    _generation = 0

    def clear_plans(self) -> None:
        if self._comparison is not None:
            self._comparison.discard()
            self._comparison = None
        self._current = self._pinned = None
        self._generation += 1
        self.root.remove_children()
        self.root.set_label(Text("No plan"))

    def show_plan(self, result: dict, *, source_key: str, source_label: str) -> None:
        if self._pinned is not None and self._pinned.source_key != source_key:
            self.clear_plans()
        self._generation += 1
        self._current = None
        root = self.root
        root.remove_children()
        if result["truncated"]:
            root.set_label(Text(f'The plan exceeded {result["plan_limit"]:,} characters and was withheld in full.'))
            root.allow_expand = False
        else:
            actual = bool(result.get("imported_actual"))
            self._current = PlanSnapshot(source_key, source_label, result["raw_json"], actual)
            kind = ("Imported actual plan · origin unverified" if actual else
                    "Estimated plan · ANALYZE off · costs in planner units")
            root.set_label(Text(f"{kind} · workspace: {source_label}", style="bold"))
            root.allow_expand = True
            root.expand()
            pending = []
            for i in reversed(range(len(result["plan"]))):
                item = result["plan"][i]
                pending.append((root, (i,), item["Plan"]))
            if actual:
                for i, item in enumerate(result["plan"], 1):
                    if "Execution Time" in item:
                        root.add_leaf(Text(f'Statement {i} · reported execution time: {item["Execution Time"]:,} ms'))
            while pending:
                parent, path, plan = pending.pop()
                children = plan.get("Plans", ())
                details = [(key, plan[key]) for key in QUALS if key in plan]
                details.extend((key, ", ".join(plan[key])) for key in KEYS if key in plan)
                if "Grouping Sets" in plan:
                    details.append(("Grouping Sets", json.dumps(plan["Grouping Sets"], ensure_ascii=False)))
                node = parent.add(_plan_label(plan, actual), (path, plan), expand=True,
                                  allow_expand=bool(children or details))
                for name, expression in details:
                    node.add_leaf(Text.assemble((f"{name}: ", "dim"), expression.translate(_PLAN_WHITESPACE)))
                pending.extend((node, (*path, i), children[i]) for i in reversed(range(len(children))))
        self.cursor_line = 0
        self.scroll_home(animate=False, immediate=True)

    def action_copy_plan(self) -> None:
        if self._current is None:
            self.notify("No complete plan to copy.", severity="warning")
            return
        self.app.copy_to_clipboard(self._current.raw)
        self.notify("Copied raw plan JSON.")

    def action_pin_plan(self) -> None:
        if self._current is None or self._current.actual:
            self.notify("Only a complete estimated plan can be pinned.", severity="warning")
            return
        self._pinned = self._current
        self.notify("Estimate pinned for this source.")

    def action_compare_plan(self) -> None:
        if self._pinned is None or self._current is None:
            self.notify("Pin an estimate and capture a plan to compare.", severity="warning")
            return
        try:
            changes = self._pinned.compare(self._current)
        except ValueError as exc:
            self.notify(str(exc), severity="warning")
            return
        self._comparison = PlanComparison(self._current.source_label, changes)
        self.app.push_screen(self._comparison, self._comparison_closed)

    def _comparison_closed(self, _result: None) -> None:
        self._comparison = None

    def action_review_node(self) -> None:
        from datapug.extensions import get_dbt_extension

        dbt_ext = get_dbt_extension()
        if dbt_ext is None:
            self.notify("Plan evidence review requires the datapug-dbt extension.", severity="warning")
            return
        if self._current is None or self._current.actual or not self.cursor_node or not self.cursor_node.data:
            self.notify("Select a node from a captured estimate.", severity="warning")
            return
        path, node = self.cursor_node.data
        tree, generation = ref(self), self._generation

        def current() -> bool:
            owner = tree()
            return owner is not None and owner.is_mounted and owner._generation == generation

        dbt_ext.review_plan_node(self.app, node_path=path, node_type=node["Node Type"],
                                 plan_revision=sha256(self._current.raw.encode()).hexdigest(), current=current,
                                 metrics={k: node[k] for k in ESTIMATES if k in node})


@dataclass(frozen=True)
class ResultSnapshot:
    columns: tuple[str, ...]
    rows: tuple[tuple[object, ...], ...]
    total: int
    selected: tuple[int, ...] | range
    page: ResultPage | None = None
    selected_columns: slice | None = None  # Only explicit cell/column ranges, never the cursor.
    dtypes: tuple[str, ...] = ()
    source_files: tuple[Path, ...] = ()


@dataclass(frozen=True)
class _ExportRange:
    rows: tuple[int, ...] | range
    columns: slice


@dataclass(frozen=True)
class _ExportRequest:
    path: Path
    indices: _ExportRange | None
    format: ExportFormat
    headings: bool


class _FindBuffer(ModalScreen[str | None]):
    DEFAULT_CSS = """
    _FindBuffer { align: center middle; }
    _FindBuffer Vertical { width: 62; max-width: 95%; height: auto; border: thick $primary; background: $surface; }
    """
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, query: str) -> None:
        super().__init__()
        self._query = query

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Find in captured cells · current buffer only")
            yield Input(self._query, placeholder="Search text", id="buffer-query")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    @on(Input.Submitted)
    def _submit(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class _CellView(Vertical):
    """A transient sibling of the line-rendered table, confined to its viewport."""

    BINDINGS = [
        Binding("escape,enter", "close", "Close value", show=False),
        Binding("ctrl+c,super+c", "copy_value", "Copy value", show=False),
    ]
    DEFAULT_CSS = """
    _CellView {
        position: absolute; layer: overlay; background: $surface;
        Horizontal { height: 1; background: $primary; color: $text-primary; }
        Static { width: 1fr; padding: 0 1; text-style: bold; text-wrap: nowrap; text-overflow: ellipsis; }
        .cell-close { width: 3; min-width: 3; height: 1; padding: 0; }
        Log { height: 1fr; padding: 0 1; overflow: hidden auto; scrollbar-size-vertical: 1; }
    }
    """

    def __init__(self, table: ResultsTable, parent: Widget, cell: Coordinate) -> None:
        self._table = table
        value = table.raw_rows[cell.row][cell.column]
        self._raw = "" if value is None else str(value)
        text = "NULL" if value is None else self._raw
        title = f"{table.raw_columns[cell.column]} · Row {table.page_offset + cell.row + 1:,}"
        self._body = Log(auto_scroll=False)
        super().__init__(Horizontal(Static(title, markup=False),
                                    Button("×", classes="cell-close", compact=True, tooltip="Close value")),
                         self._body, classes="cell-view")

        area = table.scrollable_content_region
        anchor = table._get_cell_region(cell).translate(area.offset - table.scroll_offset)
        width = min(area.width, 100, max(32, cell_len(title[:100]) + 5, cell_len(text[:100]) + 3))
        # Wrap once at terminal cell boundaries. Log paints only visible lines,
        # including for a single unbroken JSON string much larger than the grid.
        self._lines = [part for line in text.splitlines()
                       for part in (chop_cells(line.expandtabs(), max(2, width - 3)) or ["\n"])]
        height = min(18, area.height, 1 + max(1, len(self._lines)))
        left = max(area.x, min(anchor.x, area.right - width))
        if anchor.bottom + height <= area.bottom:
            top = anchor.bottom
        elif anchor.y - height >= area.y:
            top = anchor.y - height
        else:
            top = max(area.y, min(anchor.y, area.bottom - height))
        self.styles.offset = (left - parent.content_region.x, top - parent.content_region.y)
        self.styles.width = width
        self.styles.height = height

    def on_mount(self) -> None:
        self._body.write_lines(self._lines)
        self._lines.clear()
        self._body.focus(scroll_visible=False)

    def action_copy_value(self) -> None:
        self.app.copy_to_clipboard(self._raw)

    @on(Button.Pressed, ".cell-close")
    def action_close(self) -> None:
        self._table._close_cell_view()

    def on_descendant_blur(self) -> None:
        if not self.has_focus_within and self._table._cell_view is self:
            self._table._close_cell_view()


@dataclass(frozen=True)
class _ColumnDrag:
    index: int
    start_x: int
    width: int


class ResultsTable(DataTable):
    """Buffered cell ranges, whole-row selection, and column resizing."""

    @dataclass
    class SelectionChanged(Message):
        """Read control.selection_size for the grid's current explicit selection."""

        table: ResultsTable

        @property
        def control(self) -> ResultsTable:
            return self.table

    _GRIP_STYLE = Style(bold=True, meta={"column_grip": True})
    COMPONENT_CLASSES = DataTable.COMPONENT_CLASSES | {"results--selected-row"}
    DEFAULT_CSS = """
    ResultsTable {
        border-bottom: solid $border-blurred;
        border-subtitle-align: left;
        & > .results--selected-row {
            background: $primary-darken-2;
            color: $text;
            text-style: bold;
        }
    }
    """
    BINDINGS = [
        Binding("enter", "inspect_cell", "Show full cell value", show=False, id="results_inspect_cell"),
        Binding("alt+left", "narrow_column", "Narrow column", show=False, id="results_narrow_column"),
        Binding("alt+right", "widen_column", "Widen column", show=False, id="results_widen_column"),
        Binding("ctrl+left", "app.result_page(-1)", "Previous page", show=False, id="results_prev_page"),
        Binding("ctrl+right", "app.result_page(1)", "Next page", show=False, id="results_next_page"),
        Binding("shift+left", "extend_selection(0,-1)", "Extend selection left", show=False, id="results_select_left"),
        Binding("shift+right", "extend_selection(0,1)", "Extend selection right", show=False, id="results_select_right"),
        Binding("shift+up", "extend_selection(-1,0)", "Extend selection up", show=False, id="results_select_up"),
        Binding("shift+down", "extend_selection(1,0)", "Extend selection down", show=False, id="results_select_down"),
        Binding("shift+space", "select_row", "Select row", show=False, id="results_select_row"),
        Binding("ctrl+space", "select_column", "Select column", show=False, id="results_select_column"),
        Binding("space", "toggle_row", "Toggle row", show=False, id="results_toggle_row"),
        Binding("ctrl+a", "select_all_rows", "Select buffered rows", show=False, id="results_select_all"),
        Binding("escape", "clear_selection", "Clear selection", show=False, id="results_clear_selection"),
        Binding("ctrl+c,super+c", "copy_selection", "Copy selection", show=False, id="results_copy_selection"),
        Binding("ctrl+f", "find_buffer", "Find in captured rows", show=False, id="results_find_buffer"),
        Binding("f3", "find_match(1)", "Next captured match", show=False, id="results_find_next"),
        Binding("shift+f3", "find_match(-1)", "Previous captured match", show=False, id="results_find_prev"),
    ]

    def __init__(self, *args, session: Session | None = None, **kwargs) -> None:
        self._session = session
        self.raw_columns: tuple[str, ...] = ()
        self._dtypes: tuple[str, ...] = ()
        self.raw_rows: tuple[tuple[object, ...], ...] = ()
        self.result_total = 0
        self._page: ResultPage | None = None
        self.pinned = False
        self._find_text = ""
        self._buffer_revision = 0
        self._cell_view: _CellView | None = None
        self.selected_rows: set[int] = set()
        self._cell_bounds: tuple[int, int, int, int] | None = None
        self._range_anchor: Coordinate | None = None
        self._selection_mode: Literal["cell", "row", "column"] = "cell"
        self._extending = False
        self._dragging: _ColumnDrag | Literal["selection"] | None = None
        super().__init__(*args, **kwargs)
        self.tooltip = ("Drag a header divider to resize · Double-click for full value\n"
                        "Drag / Shift+arrows select · Ctrl+C copy · Alt+←/→ col · Alt+↑/↓ pane")
        self._selection_caption()

    @property
    def page_offset(self) -> int:
        return self._page.offset if self._page else 0

    @property
    def selection_size(self) -> tuple[int, int]:
        """Marked rows × fields, excluding the implicit single-cell copy target."""
        if self._cell_bounds is not None:
            top, left, bottom, right = self._cell_bounds
            return bottom - top + 1, right - left + 1
        if self.selected_rows:
            return len(self.selected_rows), len(self.raw_columns)
        return 0, 0

    def show_result(self, outcome: RunOutcome) -> None:
        """Replace the grid and its raw buffer, resetting selection and cursor."""
        self._close_cell_view()
        self.clear(columns=True)
        self._find_text = ""
        self._buffer_revision += 1
        self.raw_columns = tuple(outcome.columns) if not outcome.error else ()
        self._dtypes = tuple(outcome.dtypes) if self.raw_columns else ()
        self.raw_rows = tuple(tuple(row) for row in outcome.rows) if self.raw_columns else ()
        self.result_total = outcome.total if self.raw_columns else 0
        self._page = outcome.page
        self._end_drag()
        self.action_clear_selection()
        if not self.raw_columns:
            return
        self.add_columns(*[
            ResultText.assemble(name, (" · " + outcome.dtypes[index], "dim"))
            if index < len(outcome.dtypes) and outcome.dtypes[index] else ResultText(name)
            for index, name in enumerate(self.raw_columns)
        ])
        for index, row in enumerate(self.raw_rows):
            self.add_row(*(result_cell(value) for value in row), label=str(self.page_offset + index + 1))
        self.move_cursor(row=0, column=0)

    def action_find_buffer(self) -> None:
        if not self.raw_rows:
            self.notify("No captured rows to search.", severity="warning")
            return
        revision = self._buffer_revision

        def search(text: str | None) -> None:
            if text is not None and self.is_mounted and self._buffer_revision == revision:
                self._find_text = text
                if text:
                    self._find_match(1, include_cursor=True)

        self.app.push_screen(_FindBuffer(self._find_text), search)

    def action_find_match(self, direction: int) -> None:
        if self._find_text:
            self._find_match(direction, include_cursor=False)
        else:
            self.action_find_buffer()

    def _find_match(self, direction: int, *, include_cursor: bool) -> None:
        columns = len(self.raw_columns)
        count = columns * len(self.raw_rows)
        start = self.cursor_row * columns + self.cursor_column + (0 if include_cursor else direction)
        query = self._find_text.casefold()
        for step in range(count):
            row, col = divmod((start + step * direction) % count, columns)
            value = self.raw_rows[row][col]
            if query in ("NULL" if value is None else str(value)).casefold():
                self._extending = True  # Navigating a match doesn't replace a copy/export range.
                try:
                    self.move_cursor(row=row, column=col, animate=False)
                finally:
                    self._extending = False
                self.notify(f"Captured match · row {self.page_offset + row + 1:,}, column {col + 1:,}")
                return
        self.notify("No matching cell in the captured buffer.")

    def _selection_caption(self) -> None:
        if not self.raw_columns:
            self.border_subtitle = ""
            return
        if self._cell_bounds is not None:
            top, left, bottom, right = self._cell_bounds
            selected = f"{(bottom - top + 1) * (right - left + 1):,} cells"
        else:
            selected = f"{len(self.selected_rows):,} rows"
        extent = "more rows available" if self.result_total > len(self.raw_rows) else "all returned rows"
        if self.page_offset and self.result_total <= len(self.raw_rows):
            extent = "last page"
        self.border_subtitle = f"{selected} selected · {len(self.raw_rows):,} buffered · {extent}"

    def _selection_changed(self) -> None:
        # Textual 8's row and line caches do not include owner selection state.
        self._clear_caches()
        self._selection_caption()
        self.refresh()
        self.post_message(self.SelectionChanged(self))

    def _get_row_style(self, row_index: int, base_style: Style) -> Style:
        # DataTable uses this hook for every cell and the trailing row fill.
        style = super()._get_row_style(row_index, base_style)
        if row_index in self.selected_rows:
            style += self.get_component_rich_style("results--selected-row")
        return style

    def _render_cell(self, row_index: int, column_index: int, base_style: Style,
                     width: int, cursor: bool = False, hover: bool = False):
        selected = row_index in self.selected_rows
        if self._cell_bounds is not None:
            top, left, bottom, right = self._cell_bounds
            selected = (left <= column_index <= right and
                        (top <= row_index <= bottom or
                         row_index == -1 and self._selection_mode == "column"))
        if selected:
            base_style += self.get_component_rich_style("results--selected-row")
            hover = False
        lines = super()._render_cell(row_index, column_index, base_style, width, cursor, hover)
        if row_index != -1 or column_index < 0 or not self.cell_padding:
            return lines
        # Replace only the trailing padding. The grip's hit target scrolls and
        # clips with the rendered header, including after wide Unicode labels.
        header = Segment.adjust_line_length(lines[0], width - 1)
        header.append(Segment("│", (lines[0][-1].style or base_style) + self._GRIP_STYLE))
        return [header, *lines[1:]]

    def watch_cursor_coordinate(self, old_coordinate: Coordinate, new_coordinate: Coordinate) -> None:
        super().watch_cursor_coordinate(old_coordinate, new_coordinate)
        if not self._extending:
            self._range_anchor = None
            self._selection_mode = "cell"
            if self._cell_bounds is not None:
                self._cell_bounds = None
                self._selection_changed()

    def _select_to(self, target: Coordinate) -> None:
        if not self.raw_rows:
            return
        anchor = self._range_anchor or self.cursor_coordinate
        target = Coordinate(max(0, min(len(self.raw_rows) - 1, target.row)),
                            max(0, min(len(self.raw_columns) - 1, target.column)))
        self._extending = True
        try:
            self.move_cursor(row=target.row, column=target.column, animate=False)
        finally:
            self._extending = False
        self._range_anchor = anchor
        top, bottom = sorted((anchor.row, target.row))
        left, right = sorted((anchor.column, target.column))
        self.selected_rows = set()
        self._cell_bounds = None
        if self._selection_mode == "row":
            self.selected_rows = set(range(top, bottom + 1))
        else:
            if self._selection_mode == "column":
                top, bottom = 0, len(self.raw_rows) - 1
            self._cell_bounds = top, left, bottom, right
        self._selection_changed()

    def action_extend_selection(self, rows: int, columns: int) -> None:
        self._set_hover_cursor(False)
        self._select_to(Coordinate(self.cursor_row + rows, self.cursor_column + columns))

    def action_select_row(self) -> None:
        self._range_anchor = self.cursor_coordinate
        self._selection_mode = "row"
        self._select_to(self.cursor_coordinate)

    def action_select_column(self) -> None:
        self._range_anchor = self.cursor_coordinate
        self._selection_mode = "column"
        self._select_to(self.cursor_coordinate)

    def action_toggle_row(self) -> None:
        if not self.raw_rows:
            return
        self._range_anchor = self.cursor_coordinate
        self._selection_mode = "row"
        self._cell_bounds = None
        self.selected_rows ^= {self.cursor_row}
        self._selection_changed()

    def action_select_all_rows(self) -> None:
        self._range_anchor = None
        self._cell_bounds = None
        self._selection_mode = "row"
        self.selected_rows = set(range(len(self.raw_rows)))
        self._selection_changed()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "clear_selection":
            # Without a selection, let Escape dismiss the enclosing results window.
            return self._cell_bounds is not None or bool(self.selected_rows)
        return super().check_action(action, parameters)

    def action_clear_selection(self) -> None:
        self._range_anchor = None
        self._cell_bounds = None
        self._selection_mode = "cell"
        self.selected_rows = set()
        self._selection_changed()

    def _mouse_cell(self, event: events.MouseEvent) -> Coordinate | None:
        meta = event.style.meta
        row, column = meta.get("row"), meta.get("column")
        if not isinstance(row, int) or not isinstance(column, int) or meta.get("out_of_bounds"):
            return None
        return Coordinate(row, column)

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        event.prevent_default()
        if event.button != 1:
            return
        cell = self._mouse_cell(event)
        if cell is None:
            return
        event.stop()
        self.focus()
        if event.style.meta.get("column_grip") and not (event.shift or event.ctrl or event.meta):
            width = self.ordered_columns[cell.column].get_render_width(self)
            self._dragging = _ColumnDrag(cell.column, event.screen_x, width)
            self.capture_mouse()
            return
        if not self.raw_rows:
            return
        if cell.row == -1 and cell.column == -1:
            self.action_select_all_rows()
            return
        mode = "column" if cell.row == -1 else "row" if cell.column == -1 else "cell"
        target = Coordinate(max(0, cell.row), max(0, cell.column))
        if not event.shift or self._selection_mode != mode:
            self._range_anchor = target
        self._selection_mode = mode
        if mode == "row" and (event.ctrl or event.meta):
            self.move_cursor(row=target.row, column=target.column)
            self.action_toggle_row()
            return
        self._select_to(target)
        self._dragging = "selection"
        self.capture_mouse()

    def _on_mouse_move(self, event: events.MouseMove) -> None:
        if self._dragging is None:
            return
        event.prevent_default()
        event.stop()
        if isinstance(self._dragging, _ColumnDrag):
            self._drag_column(self._dragging, event.screen_x)
            return
        cell = self._mouse_cell(event)
        if cell is not None:
            self._select_to(cell)

    @on(events.MouseRelease)
    @on(events.Hide)
    @on(events.Unmount)
    def _end_drag(self) -> None:
        if self._dragging is not None:
            self._dragging = None
            if self.app.mouse_captured is self:
                self.release_mouse()

    async def _on_mouse_up(self, event: events.MouseUp) -> None:
        event.prevent_default()
        if self._dragging is not None and event.button == 1:
            event.stop()
            if isinstance(self._dragging, _ColumnDrag):
                self._drag_column(self._dragging, event.screen_x)
            self._end_drag()

    async def _on_click(self, event: events.Click) -> None:
        # Selection happens on press/move. A release-generated click must not
        # collapse a dragged range or move the cursor a second time.
        event.prevent_default()
        event.stop()

        if event.button == 1 and event.chain == 2 and not (event.shift or event.ctrl or event.meta):
            cell = self._mouse_cell(event)
            if cell == self.cursor_coordinate == self._range_anchor:
                self.action_inspect_cell()

    def action_inspect_cell(self) -> None:
        cell = self.cursor_coordinate
        parent = self.parent
        if self._cell_view is not None or not self.is_valid_coordinate(cell) or not isinstance(parent, Widget):
            return
        self._cell_view = _CellView(self, parent, cell)
        parent.mount(self._cell_view)

    @on(events.Resize)
    @on(events.Hide)
    def _close_cell_view(self) -> None:
        view = self._cell_view
        if view is not None:
            self._cell_view = None
            if view.has_focus_within and self.is_on_screen:
                self.focus(scroll_visible=False)
            view.remove()

    def _selected_indices(self) -> tuple[list[int] | range, range]:
        if self._cell_bounds is not None:
            top, left, bottom, right = self._cell_bounds
            return range(top, bottom + 1), range(left, right + 1)
        if self.selected_rows:
            return sorted(self.selected_rows), range(len(self.raw_columns))
        return [self.cursor_row], range(self.cursor_column, self.cursor_column + 1)

    def action_copy_selection(self) -> None:
        if not self.raw_columns or not self.raw_rows:
            # SQL preview can replace or clear the live pane's error without replacing its grid.
            pane = self.parent
            error = pane.query_one_optional("#results-error, .data-error", Static) if isinstance(pane, TabPane) else None
            if error is not None and error.content:
                self.app.copy_to_clipboard(str(error.content))
                self.app.notify("Copied result error.")
            else:
                self.app.notify("No buffered result rows to copy.", severity="warning")
            return
        rows, columns = self._selected_indices()
        if len(rows) == 1 and len(columns) == 1:
            value = self.raw_rows[rows[0]][columns[0]]
            self.app.copy_to_clipboard("" if value is None else str(value))
            self.app.notify("Copied cell value.")
            return
        output = io.StringIO(newline="")
        writer = csv.writer(output, delimiter="\t")
        writer.writerow(self.raw_columns[column] for column in columns)
        writer.writerows([self.raw_rows[row][column] for column in columns] for row in rows)
        self.app.copy_to_clipboard(output.getvalue())
        self.app.notify(f"Copied {len(rows):,} row(s) × {len(columns):,} field(s) with headers as TSV. NULL is an empty cell.")

    def action_export(self) -> None:
        if not self.raw_columns:
            self.app.notify("No result columns to export. Run a query first.", severity="warning")
            return
        selected: tuple[int, ...] | range = ()
        fields = None
        if self._cell_bounds is not None or self.selected_rows:
            rows, columns = self._selected_indices()
            selected = rows if isinstance(rows, range) else tuple(rows)
            if self._cell_bounds is not None:
                fields = slice(columns.start, columns.stop)
        # Isolate even nested engine values from future result mutations.
        snapshot = ResultSnapshot(
            self.raw_columns, deepcopy(self.raw_rows), self.result_total, selected,
            page=self._page, selected_columns=fields, dtypes=self._dtypes,
            source_files=tuple(Path(source.connection_key) for source in self._session.sources.values()
                               if source.kind == "parquet") if self._session else (),
        )
        self.app.push_screen(ExportModal(snapshot, session=None if self.pinned else self._session))

    def action_narrow_column(self) -> None:
        self._resize_column(-2)

    def action_widen_column(self) -> None:
        self._resize_column(2)

    def _resize_column(self, delta: int) -> None:
        columns = self.ordered_columns
        if not columns:
            return
        index = min(self.cursor_column, len(columns) - 1)
        self._set_column_width(index, columns[index].get_render_width(self) + delta)

    def _drag_column(self, drag: _ColumnDrag, x: int) -> None:
        self._set_column_width(drag.index, drag.width + x - drag.start_x)

    def _set_column_width(self, index: int, render_width: int) -> None:
        column = self.ordered_columns[index]
        before = column.get_render_width(self)
        if render_width == before:
            return
        padding = 2 * self.cell_padding
        after = max(MIN_COLUMN_WIDTH + padding, render_width)
        if after == before:
            return
        column.width = after - padding
        column.auto_width = False
        width, height = self.virtual_size
        self.virtual_size = Size(width + after - before, height)
        self._clear_caches()
        self.refresh()  # Every column to the right shifted too.


def _quantity(n: int, unit: str) -> str:
    return f"{n:,} {unit}" if n == 1 else f"{n:,} {unit}s"


def _field_label(snapshot: ResultSnapshot) -> str:
    """Describe the exact slice without letting aliases crowd out other scopes."""
    columns = snapshot.selected_columns
    assert columns is not None
    start, stop = columns.start, columns.stop
    if stop - start <= 4:
        names = snapshot.columns[columns]
        if sum(map(len, names)) <= 40:
            label = ", ".join(name if name.isidentifier() else json.dumps(name, ensure_ascii=False)
                              for name in names)
            if Text(label).cell_len <= 40:
                return label
    return f"columns {start + 1:,}–{stop:,}" if stop - start > 1 else f"column {stop:,}"


class _ExportChoice(RadioButton):
    """The radio value, not the movable keyboard cursor, determines the mark."""

    def __init__(self, scope: str, detail: str, *, id: str, value: bool = False) -> None:
        super().__init__(Content(f"{scope:<14} · {detail}"), value=value, id=id, compact=True)

    def render(self) -> Content:
        label = self.label.stylize_before(self.get_visual_style("toggle--label"))
        return Content.assemble("● " if self.value else "○ ", label)


class _FolderSuggester(Suggester):
    """Complete the current directory component without blocking the UI."""

    async def get_suggestion(self, value: str) -> str | None:
        folder, prefix = os.path.split(value)
        if not prefix or value.startswith(("//", "\\\\")):
            return None

        def match() -> str | None:
            key = os.path.normcase(prefix)
            try:
                with os.scandir(Path(folder).expanduser()) as entries:
                    for entry in entries:
                        if os.path.normcase(entry.name).startswith(key) and entry.is_dir():
                            return value[:-len(prefix)] + entry.name + os.sep
            except (OSError, RuntimeError, ValueError):
                return None
            return None

        return await asyncio.to_thread(match)


class _Folders(DirectoryTree):
    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        return (path for path in paths if path.is_dir())


class _ExportFolder(ModalScreen[Path | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    _ExportFolder {
        align: center middle;
        background: $background 65%;
        Vertical { width: 66; max-width: 96%; height: 75%; border: round $primary; background: $surface; padding: 0 1; }
        Horizontal { height: 1; margin-top: 1; }
        Button { min-width: 0; margin-right: 1; padding: 0 1; }
    }
    """

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self._folder = folder

    def compose(self) -> ComposeResult:
        with Vertical() as panel:
            panel.border_title = "Export folder"
            yield _Folders(self._folder, id="export-folders")
            with Horizontal():
                yield Button("Use folder", variant="primary", id="export-use-folder", compact=True)
                yield Button("Up", id="export-up", compact=True)
                yield Button("Cancel", id="export-folder-cancel", compact=True)

    @on(Button.Pressed, "#export-up")
    def _up(self) -> None:
        tree = self.query_one(_Folders)
        tree.path = Path(tree.path).parent
        tree.focus()

    @on(Button.Pressed, "#export-use-folder")
    def _choose(self) -> None:
        tree = self.query_one(_Folders)
        node = tree.cursor_node
        self.dismiss(node.data.path if node and node.data else Path(tree.path))

    @on(Button.Pressed, "#export-folder-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ExportModal(ModalScreen):
    """Export a captured buffer or explicitly re-read its full query result."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ExportModal {
        align: center middle;
        background: $background 65%;
        #export-dialog {
            width: 66;
            max-width: 96%;
            height: auto;
            max-height: 100%;
            border: round $primary;
            background: $surface;
            padding: 0 1;
        }
        #export-form { height: auto; max-height: 70vh; scrollbar-size-vertical: 1; }
        Horizontal { height: 1; }
        #export-destination { height: 3; align-vertical: middle; }
        #export-path {
            width: 1fr; height: 3; background: $background; padding: 0 1; color: $text;
            border: round $foreground 55%; border-title-style: bold; border-title-color: $text;
        }
        #export-path:focus { border: round $accent; border-title-color: $accent; }
        #export-path > .input--placeholder { color: $text-muted; }
        #export-browse { margin: 1 0 0 1; }
        #export-options { margin-top: 1; }
        #export-options > Static { width: auto; margin-right: 1; }
        #export-format { width: 14; margin-right: 2; }
        #export-headings { height: 1; padding: 0; border: none; margin-right: 1; }
        #export-headings:focus { background: $primary 35%; }
        #export-scope { height: auto; }
        #export-scope RadioButton { height: 1; }
        #export-scope RadioButton.-on { text-style: bold; color: $text-success; }
        #export-scope:focus RadioButton.-selected > .toggle--label { text-style: underline; }
        #export-scope:blur RadioButton.-selected > .toggle--label { background: transparent; }
        #export-scope #export-full, #export-message, #export-summary.rerun { color: $text-warning; }
        #export-feedback { height: 2; scrollbar-size-vertical: 1; }
        #export-feedback.message #export-summary { display: none !important; }
        #export-buttons { margin-top: 1; }
        #export-dialog.full #export-buttons { margin-top: 0; }
        Button { min-width: 0; margin-right: 1; padding: 0 1; line-pad: initial; }
        #export-save, #export-overwrite { text-style: bold; }
        #export-message, #export-overwrite { display: none; }
    }
    """

    def __init__(self, snapshot: ResultSnapshot, *, session: Session | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.snapshot = snapshot
        self._session = session
        self._confirmation: _ExportRequest | None = None
        self._busy = False

    def _can_export_full(self) -> bool:
        session = self._session
        return (session is not None and not session.busy and session.has_result_source(self.snapshot.page)
                and not session.tx_state().open)

    def compose(self) -> ComposeResult:
        from .settings import binding_tooltip

        with Vertical(id="export-dialog") as dialog:
            dialog.border_title = "Export results"
            with VerticalScroll(id="export-form", can_focus=False):
                with Horizontal(id="export-destination"):
                    path = Input(placeholder="~/results.csv", id="export-path",
                                 suggester=_FolderSuggester(use_cache=False, case_sensitive=True),
                                 tooltip="Absolute or relative filename · ~ for home · Right to complete a folder")
                    path.border_title = "Export to"
                    yield path
                    yield Button("Browse…", id="export-browse", compact=True, tooltip="Choose destination folder")
                snapshot = self.snapshot
                fields = _quantity(len(snapshot.columns), "field")
                full = self._can_export_full()
                with RadioSet(id="export-scope", compact=True):
                    if full:
                        yield _ExportChoice("Full result", "reruns query · all fields", value=True, id="export-full")
                    if snapshot.selected_columns is not None:
                        yield _ExportChoice("Selected cells", _field_label(snapshot), value=not full, id="export-cells")
                    if snapshot.selected:
                        yield _ExportChoice("Selected rows", f"all {fields} · {_quantity(len(snapshot.selected), 'row')}",
                                            value=not full and snapshot.selected_columns is None, id="export-selected")
                    yield _ExportChoice("Buffered page", f"{_quantity(len(snapshot.rows), 'row')} · all {fields}",
                                        value=not full and not snapshot.selected, id="export-all")
                with Horizontal(id="export-options"):
                    yield Static("Format")
                    yield Select([(fmt.value, fmt) for fmt in ExportFormat], value=ExportFormat.CSV,
                                 allow_blank=False, id="export-format", compact=True)
                    yield Static("Headings")
                    yield Switch(True, animate=False, id="export-headings",
                                 tooltip="Column names · Parquet uses numbered fields when off")
                    yield Static("On", id="export-headings-state")
                with VerticalScroll(id="export-feedback", can_focus=False):
                    yield Static("", id="export-summary", markup=False)
                    yield Static("", id="export-message", markup=False)
            with Horizontal(id="export-buttons"):
                yield Button("Export CSV", variant="primary", id="export-save", compact=True)
                yield Button("Overwrite file", variant="error", id="export-overwrite", compact=True)
                yield Button("Cancel", id="export-cancel", compact=True, tooltip=binding_tooltip(self.BINDINGS, "cancel"))

    def on_mount(self) -> None:
        self._update_summary()
        self.query_one("#export-path", Input).focus()

    @on(events.DescendantFocus, "#export-scope")
    @on(events.DescendantBlur, "#export-scope")
    def _scope_hint(self, event: events.DescendantFocus | events.DescendantBlur) -> None:
        self.query_one("#export-dialog").border_subtitle = (
            "↑↓ move · Space choose" if isinstance(event, events.DescendantFocus) else ""
        )

    @property
    def _format(self) -> ExportFormat:
        return ExportFormat(self.query_one("#export-format", Select).value)

    @property
    def _headings(self) -> bool:
        return self.query_one("#export-headings", Switch).value

    @on(Button.Pressed, "#export-browse")
    async def _browse(self) -> None:
        field = self.query_one("#export-path", Input)
        try:
            path = Path(field.value.strip()).expanduser().absolute()
            directory = await asyncio.to_thread(path.is_dir)
        except (OSError, RuntimeError, ValueError) as exc:
            self._show_error(exc)
            return
        folder = path if directory else path.parent
        name = f"results{self._format.suffix}" if directory else path.name

        def selected(destination: Path | None) -> None:
            if destination is not None:
                field.value = str(destination / name)
            field.focus()

        self.app.push_screen(_ExportFolder(folder), selected)

    @on(Select.Changed, "#export-format")
    def _format_changed(self) -> None:
        self._reset_confirmation()
        field = self.query_one("#export-path", Input)
        suffix = self._format.suffix
        field.placeholder = f"~/results{suffix}"
        path = Path(field.value)
        if path.suffix.lower() != suffix and any(path.suffix.lower() == fmt.suffix for fmt in ExportFormat):
            field.value = field.value[:-len(path.suffix)] + suffix
        self._update_summary()

    @on(Switch.Changed, "#export-headings")
    def _headings_changed(self) -> None:
        self._reset_confirmation()
        self.query_one("#export-headings-state", Static).update("On" if self._headings else "Off")
        self._update_summary()

    def _indices(self) -> _ExportRange | None:
        scope = self.query_one("#export-scope", RadioSet).pressed_button
        assert scope is not None
        if scope.id == "export-full":
            return None
        if scope.id == "export-cells":
            assert self.snapshot.selected_columns is not None
            return _ExportRange(self.snapshot.selected, self.snapshot.selected_columns)
        if scope.id == "export-selected":
            return _ExportRange(self.snapshot.selected, slice(None))
        return _ExportRange(range(len(self.snapshot.rows)), slice(None))

    def _update_summary(self) -> None:
        snapshot = self.snapshot
        save = self.query_one("#export-save", Button)
        indices = self._indices()
        summary = self.query_one("#export-summary", Static)
        summary.set_class(indices is None, "rerun")
        self.query_one("#export-dialog").set_class(indices is None, "full")
        if indices is None:
            save.label = "Rerun and export"
            summary.display = snapshot.page is not None and snapshot.page.source.kind == "d1-live"
            summary.update("D1: use a unique ORDER BY for stable pages." if summary.display else "")
            return
        summary.display = True
        count = len(indices.rows)
        selected = indices.columns == snapshot.selected_columns
        width = indices.columns.stop - indices.columns.start if selected else len(snapshot.columns)
        save.label = f"Export {count:,} × {width:,}" if count else "Export"
        if count:
            fields = _quantity(width, "field")
            if selected:
                fields += f" · {_field_label(snapshot)}"
            else:
                fields = f"all {fields}"
            text = f"{_quantity(count, 'row')} × {fields}\nQuery not rerun."
        else:
            if self._format is ExportFormat.PARQUET:
                text = "Schema only. Query not rerun."
            else:
                text = "Headers only. Query not rerun." if self._headings else "No rows. Query not rerun."
        if snapshot.page and snapshot.page.offset:
            text += f" Current page only, at offset {snapshot.page.offset:,}."
        elif snapshot.total > len(snapshot.rows):
            text += " More rows exist beyond this buffer."
        summary.update(text)

    @on(RadioSet.Changed, "#export-scope")
    def _scope_changed(self) -> None:
        self._reset_confirmation()
        self._update_summary()

    @on(Input.Changed, "#export-path")
    def _path_changed(self) -> None:
        self._reset_confirmation()

    def _reset_confirmation(self) -> None:
        self._confirmation = None
        self.query_one("#export-save", Button).display = True
        self.query_one("#export-overwrite", Button).display = False
        self._message("")

    def _message(self, text: str) -> None:
        message = self.query_one("#export-message", Static)
        message.update(text)
        message.display = bool(text)
        feedback = self.query_one("#export-feedback", VerticalScroll)
        feedback.set_class(bool(text), "message")
        feedback.scroll_home(animate=False)
        if text:
            self.call_after_refresh(feedback.scroll_visible, animate=False)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for selector in ("#export-path", "#export-browse", "#export-scope", "#export-format",
                         "#export-headings", "#export-save", "#export-overwrite", "#export-cancel"):
            self.query_one(selector).disabled = busy

    @on(Button.Pressed, "#export-save")
    def _export_pressed(self) -> None:
        self._begin_export(overwrite=False)

    @on(Button.Pressed, "#export-overwrite")
    def _overwrite_pressed(self) -> None:
        self._begin_export(overwrite=True)

    def _begin_export(self, *, overwrite: bool) -> None:
        if self._busy:
            return
        destination = self.query_one("#export-path", Input).value.strip()
        if not destination:
            self._message("Enter an explicit destination path.")
            self.query_one("#export-path", Input).focus()
            return
        fmt = self._format
        try:
            path = Path(destination).expanduser().absolute()
            if not path.name or destination in {"~", ".", ".."} or destination.endswith(("/", os.sep)):
                raise ValueError(f"Include a filename, for example results{fmt.suffix}.")
            if not path.suffix:
                path = path.with_suffix(fmt.suffix)
            elif path.suffix.lower() != fmt.suffix:
                raise ValueError(f"Use a {fmt.suffix} filename for {fmt}.")
        except (OSError, ValueError, RuntimeError) as exc:
            self._show_error(exc)
            return
        request = _ExportRequest(path, self._indices(), fmt, self._headings)
        if overwrite and request != self._confirmation:
            return
        self._set_busy(True)
        self._message(f"Writing {fmt}…")
        self.run_worker(self._export(request, overwrite), name=f"Export {fmt}", exit_on_error=False)

    async def _export(self, request: _ExportRequest, overwrite: bool) -> None:
        path = request.path
        full = request.indices is None
        try:
            if full:
                session = self._session
                assert session is not None
                if session.busy:
                    raise ValueError(f"{session.busy}; wait for it to finish before exporting the full result.")
                if not self._can_export_full():
                    raise ValueError("Full export requires the original connection outside a transaction.")
                session.busy = f"Full {request.format} export running"
            task = asyncio.create_task(asyncio.to_thread(self._write_file, request, overwrite))
            if full:
                # Closing the app cancels the UI worker, not the database thread.
                task.add_done_callback(self._release_connection)
                count = await asyncio.shield(task)
            else:
                count = await task
        except FileExistsError:
            self._confirmation = request
            self.query_one("#export-save", Button).display = False
            replace = self.query_one("#export-overwrite", Button)
            replace.label = "Rerun and overwrite" if full else "Overwrite file"
            replace.display = True
            self._message(f"File already exists. Nothing was written.\n{path}")
        except (OSError, ValueError, csv.Error) as exc:
            self._show_error(exc)
        else:
            self.app.notify(f"Exported {count:,} row(s) to {path}")
            self.dismiss(path)
        finally:
            if self.is_mounted:
                self._set_busy(False)

    def _release_connection(self, task: asyncio.Task) -> None:
        if self._session is not None:
            self._session.busy = ""
        if not task.cancelled():
            task.exception()  # Consume failures even if the dialog was unmounted.

    def _write_file(self, request: _ExportRequest, overwrite: bool) -> int:
        snapshot = self.snapshot
        if snapshot.source_files and request.path.resolve() in snapshot.source_files:
            raise ValueError("Choose a different file. This Parquet file is open as a source.")
        if request.path.is_dir():
            raise ValueError("Include a filename after the folder.")
        with export_file(request.path, request.format, request.headings, overwrite=overwrite) as writer:
            indices = request.indices
            if indices is None:
                assert self._session is not None and snapshot.page is not None
                return self._session.export_result(snapshot.page, writer)
            writer.start(snapshot.columns[indices.columns], snapshot.dtypes[indices.columns])
            writer.writerows(snapshot.rows[index][indices.columns] for index in indices.rows)
            return len(indices.rows)

    def _show_error(self, exc: Exception) -> None:
        message = f"{self._format} export failed: {exc}"
        self._message(message)
        self.app.notify(message, severity="error")

    @on(Button.Pressed, "#export-cancel")
    def action_cancel(self) -> None:
        # A committed write cannot be cancelled halfway by closing its screen.
        if not self._busy:
            self.dismiss(None)
