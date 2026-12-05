"""Directed value edges from the bounded authoring trace, without project reads."""
from __future__ import annotations

from collections import defaultdict, deque
from itertools import islice
from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, OptionList
from textual.widgets.option_list import Option

from datapug.dbt_analysis import ColumnOrigin, DbtAnalysis
from datapug.dbt_index import DbtIndex, DbtResource

if TYPE_CHECKING:
    from .app import DataPugApp


_MAX_EDGES = 8192
_MAX_COLUMNS = 512
_SIDE_ROWS = 64


class ColumnGraph:
    def __init__(self, index: DbtIndex, related: dict[str, DbtAnalysis], roots: tuple[DbtResource, ...]) -> None:
        self.index = index
        self.fields: dict[str, dict[str, str]] = defaultdict(dict)
        self.inputs: dict[ColumnOrigin, dict[ColumnOrigin, None]] = defaultdict(dict)
        self.consumers: dict[ColumnOrigin, dict[ColumnOrigin, None]] = defaultdict(dict)
        self.ambiguous: set[ColumnOrigin] = set()
        self.limited = False
        # Keep declarations even when the SQL projection is only partly understood.
        for resource in roots:
            fields = self.fields[resource.key]
            for col in islice(resource.columns, _MAX_COLUMNS):
                fields[col.name] = col.type
            self.limited |= len(resource.columns) > _MAX_COLUMNS
        for key, result in related.items():
            fields = self.fields[key]
            seen = set()
            for item in result.columns:
                col = item.column
                if col.name in seen:
                    self.ambiguous.add(ColumnOrigin(key, index.resources[key].label, col.name))
                seen.add(col.name)
                fields[col.name] = col.type or fields.get(col.name, '')

        edges = 0
        for key, result in related.items():
            relation = index.resources[key].label
            for item in result.columns:
                node = ColumnOrigin(key, relation, item.column.name)
                if node in self.ambiguous:
                    continue
                for origin in item.origins:
                    if origin in self.ambiguous or origin in self.inputs[node]:
                        continue
                    if edges == _MAX_EDGES:
                        self.limited = True
                        return
                    edges += 1
                    self.inputs[node][origin] = None
                    self.consumers[origin][node] = None
                    if origin.key:
                        self.fields[origin.key].setdefault(origin.column, '')


class ColumnFlow(Vertical):
    """One focus and its adjacent edges; following an edge never expands a recursive tree."""

    class Closed(Message):
        pass

    BINDINGS = [Binding('backspace,left', 'back', 'Back'), Binding('o', 'open_file', 'Open file')]

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__()
        self.ide = ide
        self.graph: ColumnGraph | None = None
        self.center: ColumnOrigin | None = None
        self.history: deque[ColumnOrigin] = deque(maxlen=32)
        self._rows: list[ColumnOrigin | None] = []

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield Button('‹ Back', id='flow-back', compact=True, tooltip='Back one column, then to resources (Backspace)')
            yield Button('Open', id='flow-open', compact=True, tooltip='Open the highlighted authored resource (O)')
        yield OptionList(id='dbt-column-flow', markup=False)

    def reset(self) -> None:
        self.display = False
        self.history.clear()
        self.center = self.graph = None
        self._rows.clear()
        self.query_one(OptionList).clear_options()

    def show_column(self, graph: ColumnGraph, center: ColumnOrigin) -> None:
        self.graph, self.center = graph, center
        self.display = True
        inputs = graph.inputs.get(center, {})
        consumers = graph.consumers.get(center, {})
        loop = center in inputs
        options: list[Option] = []
        self._rows.clear()

        def add(label: Text | str, node: ColumnOrigin | None = None) -> None:
            options.append(Option(label, disabled=node is None))
            self._rows.append(node)

        def heading(role: str, count: int) -> str:
            return f'{role} · {count}' if count else f'No traced {role.lower()}'

        def branch(neighbors: dict[ColumnOrigin, None], count: int, incoming: bool) -> None:
            shown = 0
            for other in neighbors:
                if other == center:
                    continue
                if shown == _SIDE_ROWS:
                    add(f'│  … {count - shown} not shown')
                    break
                glyph = ('╭─' if shown == 0 else '├─') if incoming else ('╰→' if shown + 1 == count else '├→')
                row = label(glyph, other)
                if other in (consumers if incoming else inputs):
                    row.append(' · cycle')
                add(row, other)
                shown += 1

        def label(glyph: str, node: ColumnOrigin) -> Text:
            return Text.assemble((glyph + ' ', 'bold'), (node.column, 'bold'), ' · ', node.relation)

        before, after = len(inputs) - int(loop), len(consumers) - int(loop)
        add(heading('Inputs', len(inputs)))
        branch(inputs, before, True)
        middle = len(options)
        focus = label('▼', center)
        if loop:
            focus.append(' · self-reference')
        if center in graph.ambiguous:
            focus.append(' · ambiguous output name')
        add(focus, center)
        branch(consumers, after, False)
        add(heading('Consumers', len(consumers)))
        listing = self.query_one(OptionList)
        listing.set_options(options)
        listing.highlighted = middle
        listing.focus()
        self._update_open()

    def _highlighted_node(self) -> ColumnOrigin | None:
        position = self.query_one(OptionList).highlighted
        return self._rows[position] if position is not None and position < len(self._rows) else None

    def _resource(self) -> DbtResource | None:
        node = self._highlighted_node()
        return self.graph.index.resources.get(node.key) if self.graph and node else None

    @on(OptionList.OptionHighlighted)
    def _update_open(self) -> None:
        resource = self._resource()
        self.query_one('#flow-open', Button).disabled = not (resource and resource.path)

    @on(OptionList.OptionSelected)
    def _follow(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if (not self.graph or not self.center or not self.ide.dbt_authoring.current
                or event.option_index >= len(self._rows)
                or event.option_list.get_option_at_index(event.option_index) is not event.option):
            return
        node = self._rows[event.option_index]
        if node == self.center:
            self.action_open_file()
        elif node is not None:
            self.history.append(self.center)
            self.show_column(self.graph, node)

    @on(Button.Pressed, '#flow-open')
    def action_open_file(self) -> None:
        resource = self._resource()
        if resource and resource.path and self.ide.dbt_authoring.current:
            self.ide.open_dbt_file(self.ide._dbt_home, resource.path, row=resource.row)

    @on(Button.Pressed, '#flow-back')
    def action_back(self) -> None:
        if self.graph and self.history:
            self.show_column(self.graph, self.history.pop())
        else:
            self.post_message(self.Closed())
