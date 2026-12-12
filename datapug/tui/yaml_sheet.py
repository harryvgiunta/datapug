"""Flat, path-addressed sheets over an immutable YAML draft."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.geometry import Size
from textual.widgets import DataTable

from datapug.yaml_form import YamlFormDocument, YamlPath


_CONFIG_FILES = {"dbt_project", "profiles", "packages", "dependencies", "package-lock", "selectors"}
_CONTAINERS = {"mapping", "list"}


def _preview(value: str) -> str:
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in value[:160]) + ("…" if len(value) > 160 else "")


@dataclass(frozen=True, slots=True)
class _Row:
    path: YamlPath  # Selected item; never inferred from a label or row number.
    field: YamlPath  # Inline name on an item row, or the test's owning model/column.
    cells: tuple[str, str, str, str]


def _fields(doc: YamlFormDocument, filename: str) -> Iterator[_Row]:
    def visit(path: YamlPath, section: str) -> Iterator[_Row]:
        children = doc.children(path)
        field = path
        if path and isinstance(path[-1], int) and doc.kind(path) == "mapping":
            # Show the identifying scalar on the item row, not twice.
            name = (*path, "name")
            if name in children and doc.kind(name) not in _CONTAINERS:
                field = name
            else:
                field = next((p for p in children if doc.kind(p) not in _CONTAINERS), path)
        key = field[-1] if field else filename
        label = f"#{key + 1}" if isinstance(key, int) else _preview(key) or '""'
        kind = doc.kind(field)
        if kind in _CONTAINERS:
            noun = "field" if kind == "mapping" else "item"
            value = f"{len(children)} {noun}{'' if len(children) == 1 else 's'}"
        else:
            value = _preview(doc.value(field)) or '""'
        yield _Row(path, field, (section, label, value, kind))
        if path:
            group = value if field != path else label
            section = f"{section}.{group}" if section else group
        for child in children:
            if child != field:
                yield from visit(child, section)

    yield from visit((), "")


def _tests(doc: YamlFormDocument) -> Iterator[_Row]:
    """One row per authored test, including a landing cell for each untested target."""
    def named(collection: YamlPath, key: str = "name") -> Iterator[tuple[YamlPath, str]]:
        if collection in doc.children(collection[:-1]) and doc.kind(collection) == "list":
            for path in doc.children(collection):
                field = (*path, key)
                if field in doc.children(path) and doc.kind(field) in {"text", "integer"}:
                    yield path, _preview(doc.value(field))

    def target(owner: YamlPath, model: str, column: str) -> Iterator[_Row]:
        found = False
        for group in doc.children(owner):
            if group[-1] not in {"tests", "data_tests"}:
                continue
            if doc.kind(group) not in {"list", "null"}:
                yield _Row(group, owner, (model, column, "Check list", "Edit in Fields"))
                found = True
            for test in doc.children(group) if doc.kind(group) == "list" else ():
                name, options = doc.test_values(test) or ("Check test", "Edit in Fields")
                yield _Row(test, owner, (model, column, _preview(name), _preview(options)))
                found = True
        if not found:
            yield _Row(owner, owner, (model, column, "—", ""))

    def resource(path: YamlPath, model: str) -> Iterator[_Row]:
        yield from target(path, model, "—")
        for column, name in named((*path, "columns")):
            yield from target(column, model, name)

    for group in ("models", "seeds", "snapshots"):
        for path, model in named((group,)):
            yield from resource(path, model)
            for version, number in named((*path, "versions"), "v"):
                yield from resource(version, f"{model} v{number}")
    for source, prefix in named(("sources",)):
        for table, name in named((*source, "tables")):
            yield from resource(table, f"{prefix}.{name}")


class YamlSheet(DataTable[Text]):
    """A single cursor, with the same document paths in both projections."""

    BINDINGS = [Binding("tab", "step(1)", "Next cell", show=False),
                Binding("shift+tab", "step(-1)", "Previous cell", show=False)]

    def __init__(self) -> None:
        super().__init__(id="yaml-sheet", zebra_stripes=True, cursor_type="cell")
        self.properties = False
        self.has_tests_sheet = False
        self.tests = False
        self._entries: list[_Row] = []
        self._positions: dict[YamlPath, int] = {}

    @property
    def current_path(self) -> YamlPath | None:
        return self._entries[self.cursor_row].path if self._entries else None

    @property
    def current_field(self) -> YamlPath | None:
        return self._entries[self.cursor_row].field if self._entries else None

    @property
    def test_path(self) -> YamlPath | None:
        path = self.current_path
        return path if self.tests and path != self.current_field and path and isinstance(path[-1], int) else None

    def select_path(self, path: YamlPath, column: int = 2) -> None:
        while path and path not in self._positions:
            path = path[:-1]
        self.move_cursor(row=self._positions.get(path, 0), column=column, animate=False)

    def show_document(self, doc: YamlFormDocument | None, filename: str, selection: YamlPath = (), *,
                      tests: bool | None = None, column: int = 2) -> None:
        self.clear(columns=True)
        self._positions.clear()
        self._entries.clear()
        self.properties = Path(filename).stem.casefold() not in _CONFIG_FILES
        if doc is not None and self.properties:
            self._entries.extend(_tests(doc))
        self.has_tests_sheet = bool(self._entries)
        # Source-only catalogs without tests open directly on their editable fields.
        if tests is None:
            tests = any(row.path[0] != "sources" or row.path != row.field for row in self._entries)
        self.tests = tests and self.has_tests_sheet
        if doc is None:
            return
        if not self.tests:
            self._entries = list(_fields(doc, filename))
        labels = ("Model", "Column", "Test", "Options") if self.tests else ("Section", "Field", "Value", "Type")
        for title, width in zip(labels, self._widths(self.size.width)):
            self.add_column(title, width=width)
        for index, row in enumerate(self._entries):
            self._positions[row.path] = index
            self._positions.setdefault(row.field, index)
            self.add_row(*(Text(cell, style="dim" if cell == "—" else "", no_wrap=True, overflow="ellipsis")
                           for cell in row.cells))
        self.select_path(selection, column)

    def _widths(self, width: int) -> tuple[int, int, int, int]:
        # Keep names and tests in view even with the explorer and assistant open.
        space = max(40, width - 8 * self.cell_padding - 2)
        first = min(30, space // 4)
        second = min(28, space // 4)
        last = max(8, space - first - second - min(36, space // 3)) if self.tests else 7
        return first, second, space - first - second - last, last

    def on_resize(self, event: events.Resize) -> None:
        if not self.columns:
            return
        delta = 0
        for column, width in zip(self.ordered_columns, self._widths(event.size.width)):
            delta += width - column.width
            column.width = width
        self.virtual_size = Size(self.virtual_size.width + delta, self.virtual_size.height)
        self._clear_caches()
        self.refresh()

    def on_click(self, event: events.Click) -> None:
        # DataTable normally needs a second click on a newly highlighted cell.
        meta = event.style.meta
        row, column = meta.get("row", -1), meta.get("column", -1)
        if event.button == 1 and 0 <= row < self.row_count and 0 <= column < len(self.columns):
            event.prevent_default()
            self.move_cursor(row=row, column=column, animate=False)
            self.action_select_cursor()

    def action_step(self, direction: int) -> None:
        count = len(self.columns)
        index = self.cursor_row * count + self.cursor_column + direction
        if 0 <= index < self.row_count * count:
            row, column = divmod(index, count)
            self.move_cursor(row=row, column=column, animate=False)
