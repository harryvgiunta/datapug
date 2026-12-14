"""Native, viewport-sized lineage drawing over cached graph metadata."""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from heapq import nsmallest
from itertools import islice
from math import ceil, floor
import re
from time import monotonic
from types import MappingProxyType
from typing import Self

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.geometry import Size
from textual.message import Message
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

from datapug.dbt_lineage import (
    ColumnTrace, GraphSelectionScope, LineageGraph, compact_type, layer_badge,
    parse_selector_expression, selector_excludes_node, selector_with_exclusions,
    selector_without_exclusion, selector_without_exclusions,
)
from datapug.keybindings import key_label
from datapug.line_patch import LinePatch
from datapug.lineage_diff import LineageImpactReport, NodeDiffStatus
from datapug.lineage_layout import Cubic, GraphLayout, NodeBox, layout_graph, route_edge
from datapug.lineage_positions import LineagePositions
from datapug.shadow_git import FileDiff
from datapug.yaml_review import EntryKey
from .lineage_details import GraphInspector
from .lineage_explore import (
    FILTERS, Neighborhood, TraceReview, matching_nodes, operation_label, port_label, transformation_detail,
)
from .model_badges import EMPTY_BADGES, WorkspaceModelBadges, staged_yaml_entries
from .pending_edits import ReviewButton
from .query_toolbar import QueryActions


class _ViewMenu(QueryActions):
    LIST_ID = 'lineage-view-options'
    MENU_TITLE = 'View · graph only'


class _ApplyAIButton(ReviewButton[dict[str, LinePatch]]):
    def press(self) -> Self:
        if self.patch and not self.disabled and self.is_on_screen:
            self.post_message(LineageCanvas.ApplyRequested(self.patch))
        return self


def _ellipsis(value: str, width: int) -> str:
    if cell_len(value) <= width:
        return value
    result = ''
    for character in value:
        if cell_len(result) + cell_len(character) >= width:
            break
        result += character
    return result + '…' if width > 0 else ''


_SELECTOR_PARTS = re.compile(r'^(\s*\d*\+?)(.*?)(\+?\d*\s*)$')


@dataclass(frozen=True)
class _ProjectMatch:
    kind: str       # 'source', 'model', 'test', 'column', etc.
    key: str        # graph node key (in nodes or test_nodes)
    column: str     # non-empty for column matches
    insert: str     # selector token for #lineage-selector
    label: str      # display string in OptionList


class _SelectorInput(Input):
    """Top lineage selector/search bar with project intellisense navigation."""

    def _canvas(self) -> LineageCanvas | None:
        for ancestor in self.ancestors:
            if isinstance(ancestor, LineageCanvas):
                return ancestor
        return None

    def on_key(self, event: events.Key) -> None:
        canvas = self._canvas()
        if canvas is None:
            return
        options = canvas.query_one('#lineage-selector-results', OptionList)
        if event.key in {'up', 'down'} and options.display and options.option_count:
            options.highlighted = ((options.highlighted or 0) + (1 if event.key == 'down' else -1)) % options.option_count
            canvas._selector_navigated = True
            event.stop()
            event.prevent_default()
        elif event.key == 'tab' and options.display and options.option_count:
            canvas._choose_selector_match(options.highlighted, apply=False)
            event.stop()
            event.prevent_default()
        elif event.key == 'escape':
            if options.display:
                canvas._hide_selector_results()
            else:
                canvas.focus_view()
            event.stop()
            event.prevent_default()


class _SearchInput(Input):
    def on_key(self, event: events.Key) -> None:
        canvas = self.parent
        if not isinstance(canvas, LineageCanvas):
            return
        if event.key in {'up', 'down'}:
            options = canvas.query_one('#lineage-search-results', OptionList)
            if options.option_count:
                options.highlighted = ((options.highlighted or 0) + (1 if event.key == 'down' else -1)) % options.option_count
            event.stop()
            event.prevent_default()
        elif event.key == 'escape':
            canvas.close_search()
            event.stop()
            event.prevent_default()


class _HopBar(Widget, can_focus=True):
    """Show linear provenance as a chain; page actual edges at branches/cycles."""
    BINDINGS = [Binding('left,h', 'step(-1)', 'Previous edge'), Binding('right,l', 'step(1)', 'Next edge'),
                Binding('enter', 'endpoint(1)', 'Target'), Binding('shift+enter', 'endpoint(0)', 'Source')]
    DEFAULT_CSS = '_HopBar { height: 2; width: 1fr; color: $text; }'

    def __init__(self, canvas: LineageCanvas) -> None:
        super().__init__(id='lineage-hops')
        self.canvas = canvas
        self.position = 0
        self._trace: ColumnTrace | None = None
        self._chain: tuple[tuple[str, str], ...] = ()
        self._edges = ()
        self._labels: tuple[str, ...] = ()
        self._chain_width = 0
        self._hits: list[tuple[int, int, str, str, int]] = []

    def _label(self, key: str, column: str) -> str:
        graph = self.canvas.graph
        assert graph is not None
        return port_label(graph, key, column)

    def _prepare(self) -> None:
        trace = self.canvas.trace
        if trace is self._trace:
            return
        self._trace = trace
        self._chain, self._edges, self._labels = (), (), ()
        self._chain_width = 0
        self._hits.clear()
        if not trace or not trace.edges:
            return
        self._edges = trace.edges
        outgoing, incoming = {}, set()
        for edge in trace.edges:
            source, target = (edge.source_model, edge.source_col), (edge.target_model, edge.target_col)
            if source in outgoing or target in incoming:
                return
            outgoing[source] = (target, edge)
            incoming.add(target)
        starts = outgoing.keys() - incoming
        if len(starts) != 1:
            return
        current = next(iter(starts))
        chain_nodes, chain_edges = [current], []
        visited = {current}
        while current in outgoing:
            target, edge = outgoing[current]
            if target in visited:
                return
            visited.add(target)
            chain_nodes.append(target)
            chain_edges.append(edge)
            current = target
        if len(chain_edges) != len(trace.edges):
            return
        self._chain, self._edges = tuple(chain_nodes), tuple(chain_edges)
        self._labels = tuple(self._label(key, column) for key, column in self._chain)
        self._chain_width = sum(map(cell_len, self._labels)) + 3 * (len(self._labels) - 1)

    def follow_cursor(self, *, initial: bool = False) -> None:
        """Show the incoming transformation at the cursor without re-rooting the trace."""
        self._prepare()
        if not self._edges or (initial and self._chain):
            return
        port = self.canvas.focused_key, self.canvas.selected_column
        if not self._trace or port not in self._trace.columns:
            return
        outgoing = None
        for i, edge in enumerate(self._edges):
            if (edge.target_model, edge.target_col) == port:
                self.position = i
                break
            if outgoing is None and (edge.source_model, edge.source_col) == port:
                outgoing = i
        else:
            if outgoing is not None:
                self.position = outgoing
        self.refresh()

    def render(self) -> Text:
        self._prepare()
        self._hits.clear()
        trace, graph = self.canvas.trace, self.canvas.graph
        if not trace or not graph:
            return Text('')
        if not trace.edges:
            self.tooltip = None
            return Text('No indexed value edges · model links are not column evidence')
        self.position %= len(self._edges)
        edge = self._edges[self.position]
        detail = transformation_detail(edge)
        target = graph.node(edge.target_model)
        if target.path:
            detail += f' · {target.path}'
        self.tooltip = Content(f'{graph.node(edge.source_model).full_name}.{edge.source_col} → '
                               f'{graph.node(edge.target_model).full_name}.{edge.target_col}\n{detail}')
        if self._chain:
            whole = self._chain_width <= self.size.width
            start = 0 if whole else self.position
            line = '' if start == 0 else '‹ '
            limit = self.size.width if whole else max(0, self.size.width - 2)
            label_width = self.size.width if whole else max(1, (limit - cell_len(line) - 3) // 2)
            end = start
            for position in range(start, len(self._chain)):
                label = _ellipsis(self._labels[position], label_width)
                separator = ' → ' if position > start else ''
                if cell_len(line) + cell_len(separator) + cell_len(label) > limit:
                    break
                line += separator
                left = cell_len(line)
                line += label
                key, column = self._chain[position]
                self._hits.append((left, cell_len(line), key, column, position))
                end = position + 1
            if end < len(self._chain):
                line += ' ›'
        else:
            line = ''
            width = max(1, (self.size.width - cell_len(line) - 3) // 2)
            for position, (key, column) in enumerate(((edge.source_model, edge.source_col),
                                                     (edge.target_model, edge.target_col))):
                if position:
                    line += ' → '
                left = cell_len(line)
                line += _ellipsis(self._label(key, column), width)
                self._hits.append((left, cell_len(line), key, column, position))
        counter = f'Edge {self.position + 1}/{len(self._edges)}'
        return Text(line + '\n' + _ellipsis(f'{counter} · {detail}', self.size.width))

    def action_step(self, direction: int) -> None:
        self._prepare()
        if self._edges:
            self.position = (self.position + direction) % len(self._edges)
            self.refresh()

    def _visit(self, key: str, column: str) -> None:
        # A port can belong to several edges. Keep the explicitly paged edge
        # so both endpoint actions still refer to the same hop.
        position = self.position
        self.canvas.focus_hop(key, column)
        self.position = position

    def action_endpoint(self, target: int) -> None:
        self._prepare()
        if self._edges:
            edge = self._edges[self.position % len(self._edges)]
            self._visit(edge.target_model if target else edge.source_model,
                        edge.target_col if target else edge.source_col)

    def on_click(self, event: events.Click) -> None:
        self._prepare()
        if event.button == 1 and event.y == 0:
            for left, right, key, column, position in self._hits:
                if left <= event.x < right:
                    if self._chain:
                        self.position = max(0, position - 1)
                        self.refresh()
                    self._visit(key, column)
                    break
            event.stop()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        self._prepare()
        graph = self.canvas.graph
        if graph and self._edges:
            for left, right, key, column, position in self._hits:
                if event.y == 0 and left <= event.x < right:
                    edge = self._edges[max(0, position - 1)] if self._chain else self._edges[self.position]
                    self.tooltip = Content(f'{graph.node(key).full_name}.{column}\n{transformation_detail(edge)}')
                    break


class DagView(ScrollView, can_focus=True):
    """Pan/zoom camera and clipped Braille curves, with no virtual graph bitmap."""
    COMPONENT_CLASSES = {'dag-card', 'dag-focus', 'dag-muted', 'dag-edge', 'dag-pred-edge', 'dag-succ-edge',
                         'dag-trace', 'dag-trace-edge',
                         'dag-source', 'dag-staging', 'dag-intermediate', 'dag-mart', 'dag-test',
                         'dag-diff-added', 'dag-diff-modified', 'dag-diff-deleted', 'dag-diff-impacted',
                         'dag-run-fail', 'dag-ai-pending', 'dag-apply', 'dag-branch-diff',
                         'dag-multi-select', 'dag-scope-selected', 'dag-scope-excluded', 'dag-scope-indirect'}
    DEFAULT_CSS = """
    DagView {
        height: 1fr; min-height: 3; background: $surface;
        overflow: scroll scroll; scrollbar-size: 1 1;
    }
    DagView .dag-card { color: $text; background: $surface; }
    DagView .dag-focus { color: $primary; text-style: bold; }
    DagView .dag-muted { color: $text-muted 32%; text-style: dim; }
    DagView .dag-edge { color: $text-muted 65%; }
    DagView .dag-pred-edge { color: #4ade80; text-style: bold; }
    DagView .dag-succ-edge { color: #fbbf24; text-style: bold; }
    DagView .dag-trace { color: $text-success; text-style: bold underline; }
    DagView .dag-trace-edge { color: #38bdf8; text-style: bold; }
    DagView:light .dag-pred-edge { color: #059669; text-style: bold; }
    DagView:light .dag-succ-edge { color: #d97706; text-style: bold; }
    DagView:light .dag-trace-edge { color: #0284c7; text-style: bold; }
    DagView .dag-source { color: $success; }
    DagView .dag-staging { color: $primary; }
    DagView .dag-intermediate { color: $secondary; }
    DagView .dag-mart { color: $warning; }
    DagView .dag-test { color: $warning; }
    DagView .dag-diff-added { color: #22c55e; text-style: bold; }
    DagView .dag-diff-modified { color: #f59e0b; text-style: bold; }
    DagView .dag-diff-deleted { color: #ef4444; text-style: bold; }
    DagView .dag-diff-impacted { color: #c084fc; text-style: bold; }
    DagView .dag-run-fail { color: #ef4444; text-style: bold; }
    DagView .dag-ai-pending { color: #38bdf8; text-style: bold; }
    DagView .dag-apply { color: $text-success; background: $success 20%; text-style: bold; }
    DagView .dag-branch-diff { color: #a78bfa; text-style: bold; }
    DagView .dag-multi-select { color: #38bdf8; text-style: bold; }
    DagView .dag-scope-selected { color: #22c55e; text-style: bold; }
    DagView .dag-scope-excluded { color: #f87171; text-style: strike; }
    DagView .dag-scope-indirect { color: #fbbf24; text-style: bold; }
    DagView:light .dag-ai-pending { color: #0284c7; text-style: bold; }
    DagView:light .dag-branch-diff { color: #7c3aed; text-style: bold; }
    """
    BINDINGS = [
        Binding('left,h', 'navigate(-1,0)', 'Upstream', show=False, id='lineage_nav_left'),
        Binding('right,l', 'navigate(1,0)', 'Downstream', show=False, id='lineage_nav_right'),
        Binding('up,k', 'navigate(0,-1)', 'Previous', show=False, id='lineage_nav_up'),
        Binding('down,j', 'navigate(0,1)', 'Next', show=False, id='lineage_nav_down'),
        Binding('shift+left', 'pan(-8,0)', 'Pan left', show=False, id='lineage_pan_left'),
        Binding('shift+right', 'pan(8,0)', 'Pan right', show=False, id='lineage_pan_right'),
        Binding('shift+up', 'pan(0,-4)', 'Pan up', show=False, id='lineage_pan_up'),
        Binding('shift+down', 'pan(0,4)', 'Pan down', show=False, id='lineage_pan_down'),
        Binding('plus,equals', 'zoom(1.2)', 'Zoom in', show=False, id='lineage_zoom_in'),
        Binding('minus', 'zoom(0.833333333333)', 'Zoom out', show=False, id='lineage_zoom_out'),
        Binding('0', 'reset', 'Reset', id='lineage_zoom_reset'), Binding('f', 'fit', 'Fit', id='lineage_fit'),
        Binding('c', 'columns', 'Columns', id='lineage_columns'), Binding('t', 'trace', 'Trace', id='lineage_trace'),
        Binding('i', 'inspector', 'Node inspector', id='lineage_inspector'),
        Binding('z', 'isolate', 'Focus node / back', id='lineage_isolate'),
        Binding('u', "branch('upstream')", 'Toggle upstream', id='lineage_upstream'),
        Binding('d', "branch('downstream')", 'Toggle downstream', id='lineage_downstream'),
        Binding('space', 'toggle_select', 'Multi-select', id='lineage_toggle_select'),
        Binding('x', 'exclude_node', 'Exclude from selector', id='lineage_exclude_node'),
        Binding('escape', 'clear_trace', 'Clear trace / close lineage', id='lineage_escape'),
        Binding('slash', 'search', 'Search', id='lineage_search'),
        Binding('w', 'view_menu', 'Graph view', id='lineage_view'),
        Binding('r', 'review_trace', 'Review traced models', id='lineage_review_trace'),
        Binding('enter', 'open(False)', 'Open', id='lineage_open'),
        Binding('shift+enter', 'open(True)', 'Open split', id='lineage_open_split'),
        Binding('shift+f10,m', 'menu', 'Actions', id='lineage_menu'),
        Binding('a', 'column_menu', 'Column actions', show=False, id='lineage_column_menu'),
    ]

    def __init__(self, canvas: LineageCanvas) -> None:
        super().__init__(id='lineage-dag')
        self.canvas = canvas
        self.zoom = 1.0
        self.camera_x = 0.0
        self.camera_y = 0.0
        self._scroll_origin = (0.0, 0.0)
        self._syncing_camera = False
        self._bounds_revision = -1
        self._graph_bounds: tuple[float, float, float, float] | None = None
        self._frame: list[Strip] = []
        self._frame_key: tuple = ()
        self._adj_cache: tuple[int, dict[str, list[str]], dict[str, list[str]]] | None = None
        self._focus_cache: tuple[int, str, set[str], set[str]] | None = None
        self._drag: tuple[int, int] | None = None
        self._drag_node = ''
        self._dragged = False
        self._click_node = ''
        # Screen coordinates survive camera changes. None denotes keyboard navigation.
        self._column_hover: tuple[int, int] | None = None
        self._column_marker: tuple[int, int] | None = None
        self._pressed_column: tuple[str, str] | None = None
        self._pressed_apply: LineageCanvas.ApplyRequested | None = None
        self._footer_hits: dict[str, list[tuple[int, int, str]]] = {}
        self.rendered_nodes: tuple[str, ...] = ()
        self.rendered_edges = 0

    def invalidate(self) -> None:
        self._sync_camera_scroll()
        self._frame_key = ()
        self.refresh()

    def _sync_camera_scroll(self) -> None:
        viewport = self.scrollable_content_region.size
        if not self.is_mounted or not viewport:
            return
        if self._bounds_revision != self.canvas._layout_revision:
            self._bounds_revision = self.canvas._layout_revision
            layout = self.canvas.graph_layout
            self._graph_bounds = None
            if layout and layout.boxes:
                left = min(box.x for box in layout.boxes.values())
                top = min(box.y for box in layout.boxes.values())
                right = max(box.x + box.width for box in layout.boxes.values())
                bottom = max(box.y + box.height for box in layout.boxes.values())
                for x1, y1, x2, y2 in self.canvas._route_bounds:
                    left, top = min(left, x1), min(top, y1)
                    right, bottom = max(right, x2), max(bottom, y2)
                self._graph_bounds = left - 2, top - 2, right + 2, bottom + 2
        self._syncing_camera = True
        try:
            if self._graph_bounds is None:
                self._scroll_origin = (0.0, 0.0)
                self.virtual_size = viewport
            else:
                left, top, right, bottom = self._graph_bounds
                # Half a viewport of padding lets edge nodes be centered without
                # allowing the camera to drift indefinitely into empty space.
                self._scroll_origin = (left - viewport.width / (2 * self.zoom),
                                       top - viewport.height / (2 * self.zoom))
                self.virtual_size = Size(ceil((right - left) * self.zoom) + viewport.width,
                                         ceil((bottom - top) * self.zoom) + viewport.height)
            self._scroll_update(self.virtual_size)
            x, y = self._scroll_origin
            self.camera_x = min(max(self.camera_x, x), x + self.max_scroll_x / self.zoom)
            self.camera_y = min(max(self.camera_y, y), y + self.max_scroll_y / self.zoom)
            self.scroll_to((self.camera_x - x) * self.zoom, (self.camera_y - y) * self.zoom,
                           animate=False)
        finally:
            self._syncing_camera = False

    def watch_scroll_x(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_x(old_value, new_value)
        if not self._syncing_camera:
            self.camera_x = self._scroll_origin[0] + new_value / self.zoom
            self._frame_key = ()
            self.refresh()

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if not self._syncing_camera:
            self.camera_y = self._scroll_origin[1] + new_value / self.zoom
            self._frame_key = ()
            self.refresh()

    def on_resize(self) -> None:
        self.invalidate()

    def world_to_screen(self, x: float, y: float) -> tuple[float, float]:
        return (x - self.camera_x) * self.zoom, (y - self.camera_y) * self.zoom

    def screen_to_world(self, x: float, y: float) -> tuple[float, float]:
        return x / self.zoom + self.camera_x, y / self.zoom + self.camera_y

    def _port_row(self, box: NodeBox, relative_row: float) -> int:
        """Rasterize row centers, the same coordinates used by column-edge ports."""
        return floor((box.y + relative_row - self.camera_y) * self.zoom)

    def _screen_box(self, box: NodeBox) -> tuple[int, int, int, int]:
        left = floor((box.x - self.camera_x) * self.zoom)
        top = self._port_row(box, 0.5)
        bottom = self._port_row(box, box.height - 0.5)
        return left, top, max(1, round(box.width * self.zoom)), max(1, bottom - top + 1)

    def center_node(self, key: str) -> None:
        layout = self.canvas.graph_layout
        size = self.scrollable_content_region.size
        if layout and key in layout.boxes:
            box = layout.boxes[key]
            self.camera_x = box.x + box.width / 2 - size.width / (2 * self.zoom)
            target_y = box.y + min(box.height / 2, size.height / (4 * self.zoom))
            if key == self.canvas.focused_key and self.canvas.selected_column and self.canvas.graph:
                position = next((i for i, column in enumerate(self.canvas.graph.node(key).columns)
                                 if column.name == self.canvas.selected_column), None)
                if position is not None and key in self.canvas.effective_expanded:
                    target_y = box.y + position + 1.5
            self.camera_y = target_y - size.height / (2 * self.zoom)
            self.invalidate()

    def action_pan(self, dx: float, dy: float) -> None:
        self.camera_x += dx / self.zoom
        self.camera_y += dy / self.zoom
        self.invalidate()

    def zoom_at(self, factor: float, x: float | None = None, y: float | None = None) -> None:
        size = self.scrollable_content_region.size
        x = size.width / 2 if x is None else x
        y = size.height / 2 if y is None else y
        wx, wy = self.screen_to_world(x, y)
        self.zoom = min(2.5, max(0.15, self.zoom * factor))
        self.camera_x, self.camera_y = wx - x / self.zoom, wy - y / self.zoom
        self.invalidate()
        self.canvas.update_status()

    def action_zoom(self, factor: float) -> None:
        self.zoom_at(factor)

    def action_reset(self) -> None:
        self.zoom = 1.0
        self.center_node(self.canvas.focused_key)
        self.canvas.update_status()

    def action_fit(self) -> None:
        layout = self.canvas.graph_layout
        size = self.scrollable_content_region.size
        if layout and layout.boxes:
            if self.canvas._box_offsets:
                min_x = min(box.x for box in layout.boxes.values()) - 2.0
                min_y = min(box.y for box in layout.boxes.values()) - 2.0
                max_x = max(box.x + box.width for box in layout.boxes.values()) + 2.0
                max_y = max(box.y + box.height for box in layout.boxes.values()) + 2.0
                span_w, span_h = max(1.0, max_x - min_x), max(1.0, max_y - min_y)
                self.zoom = min(1.0, max(0.15, min((size.width - 2) / span_w, (size.height - 2) / span_h)))
                self.camera_x = min_x + (span_w - size.width / self.zoom) / 2
                self.camera_y = min_y + (span_h - size.height / self.zoom) / 2
                if span_w * self.zoom > size.width or span_h * self.zoom > size.height:
                    self.center_node(self.canvas.focused_key)
            else:
                self.zoom = min(1.0, max(0.15, min((size.width - 2) / max(1, layout.width),
                                                  (size.height - 2) / max(1, layout.height))))
                self.camera_x = (layout.width - size.width / self.zoom) / 2
                self.camera_y = (layout.height - size.height / self.zoom) / 2
                if layout.width * self.zoom > size.width or layout.height * self.zoom > size.height:
                    self.center_node(self.canvas.focused_key)
            self.invalidate()
            self.canvas.update_status()

    def action_navigate(self, horizontal: int, vertical: int) -> None:
        canvas, layout = self.canvas, self.canvas.graph_layout
        if not canvas.graph or not layout or canvas.focused_key not in layout.boxes:
            return
        key = canvas.focused_key
        self._column_hover = None
        if horizontal:
            choices = [target if horizontal > 0 else source for source, target in layout.edges
                       if (source if horizontal > 0 else target) == key]
            # Follow the exact port first. A model can consume the same value
            # twice, and the first column on the next card may be a different path.
            paths = {}
            if canvas.trace:
                adjacent = {}
                for edge in canvas.trace.edges:
                    source = edge.source_model, edge.source_col
                    target = edge.target_model, edge.target_col
                    if horizontal < 0:
                        source, target = target, source
                    if source[0] == key and target[0] in layout.boxes:
                        adjacent.setdefault(target[0], target[1])
                        if source[1] == canvas.selected_column:
                            paths.setdefault(target[0], target[1])
                paths = paths or adjacent
            if paths or choices:
                current = layout.boxes[key]
                target_key = min(paths or choices, key=lambda item: (abs(layout.boxes[item].y - current.y), item))
                if paths:
                    canvas.focus_hop(target_key, paths[target_key])
                else:
                    canvas.focus_node(target_key)
        elif key in canvas.effective_expanded and canvas.graph.node(key).columns:
            columns = canvas.graph.node(key).columns
            position = next((i for i, column in enumerate(columns) if column.name == canvas.selected_column),
                            -1 if vertical > 0 else 0)
            position = (position + vertical) % len(columns)
            canvas.selected_column = columns[position].name
            canvas.hops.follow_cursor()
            canvas.inspector.sync()
            row = (layout.boxes[key].y + position + 1.5 - self.camera_y) * self.zoom
            if not 1 <= row < self.scrollable_content_region.height - 1:
                self.center_node(key)
            self.invalidate()
        else:
            siblings = layout.ranks[layout.boxes[key].rank]
            target_key = siblings[(siblings.index(key) + vertical) % len(siblings)]
            canvas.focus_node(target_key)

    def action_view_menu(self) -> None:
        self.canvas.open_view_menu()

    def action_review_trace(self) -> None:
        self.canvas.request_review()

    def action_inspector(self) -> None:
        self.canvas.toggle_inspector()

    def action_isolate(self) -> None:
        self.canvas.toggle_focus()

    def action_branch(self, direction: str) -> None:
        self.canvas.toggle_branch(direction)

    def action_columns(self) -> None:
        self._column_hover = None
        self.canvas.toggle_columns()

    def action_trace(self) -> None:
        canvas = self.canvas
        if canvas.trace:
            canvas.clear_trace()
        elif canvas.selected_column:
            canvas.show_trace(canvas.focused_key, canvas.selected_column)

    def action_clear_trace(self) -> None:
        if self.canvas.trace is not None or self.canvas.selected_column:
            self.canvas.clear_trace()
        elif self.canvas.inspector.display:
            self.canvas.toggle_inspector()
        elif self.canvas.neighborhood:
            self.canvas.toggle_focus()
        elif self.canvas.filters:
            self.canvas.toggle_filter('clear')
        else:
            self.canvas.action_close()

    def action_search(self) -> None:
        self.canvas.open_search()

    def action_open(self, split: bool = False) -> None:
        if self.canvas.graph and self.canvas.focused_key:
            self.canvas.post_message(LineageCanvas.OpenNode(self.canvas.focused_key, split))

    def action_menu(self, anchor: tuple[int, int] | None = None) -> None:
        if self.canvas.graph and self.canvas.focused_key:
            self.canvas.post_message(LineageCanvas.ActionRequested(self.canvas.focused_key, 'menu', anchor))

    def _column_actions_enabled(self, key: str) -> bool:
        graph = self.canvas.graph
        if not graph or key not in self.canvas.effective_expanded or self.zoom < 0.8:
            return False
        node = graph.node(key)
        return node.kind == 'model' and bool(node.path) and node.package in ('', graph.index.package)

    def _column_menu_cell(self, key: str, column: str) -> tuple[int, int] | None:
        graph, layout = self.canvas.graph, self.canvas.graph_layout
        if not column or not graph or not layout or key not in layout.boxes or not self._column_actions_enabled(key):
            return None
        box = layout.boxes[key]
        left, _, width, _ = self._screen_box(box)
        for index, field in enumerate(graph.node(key).columns):
            if field.name == column:
                cell = left + width - 2, self._port_row(box, index + 1.5)
                # Another card or a later column at fractional zoom may own this cell.
                if self._hit_detail(*cell) == (key, column, 'column-menu'):
                    return cell
                break
        return None

    def action_column_menu(self) -> None:
        key, column = self.canvas.focused_key, self.canvas.selected_column
        if cell := self._column_menu_cell(key, column):
            self._column_hover = None
            anchor = self.content_region.x + cell[0], self.content_region.y + cell[1]
            self.canvas.post_message(LineageCanvas.ActionRequested(key, 'menu', anchor, column=column))

    def action_toggle_select(self) -> None:
        if self.canvas.graph and self.canvas.focused_key:
            self.canvas.toggle_multi_select(self.canvas.focused_key)

    def action_exclude_node(self) -> None:
        if self.canvas.graph and self.canvas.focused_key:
            self.canvas.exclude_from_selector(self.canvas.focused_key)

    def action_close(self) -> None:
        self.canvas.action_close()

    def menu_screen_offset(self, key: str) -> tuple[int, int] | None:
        layout = self.canvas.graph_layout
        if not layout or key not in layout.boxes:
            return None
        box = layout.boxes[key]
        left, top, width, height = self._screen_box(box)
        if height < 3:
            return (left + width - 1, top) if width >= 8 else None
        if width < 10:
            return None
        row = top if key in self.canvas.effective_expanded else self._port_row(box, 1.5)
        return left + width - 3, row

    def _hit_detail(self, x: float, y: float) -> tuple[str, str, str]:
        """Return the topmost node, column and card action at a viewport cell."""
        layout, graph = self.canvas.graph_layout, self.canvas.graph
        if not layout or not graph:
            return '', '', ''
        for key in reversed(self.rendered_nodes):
            box = layout.boxes.get(key)
            if box is None:
                continue
            left, top, width, height = self._screen_box(box)
            if left <= x < left + width and top <= y < top + height:
                if y == top + height - 1:
                    for start, end, action in self._footer_hits.get(key, ()):
                        if start <= x < end:
                            return key, '', action
                if height < 3:
                    if width >= 8 and y == top and left + width - 2 <= x < left + width:
                        return key, '', 'menu'
                    return key, '', ''
                expanded = key in self.canvas.effective_expanded
                menu_row = top if expanded else self._port_row(box, 1.5)
                if width >= 10 and y == menu_row and left + width - 4 <= x < left + width - 1:
                    return key, '', 'menu'
                columns = graph.node(key).columns
                if expanded and self.zoom >= 0.8 and top < y < top + height - 1:
                    for position in reversed(range(len(columns))):
                        row = self._port_row(box, position + 1.5)
                        if row == y:
                            button = x == left + width - 2 and self._column_actions_enabled(key)
                            return key, columns[position].name, 'column-menu' if button else ''
                return key, '', ''
        return '', '', ''

    def _hit(self, x: float, y: float) -> tuple[str, str]:
        key, column, _ = self._hit_detail(x, y)
        return key, column

    def _reset_drag(self) -> None:
        if self._drag is not None:
            if self._dragged and self._drag_node:
                self.canvas.save_positions()
            self._drag = None
            self._drag_node = ''
            self.release_mouse()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            self._pressed_apply = None
            self._pressed_column = None
            self.focus()
            if event.ctrl:
                self._drag = None
                self._drag_node = ''
                self._dragged = False
                event.stop()
                return
            key, column, action = self._hit_detail(event.x, event.y)
            if action == 'column-menu':
                self._pressed_column = key, column
            if action:
                if action == 'apply' and self.canvas.graph:
                    target = self.canvas.file_review(key, self.canvas.graph.node(key).path)
                    if target is not None:
                        path, review, entry = target
                        self._pressed_apply = LineageCanvas.ApplyRequested({path: review}, key, entry)
                self._drag = None
                self._drag_node = ''
                self._dragged = False
                event.stop()
                return
            self._drag = event.screen_x, event.screen_y
            self._drag_node = key
            self._dragged = False
            self.capture_mouse()
            event.stop()

    def on_leave(self) -> None:
        self._column_hover = (-1, -1)
        self._column_marker = None
        self.refresh()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._drag is not None:
            dx, dy = event.screen_x - self._drag[0], event.screen_y - self._drag[1]
            if dx or dy:
                if not self._dragged and self._drag_node:
                    self._column_hover = (-1, -1)
                    self.canvas.focus_node(self._drag_node, center=False)
                self._dragged = True
                if self._drag_node:
                    self.canvas.move_node(self._drag_node, dx / self.zoom, dy / self.zoom, save=False)
                else:
                    self.action_pan(-dx, -dy)
                self._drag = event.screen_x, event.screen_y
            event.stop()
            return
        key, column, action = self._hit_detail(event.x, event.y)
        self._column_hover = event.screen_x, event.screen_y
        marker = self._column_menu_cell(key, column)
        if self._column_marker != marker:
            self._column_marker = marker
            self.refresh()
        if key and self.canvas.graph:
            node = self.canvas.graph.node(key)
            if action == 'column-menu':
                self.tooltip = Content(f'{node.display_name}.{column} · Column actions')
                return
            if action in ('upstream', 'downstream'):
                verb = 'Collapse' if self.canvas.branch_open(key, action) else 'Explore'
                self.tooltip = Content(f'{verb} direct {action} dependencies of {node.display_name}')
                return
            if action == 'apply':
                target = self.canvas.file_review(key, node.path)
                if target is not None:
                    path, _, entry = target
                    label = '.'.join(filter(None, entry[1:])) if entry else path
                    detail = path if entry else 'Double-click the card to review'
                    self.tooltip = Content(f'Apply AI changes to {label} only · {detail}')
                return
            if action == 'menu':
                self.tooltip = Content(f'{node.display_name} · Node menu (Edit, Show, AI, Run, Test, Build)')
                return
            detail = node.full_name
            if column:
                field = next(field for field in node.columns if field.name == column)
                detail += f'.{column}\n{field.type or "Unknown type"}'
                evidence = (edge for edge in self.canvas.graph.column_edges
                            if (edge.target_model, edge.target_col) == (key, column))
                for edge in islice(evidence, 6):
                    source = port_label(self.canvas.graph, edge.source_model, edge.source_col)
                    detail += f'\nFrom {source} · {transformation_detail(edge)}'
            detail += f'\n{layer_badge(node.layer)} · {len(node.tests)} tests' + (' · Unsaved changes' if node.dirty else '')
            impact = self.canvas.impact_report.impact_for(key) if self.canvas.impact_report is not None else None
            node_badges = self.canvas.model_badges.for_node(
                key, node_path=node.path, kind=node.kind, name=node.display_name,
            )
            if node_badges.failed or node_badges.run_status or node_badges.upstream_failed_by or node_badges.freshness_status:
                for tip_line in node_badges.tooltip_lines():
                    if tip_line.startswith(("Last run:", "Upstream failed:", "Source freshness:")):
                        detail += f'\n{tip_line}'
            if node_badges.ai_pending or self.canvas.has_file_review(key, node.path):
                detail += '\nPending AI edits · Double-click to review in Show'
            node_ev = self.canvas.graph.node_evidence.get(key)
            if node_ev is not None:
                ev_line = 'Evidence: ' + ', '.join(node_ev.sources)
                if not node_ev.complete and node_ev.reasons:
                    ev_line += f' · {node_ev.reasons[-1]}'
                detail += f'\n{ev_line}'
            if self.canvas.influence_mode:
                infs = self.canvas.graph.row_influences.get(key, ())
                if infs:
                    detail += '\nRow/Filter Influence (separate from value origins):'
                    for inf in infs[:6]:
                        flag = ' [FANOUT]' if inf.fanout_risk else ''
                        detail += f'\n  [{inf.kind.upper()}]{flag} {inf.detail}'
            if impact is not None and impact.status != NodeDiffStatus.UNCHANGED:
                status_text = impact.status.value.replace('_', ' ').title()
                if impact.file_diff is not None and not impact.file_diff.binary:
                    status_text += f' (+{impact.file_diff.additions} -{impact.file_diff.deletions})'
                if impact.impacted_by:
                    status_text += ' · via ' + ', '.join(impact.impacted_by)
                impact_report = self.canvas.impact_report
                diff_kind = 'Branch compare' if impact_report is not None and impact_report.mode.value == 'BRANCH_COMPARE' else 'Diff'
                detail += f'\n{diff_kind}: {status_text}'
            elif node_badges.branch_status:
                detail += f'\nBranch compare ({node_badges.branch_label or "refs"}): {node_badges.branch_status}'
            elif node_badges.git_status:
                detail += f'\nGit diff ({node_badges.git_baseline or "HEAD"}): {node_badges.git_status}'
            if key in self.canvas.multi_selected:
                detail += '\nMulti-selected (Space / Shift+click to toggle)'
            if (scope := self.canvas.execution_scope) is not None:
                if key in scope.indirect_test_keys:
                    detail += f'\ndbt ls ({scope.verb}): Indirectly selected test'
                elif key in scope.selected_keys:
                    detail += f'\ndbt ls ({scope.verb}): Selected for execution'
                elif key in scope.excluded_keys:
                    detail += f'\ndbt ls ({scope.verb}): Excluded by --exclude'
            detail += '\nDouble-click to show · Drag to move · Ctrl+click to open · Shift+click select · ⋮ or right-click for menu'
            self.tooltip = Content(detail)
        else:
            self.tooltip = None

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._drag is not None:
            self._reset_drag()
            event.stop()

    def on_mouse_release(self) -> None:
        self._reset_drag()

    def on_hide(self) -> None:
        self._reset_drag()

    def on_unmount(self) -> None:
        self._reset_drag()

    def on_click(self, event: events.Click) -> None:
        pressed, self._pressed_apply = self._pressed_apply, None
        pressed_column, self._pressed_column = self._pressed_column, None
        if self._dragged:
            self._dragged = False
            self._click_node = ''
            event.stop()
            return
        key, column, action = self._hit_detail(event.x, event.y)
        plain_click = event.button == 1 and not (event.ctrl or event.shift or event.meta)
        if plain_click and (pressed_column or action == 'column-menu'):
            self._click_node = ''
            if action == 'column-menu' and pressed_column == (key, column):
                self.canvas.post_message(LineageCanvas.ActionRequested(
                    key, 'menu', (event.screen_x, event.screen_y), column=column,
                ))
            event.stop()
            return
        show = plain_click and event.chain == 2
        # The first column click can expand/recenter the graph before the second.
        if show and self._click_node in self.canvas.visible_keys:
            key, column, action = self._click_node, '', ''
        self._click_node = key if plain_click and not action else ''
        if key:
            self.canvas.focus_node(key, center=False)
            if event.button == 3 or (event.button == 1 and action == 'menu' and not event.ctrl):
                self.action_menu((event.screen_x, event.screen_y))
            elif event.button == 1 and event.ctrl:
                self.canvas.post_message(LineageCanvas.OpenNode(key, split=False))
            elif event.button == 1 and event.shift:
                self.canvas.toggle_multi_select(key)
            elif plain_click and action in ('upstream', 'downstream'):
                self.canvas.toggle_branch(action)
            elif plain_click and action == 'apply':
                if event.chain == 1 and pressed is not None and pressed.key == key:
                    self.canvas.post_message(pressed)
            elif show:
                self.canvas.post_message(LineageCanvas.ActionRequested(key, 'show'))
            elif event.button == 1 and column:
                self.canvas.follow_column(key, column)
            event.stop()

    def _scroll(self, event: events.MouseEvent, dx: int, dy: int) -> None:
        if event.ctrl:
            self.zoom_at(1.2 if dx + dy < 0 else 1 / 1.2, event.x, event.y)
        elif event.shift:
            self.action_pan((dx or dy) * 4, 0)
        else:
            self.action_pan(dx * 4, dy * 3)
        event.prevent_default()
        event.stop()

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._scroll(event, 0, -1)

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._scroll(event, 0, 1)

    def on_mouse_scroll_left(self, event: events.MouseEvent) -> None:
        self._scroll(event, -1, 0)

    def on_mouse_scroll_right(self, event: events.MouseEvent) -> None:
        self._scroll(event, 1, 0)

    def render_line(self, y: int) -> Strip:
        theme_key = getattr(self.app, "theme", "")
        styles_cache = getattr(self, "_cached_component_styles", None)
        if styles_cache is None or styles_cache[0] != theme_key:
            names = getattr(self, "_sorted_component_classes", None)
            if names is None:
                names = tuple(sorted(self.COMPONENT_CLASSES))
                self._sorted_component_classes = names
            styles = tuple(self.get_component_rich_style(name) for name in names)
            self._cached_component_styles = (theme_key, styles)
        else:
            styles = styles_cache[1]
        size = self.scrollable_content_region.size
        frame_key = (size, self.camera_x, self.camera_y, self.zoom, styles,
                     self.canvas.focused_key, self.canvas.selected_column, self.canvas.trace,
                     self.canvas._layout_revision, id(self.canvas.impact_report), self.canvas._badges_revision,
                     frozenset(self.canvas.multi_selected), id(self.canvas.execution_scope),
                     self.canvas.influence_mode, self.has_focus)
        if self._frame_key != frame_key:
            self._frame = self._draw_frame()
            self._frame_key = frame_key
            if self._column_hover is None:
                self._column_marker = (self._column_menu_cell(self.canvas.focused_key, self.canvas.selected_column)
                                       if self.has_focus else None)
            else:
                x, row = self._column_hover
                region = self.content_region
                self._column_marker = (self._column_menu_cell(*self._hit(x - region.x, row - region.y))
                                       if region.contains(x, row) else None)
        if not 0 <= y < len(self._frame):
            return Strip.blank(size.width, self.get_component_rich_style('dag-card'))
        strip = self._frame[y]
        # Overlay just the spare inner padding cell; pointer motion never reroutes the graph.
        if self._column_marker and self._column_marker[1] == y:
            x = self._column_marker[0]
            if 0 <= x < size.width:
                button = Strip([Segment('⋮', self.get_component_rich_style('dag-focus'))], 1)
                return Strip.join((strip.crop(0, x), button, strip.crop(x + 1)))
        return strip

    def _draw_frame(self) -> list[Strip]:
        width, height = self.scrollable_content_region.size
        base = self.get_component_rich_style('dag-card')
        chars = [[' '] * width for _ in range(height)]
        styles = [[base] * width for _ in range(height)]
        layout, graph = self.canvas.graph_layout, self.canvas.graph
        self.rendered_nodes, self.rendered_edges = (), 0
        self._footer_hits.clear()
        if not layout or not graph or not width or not height:
            return [Strip.blank(width, base) for _ in range(height)]

        def text(x: int, y: int, value: str, style: Style, limit: int) -> None:
            if not 0 <= y < height:
                return
            remaining = limit
            for character in value:
                cells = cell_len(character)
                if cells > remaining:
                    break
                if cells and 0 <= x and x + cells <= width:
                    chars[y][x], styles[y][x] = character, style
                    for extra in range(1, cells):
                        chars[y][x + extra], styles[y][x + extra] = '', style
                x += cells
                remaining -= cells

        def footer_action(key: str, left: int, row: int, label: str, component: str, action: str) -> None:
            end = left + cell_len(label)
            if 0 <= left and end <= width:
                text(left, row, label, self.get_component_rich_style(component), end - left)
                self._footer_hits.setdefault(key, []).append((left, end, action))

        dots: dict[tuple[int, int], tuple[int, Style]] = {}
        bits = ((1, 8), (2, 16), (4, 32), (64, 128))

        def dot(x: float, y: float, style: Style) -> None:
            sx, sy = floor(x * 2), floor(y * 4)
            cx, cy = sx // 2, sy // 4
            if 0 <= cx < width and 0 <= cy < height:
                mask = dots.get((cx, cy), (0, style))[0]
                dots[cx, cy] = mask | bits[sy % 4][sx % 2], style

        def curve(points: tuple[tuple[float, float], ...], style: Style, depth: int = 0) -> bool:
            xs, ys = tuple(p[0] for p in points), tuple(p[1] for p in points)
            if max(xs) < 0 or min(xs) >= width or max(ys) < 0 or min(ys) >= height:
                return False
            if depth >= 24 or max(max(xs) - min(xs), (max(ys) - min(ys)) * 2) < 0.45:
                dot(*points[0], style)
                dot(*points[-1], style)
                return True
            a, b, c, d = points
            ab = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            bc = ((b[0] + c[0]) / 2, (b[1] + c[1]) / 2)
            cd = ((c[0] + d[0]) / 2, (c[1] + d[1]) / 2)
            abc = ((ab[0] + bc[0]) / 2, (ab[1] + bc[1]) / 2)
            bcd = ((bc[0] + cd[0]) / 2, (bc[1] + cd[1]) / 2)
            mid = ((abc[0] + bcd[0]) / 2, (abc[1] + bcd[1]) / 2)
            left = curve((a, ab, abc, mid), style, depth + 1)
            right = curve((mid, bcd, cd, d), style, depth + 1)
            return left or right

        trace = self.canvas.trace
        focused = self.canvas.focused_key
        # A pinned constant has no value edges. Retain ordinary model context,
        # never draw the neighboring models as value consumers.
        active_trace = bool(trace and trace.edges)
        has_focus = bool(not active_trace and focused)
        ancestors: set[str] = set()
        descendants: set[str] = set()
        if has_focus:
            layout_id = id(layout)
            if self._focus_cache is not None and self._focus_cache[0] == layout_id and self._focus_cache[1] == focused:
                ancestors, descendants = self._focus_cache[2], self._focus_cache[3]
            else:
                if self._adj_cache is not None and self._adj_cache[0] == layout_id:
                    up, down = self._adj_cache[1], self._adj_cache[2]
                else:
                    up = {}
                    down = {}
                    for src, dst in layout.edges:
                        up.setdefault(dst, []).append(src)
                        down.setdefault(src, []).append(dst)
                    self._adj_cache = (layout_id, up, down)
                pending = list(up.get(focused, ()))
                while pending:
                    node_key = pending.pop()
                    if node_key not in ancestors:
                        ancestors.add(node_key)
                        pending.extend(up.get(node_key, ()))
                pending = list(down.get(focused, ()))
                while pending:
                    node_key = pending.pop()
                    if node_key not in descendants:
                        descendants.add(node_key)
                        pending.extend(down.get(node_key, ()))
                self._focus_cache = (layout_id, focused, ancestors, descendants)
        up_nodes = ancestors | {focused} if has_focus else set()
        down_nodes = descendants | {focused} if has_focus else set()

        edge_style = self.get_component_rich_style('dag-muted' if (active_trace or has_focus) else 'dag-edge')
        trace_style = self.get_component_rich_style('dag-trace')
        trace_edge_style = self.get_component_rich_style('dag-trace-edge')
        pred_edge_style = self.get_component_rich_style('dag-pred-edge')
        succ_edge_style = self.get_component_rich_style('dag-succ-edge')
        right, bottom = self.screen_to_world(width, height)
        transitive_routes: list[tuple[tuple, Style]] = []
        direct_routes: list[tuple[tuple, Style]] = []

        def draw_route(cubics: tuple, route_style: Style) -> None:
            visible = False
            for cubic in cubics:
                points = tuple(self.world_to_screen(x, y) for x, y in
                               ((cubic.x0, cubic.y0), (cubic.x1, cubic.y1), (cubic.x2, cubic.y2), (cubic.x3, cubic.y3)))
                visible = curve(points, route_style) or visible
            self.rendered_edges += int(visible)

        edge_diff_map: dict[tuple[str, str], str] = {}
        if self.canvas.impact_report is not None and self.canvas.impact_report.edge_diffs:
            for ed in self.canvas.impact_report.edge_diffs:
                edge_diff_map[(ed.source_key, ed.target_key)] = ed.status
        added_edge_style = self.get_component_rich_style('dag-diff-added')
        rewired_edge_style = self.get_component_rich_style('dag-diff-modified')

        for (source, target, cubics, traced), (left, top, edge_right, edge_bottom) in zip(
                self.canvas._routes, self.canvas._route_bounds):
            if edge_right < self.camera_x or left >= right or edge_bottom < self.camera_y or top >= bottom:
                continue
            if active_trace:
                if traced:
                    direct_routes.append((cubics, trace_edge_style))
                else:
                    draw_route(cubics, edge_style)
            elif (ed_status := edge_diff_map.get((source, target))) in {'added', 'rewired'}:
                direct_routes.append((cubics, added_edge_style if ed_status == 'added' else rewired_edge_style))
            elif has_focus:
                is_pred = source in ancestors and target in up_nodes
                is_succ = source in down_nodes and target in descendants
                if is_pred and is_succ:
                    direct_routes.append((cubics, trace_edge_style))
                elif is_pred:
                    (direct_routes if target == focused else transitive_routes).append((cubics, pred_edge_style))
                elif is_succ:
                    (direct_routes if source == focused else transitive_routes).append((cubics, succ_edge_style))
                else:
                    draw_route(cubics, edge_style)
            else:
                draw_route(cubics, edge_style)
        for cubics, route_style in transitive_routes:
            draw_route(cubics, route_style)
        for cubics, route_style in direct_routes:
            draw_route(cubics, route_style)
        for (x, y), (mask, style) in dots.items():
            chars[y][x], styles[y][x] = chr(0x2800 + mask), style

        rendered = []
        bottom = self.camera_y + height / self.zoom
        end = bisect_right(self.canvas._node_tops, bottom)
        traced_keys = {key for key, _ in trace.columns} if active_trace and trace else set()
        report = self.canvas.impact_report
        report_mode = report.mode.value if report else ''
        show_deleted = report is not None and bool(report.deleted_nodes) and height >= 4 and width >= 24
        apply_label = '[Apply]'
        button_width = len(apply_label)
        for key in islice(self.canvas._node_order, end):
            box = layout.boxes[key]
            x, y, w, h = self._screen_box(box)
            if x >= width or x + w <= 0 or y >= height or y + h <= 0:
                continue
            rendered.append(key)
            node = graph.node(key)
            muted = bool(active_trace and key not in traced_keys and key != focused
                         and key not in self.canvas.multi_selected)
            style = self.get_component_rich_style('dag-muted') if muted else base
            layer = node.layer.lower()
            accent = self.get_component_rich_style('dag-' + layer if 'dag-' + layer in self.COMPONENT_CLASSES else 'dag-staging')
            impact = report.impact_for(key) if report else None
            node_badges = self.canvas.model_badges.for_node(
                key, node_path=node.path, kind=node.kind, name=node.display_name,
            )
            expanded = key in self.canvas.effective_expanded
            reviewable = self.canvas.has_file_review(key, node.path)
            ai_pending = reviewable or node_badges.ai_pending
            show_apply = expanded and self.zoom >= 0.8 and h >= 3 and w >= button_width + 2 and reviewable
            diff_accent = None
            fail_accent = self.get_component_rich_style('dag-run-fail') if (node_badges.failed and not muted) else None
            ai_accent = self.get_component_rich_style('dag-ai-pending') if ai_pending and not muted else None
            branch_accent = self.get_component_rich_style('dag-branch-diff') if not muted else style
            if impact is not None and not muted:
                diff_cls = {
                    NodeDiffStatus.ADDED: 'dag-diff-added',
                    NodeDiffStatus.MODIFIED: 'dag-diff-modified',
                    NodeDiffStatus.DELETED: 'dag-diff-deleted',
                    NodeDiffStatus.DOWNSTREAM_IMPACTED: 'dag-diff-impacted',
                }.get(impact.status)
                if diff_cls:
                    diff_accent = self.get_component_rich_style(diff_cls)
                    accent = diff_accent
            elif not muted and node_badges.branch_status:
                diff_accent = branch_accent
                accent = branch_accent
            elif not muted and node_badges.git_status:
                git_cls = {
                    'added': 'dag-diff-added',
                    'modified': 'dag-diff-modified',
                    'renamed': 'dag-diff-modified',
                    'deleted': 'dag-diff-deleted',
                    'impacted': 'dag-diff-impacted',
                }.get(node_badges.git_status)
                if git_cls:
                    diff_accent = self.get_component_rich_style(git_cls)
                    accent = diff_accent
            if not muted:
                if fail_accent is not None:
                    accent = fail_accent
                elif diff_accent is None and ai_accent is not None:
                    accent = ai_accent
            scope = self.canvas.execution_scope
            in_multi = key in self.canvas.multi_selected
            scope_role = ''
            if scope is not None:
                if key in scope.indirect_test_keys:
                    scope_role = 'indirect'
                elif key in scope.selected_keys:
                    scope_role = 'selected'
                elif key in scope.excluded_keys:
                    scope_role = 'excluded'
            if not muted:
                if scope_role == 'indirect':
                    accent = self.get_component_rich_style('dag-scope-indirect')
                elif scope_role == 'excluded':
                    accent = self.get_component_rich_style('dag-scope-excluded')
                elif scope_role == 'selected' and fail_accent is None:
                    accent = self.get_component_rich_style('dag-scope-selected')
                elif in_multi and fail_accent is None and diff_accent is None:
                    accent = self.get_component_rich_style('dag-multi-select')
            if muted:
                accent = style
            if key == self.canvas.focused_key:
                accent = self.get_component_rich_style('dag-focus')
            for row in range(max(0, y), min(height, y + h)):
                text(x, row, ' ' * w, style, w)
            prefix_tokens: list[str] = []
            if in_multi:
                prefix_tokens.append('[SEL]')
            if scope_role == 'indirect':
                prefix_tokens.append('[IND-T]')
            elif scope_role == 'selected':
                prefix_tokens.append('[EXEC]')
            elif scope_role == 'excluded':
                prefix_tokens.append('[EXCL]')
            if node_badges.failed:
                prefix_tokens.append('[FAIL]')
            elif node_badges.run_status == 'stale_pass':
                prefix_tokens.append('[PASS·STALE]')
            if not node_badges.failed and node_badges.upstream_failed_by:
                prefix_tokens.append('[UP-FAIL]')
            if self.canvas.influence_mode:
                infs = graph.row_influences.get(key, ())
                if any(inf.fanout_risk for inf in infs):
                    prefix_tokens.append('[FANOUT]')
                if any(inf.kind == 'filter' for inf in infs):
                    prefix_tokens.append('[FILT]')
                if any(inf.kind == 'aggregation' for inf in infs):
                    prefix_tokens.append('[GRAIN]')
            if ai_pending and not show_apply and (expanded or h < 3 or w < 10):
                prefix_tokens.insert(0, '[AI]')
            if impact is not None and impact.badge:
                if report_mode == 'BRANCH_COMPARE':
                    branch_map = {'[+]': '[BR+]', '[~]': '[BR~]', '[-]': '[BR-]', '[!]': '[BR!]'}
                    prefix_tokens.append(branch_map.get(impact.badge, impact.badge))
                else:
                    prefix_tokens.append(impact.badge)
            elif node_badges.branch_status:
                prefix_tokens.append(node_badges.branch_token())
            elif node_badges.git_status:
                prefix_tokens.append(node_badges.git_token())
            # Collapsed cards already carry these marks on their top border.
            if expanded and (in_multi or scope_role):
                prefix_tokens = [token.strip('[]') for token in prefix_tokens]
            impact_prefix = ' '.join(prefix_tokens) + ' ' if prefix_tokens and (expanded or h < 3) else ''
            col_warn = ' !COL' if (impact is not None and impact.has_breaking_column_change) else ''
            marks = (f' [{len(node.tests)}T]' if node.tests else '') + (' ●' if node.dirty else '') + col_warn
            display_head = impact_prefix + node.display_name
            label = display_head + marks
            # The bottom border (or spare second row at low zoom) never hosts a column or menu.
            footer = y + h - 1
            if h >= 3:
                text(x, footer, '╰' + '─' * max(0, w - 2) + '╯', accent, w)
            if h >= 2 and 0 <= footer < height - int(show_deleted):
                if show_apply:
                    start = x + (w - button_width) // 2
                    end = start + button_width
                    footer_action(key, start, footer, apply_label, 'dag-apply', 'apply')
                else:
                    start = end = x + w // 2
                if key == focused or self.canvas.neighborhood:
                    for direction in ('upstream', 'downstream'):
                        count = self.canvas.branch_count(key, direction)
                        if not count:
                            continue
                        sign = '−' if self.canvas.branch_open(key, direction) else '+'
                        token = f'[{sign}{count}]'
                        if direction == 'upstream' and x + 1 + len(token) <= start:
                            footer_action(key, x + 1, footer, token, 'dag-pred-edge', direction)
                        elif direction == 'downstream' and end <= x + w - 1 - len(token):
                            footer_action(key, x + w - 1 - len(token), footer, token, 'dag-succ-edge', direction)
            if h < 3:
                head_style = fail_accent or diff_accent or ai_accent or accent
                if w >= 8:
                    text(x, y, _ellipsis(('›' if key == focused else '') + label, w - 2), head_style, w - 2)
                    text(x + w - 1, y, '⋮', accent, 1)
                else:
                    text(x, y, _ellipsis(('›' if key == focused else '') + label, w), head_style, w)
                continue
            badge = layer_badge(node.layer)
            if expanded:
                # Columns ON: draw a border around the columns, labeled on the top border as the table.
                has_menu = w >= 10
                border_avail = max(0, w - (8 if has_menu else 5))
                name_floor = min(cell_len(display_head), max(10, border_avail // 2))
                shown_marks = marks if border_avail - cell_len(marks) >= name_floor else ''
                title = _ellipsis(display_head, max(0, border_avail - cell_len(shown_marks))) + shown_marks
                if cell_len(label) + cell_len(badge) + 1 <= border_avail:
                    title = label + ' ' + badge
                if title and w >= 10:
                    fill = max(0, w - 8 - cell_len(title))
                    top_bar = '╭─ ' + title + ' ' + '─' * fill + ' ⋮ ╮'
                elif title and w >= 6:
                    fill = max(0, w - 5 - cell_len(title))
                    top_bar = '╭─ ' + title + ' ' + '─' * fill + '╮'
                else:
                    top_bar = '╭' + '─' * max(0, w - 2) + '╮'
                text(x, y, top_bar, accent, w)
            else:
                border_tags: list[tuple[str, Style]] = []
                if ai_pending and w >= 10:
                    border_tags.append(('[AI]', ai_accent or accent))
                if in_multi:
                    border_tags.append(('SEL', self.get_component_rich_style('dag-multi-select')))
                if scope_role == 'indirect':
                    border_tags.append(('IND-T', self.get_component_rich_style('dag-scope-indirect')))
                elif scope_role == 'selected':
                    border_tags.append(('EXEC', self.get_component_rich_style('dag-scope-selected')))
                elif scope_role == 'excluded':
                    border_tags.append(('EXCL', self.get_component_rich_style('dag-scope-excluded')))
                if node_badges.failed:
                    border_tags.append(('FAIL', fail_accent or accent))
                elif node_badges.run_status == 'stale_pass':
                    border_tags.append(('STALE', self.get_component_rich_style('dag-diff-modified')))
                if not node_badges.failed and node_badges.upstream_failed_by:
                    border_tags.append(('UP-FAIL', self.get_component_rich_style('dag-run-fail')))
                if self.canvas.influence_mode:
                    infs = graph.row_influences.get(key, ())
                    if any(inf.fanout_risk for inf in infs):
                        border_tags.append(('FANOUT', self.get_component_rich_style('dag-diff-deleted')))
                    elif any(inf.kind in {'filter', 'aggregation'} for inf in infs):
                        border_tags.append(('INFL', self.get_component_rich_style('dag-diff-modified')))
                status_tag = {
                    NodeDiffStatus.ADDED: 'ADDED',
                    NodeDiffStatus.MODIFIED: 'MODIFIED',
                    NodeDiffStatus.DELETED: 'DELETED',
                    NodeDiffStatus.DOWNSTREAM_IMPACTED: 'IMPACTED',
                }.get(impact.status, '') if impact is not None else ''
                if status_tag:
                    if report_mode == 'BRANCH_COMPARE':
                        border_tags.append((f'BR {status_tag}', diff_accent or branch_accent))
                    else:
                        border_tags.append((status_tag, diff_accent or accent))
                elif node_badges.branch_status:
                    border_tags.append((f'BR {node_badges.branch_status.upper()}', diff_accent or branch_accent))
                elif node_badges.git_status:
                    border_tags.append((f'GIT {node_badges.git_status.upper()}', diff_accent or accent))

                shown_tags: list[tuple[str, Style]] = []
                used_width = 0
                max_tag_width = max(0, w - 6)
                for tag_text, tag_style in border_tags:
                    extra = cell_len(tag_text) + (3 if shown_tags else 0)
                    if used_width + extra <= max_tag_width:
                        shown_tags.append((tag_text, tag_style))
                        used_width += extra
                if shown_tags:
                    text(x, y, '╭─ ', accent, 3)
                    cursor_x = x + 3
                    for idx_tag, (tag_text, tag_style) in enumerate(shown_tags):
                        if idx_tag:
                            text(cursor_x, y, ' · ', accent, 3)
                            cursor_x += 3
                        tw = cell_len(tag_text)
                        text(cursor_x, y, tag_text, tag_style, tw)
                        cursor_x += tw
                    fill = max(0, w - 5 - used_width)
                    text(cursor_x, y, ' ' + '─' * fill + '╮', accent, fill + 2)
                else:
                    text(x, y, '╭' + '─' * max(0, w - 2) + '╮', accent, w)
            if key == focused:
                text(x + 1, y, '›', accent, 1)
            for row in range(max(0, y + 1), min(height, y + h - 1)):
                text(x, row, '│', accent, 1)
                text(x + w - 1, row, '│', accent, 1)
            available = max(0, w - 4)
            if not expanded:
                # Columns OFF: render just the compact table card with a clickable menu trigger.
                has_menu = w >= 10
                title_avail = max(0, available - 2) if has_menu else available
                name_floor = min(cell_len(display_head), max(12, title_avail // 2))
                shown_marks = marks if title_avail - cell_len(marks) >= name_floor else ''
                title = _ellipsis(display_head, max(0, title_avail - cell_len(shown_marks))) + shown_marks
                if cell_len(label) + cell_len(badge) + 1 <= title_avail:
                    title = label + ' ' + badge
                header = self._port_row(box, 1.5)
                text(x + 2, header, title, accent, title_avail)
                if has_menu:
                    text(x + w - 3, header, '⋮', accent, 1)
            elif self.zoom >= 0.8:
                if node.columns:
                    col_diff_map = (
                        {c.name.casefold(): c for c in impact.column_diffs}
                        if impact is not None and impact.column_diffs
                        else {}
                    )
                    for position, column in enumerate(node.columns):
                        row = self._port_row(box, position + 1.5)
                        if row <= y or row >= y + h - 1:
                            continue
                        selected = key == self.canvas.focused_key and column.name == self.canvas.selected_column
                        active = trace and (key, column.name) in trace.columns
                        cdiff = col_diff_map.get(column.name.casefold())
                        prefix = ''
                        column_style = trace_style if active else style
                        if selected:
                            text(x + 1, row, '›', self.get_component_rich_style('dag-focus'), 1)
                        if cdiff is not None and not (active or selected):
                            if cdiff.status == 'added':
                                prefix = '+ '
                                column_style = self.get_component_rich_style('dag-diff-added')
                            elif cdiff.status in {'removed', 'renamed'}:
                                prefix = '- ' if cdiff.status == 'removed' else '~ '
                                column_style = self.get_component_rich_style('dag-diff-deleted')
                            elif cdiff.status in {'type_changed', 'docs_or_tests_changed'}:
                                prefix = '~ '
                                column_style = self.get_component_rich_style('dag-diff-modified')
                        suffix = compact_type(column.type)
                        if active and (labels := self.canvas._trace_operations.get((key, column.name))):
                            room = available - cell_len(column.name) - 1
                            suffix = next((label for label in labels if cell_len(label) <= room), suffix)
                        name_width = max(0, available - cell_len(suffix) - 1)
                        value = _ellipsis(prefix + column.name, name_width)
                        value += ' ' * max(1, available - cell_len(value) - cell_len(suffix)) + suffix
                        text(x + 2, row, value, column_style, available)
                elif y + 1 < y + h - 1:
                    muted_style = self.get_component_rich_style('dag-muted')
                    text(x + 2, y + 1, _ellipsis('(no columns)', available), muted_style, available)
        self.rendered_nodes = tuple(rendered)
        # Render historical deleted nodes from active diff overlay as muted red banners at bottom strip.
        if show_deleted and report is not None:
            del_style = self.get_component_rich_style('dag-diff-deleted')
            del_names = ', '.join(
                f"{dn.name} ({'manifest' if dn.baseline_source == 'manifest' else 'raw SQL'})"
                for dn in report.deleted_nodes[:4]
            )
            extra = len(report.deleted_nodes) - 4
            if extra > 0:
                del_names += f' (+{extra} more)'
            banner = _ellipsis(f' [DEL · historical] {del_names} ', width)
            text(0, height - 1, banner, del_style, width)
        result = []
        for row_chars, row_styles in zip(chars, styles):
            segments = []
            start = 0
            for position in range(1, width + 1):
                if position == width or row_styles[position] != row_styles[start]:
                    segments.append(Segment(''.join(row_chars[start:position]), row_styles[start]))
                    start = position
            result.append(Strip(segments, width))
        return result


class LineageCanvas(Vertical):
    BINDINGS = [
        Binding('ctrl+w', 'close', 'Close lineage', show=False, id='lineage_close'),
    ]
    DEFAULT_CSS = """
    LineageCanvas { height: 1fr; min-width: 0; }
    #lineage-toolbar { height: 1; background: $panel; }
    #lineage-selector { width: 3fr; min-width: 19; max-width: 64; margin-right: 1; }
    #lineage-toolbar-space { width: 1fr; min-width: 0; height: 1; }
    #lineage-apply-ai { display: none; }
    #lineage-toolbar Button, #lineage-trace-bar Button, #lineage-foot Button {
        width: auto; min-width: 0; height: 1; padding: 0 1; margin: 0 1 0 0; line-pad: initial;
    }
    #lineage-toolbar #lineage-close { width: 3; min-width: 3; padding: 0; margin: 0; }
    #lineage-toolbar Button.active { background: $primary; color: auto; text-style: bold; }
    LineageCanvas.narrow #lineage-selector { width: 1fr; min-width: 5; max-width: 100%; }
    LineageCanvas.narrow #lineage-toolbar-space { display: none; }
    LineageCanvas.narrow #lineage-toolbar Button { margin-right: 0; }
    LineageCanvas.small #lineage-find, LineageCanvas.small #lineage-inspect-node,
    LineageCanvas.tiny #lineage-actions { display: none; }
    LineageCanvas.small #lineage-toolbar Button { padding: 0; margin-right: 1; }
    LineageCanvas.small #lineage-end-trace { padding: 0; margin: 0; }
    #lineage-active-view { height: auto; color: $text-accent; }
    #lineage-trace-bar { height: auto; background: $primary 14%; }
    #lineage-trace-label { width: 1fr; height: auto; text-style: bold; color: $text-success; }
    #lineage-foot { height: auto; }
    #lineage-graph-body { width: 1fr; height: 1fr; min-height: 3; }
    #lineage-graph-body DagView { width: 1fr; min-width: 0; }
    #lineage-selector-results { height: auto; max-height: 8; }
    #lineage-diff-bar {
        display: none;
        height: 1;
        width: 100%;
        background: $accent 20%;
    }
    #lineage-diff-bar.mode-git { background: $success 16%; }
    #lineage-diff-bar.mode-ai { background: $warning 20%; }
    #lineage-diff-badge {
        width: 1fr;
        height: 1;
        padding: 0 1;
        color: $accent;
        text-style: bold;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #lineage-diff-bar.mode-git #lineage-diff-badge { color: $success; }
    #lineage-diff-bar.mode-ai #lineage-diff-badge { color: $warning; }
    #lineage-diff-bar Button { width: auto; min-width: 0; height: 1; margin: 0 0 0 1; }
    #lineage-status { width: 1fr; height: auto; color: $text; }
    LineageCanvas.small #lineage-foot { layout: vertical; }
    LineageCanvas.small #lineage-diff-bar Button { padding: 0; }
    #lineage-status.error { color: $error; }
    #lineage-search { height: 3; }
    #lineage-search-results { height: auto; max-height: 8; }
    #lineage-hop-controls { height: 2; }
    #lineage-hop-controls Button { min-width: 3; width: 3; height: 1; margin: 0; padding: 0; }
    """

    class Focused(Message):
        def __init__(self, key: str) -> None:
            super().__init__()
            self.key = key

    class OpenNode(Message):
        def __init__(self, key: str, split: bool = False) -> None:
            super().__init__()
            self.key, self.split = key, split

    class TraceChanged(Message):
        def __init__(self, key: str, column: str = '') -> None:
            super().__init__()
            self.key, self.column = key, column

    class ApplyRequested(Message):
        """Bind a card press or toolbar choice to the exact edits offered."""

        def __init__(self, files: Mapping[str, LinePatch | FileDiff], key: str = '',
                     entry: EntryKey | None = None) -> None:
            super().__init__()
            self.files, self.key, self.entry = files, key, entry

    class ActionRequested(Message):
        def __init__(self, key: str, action: str, anchor: tuple[int, int] | None = None,
                     *, column: str = '') -> None:
            super().__init__()
            self.key, self.action, self.anchor = key, action, anchor
            self.column = column

    def __init__(self, *, id: str = 'lineage-canvas') -> None:
        super().__init__(id=id)
        self.graph: LineageGraph | None = None
        self.focused_key = ''
        self.selected_column = ''
        self.trace: ColumnTrace | None = None
        self._trace_origin: tuple[str, str] | None = None
        self._trace_operations: dict[tuple[str, str], tuple[str, ...]] = {}
        self.review: TraceReview | None = None
        self._review_changed_at = 0.0
        self.requested_review: TraceReview | None = None
        self._scope_revealed: frozenset[str] = frozenset()
        self.selection_revision = 0
        self.selector = 'All'
        self.tests = False
        self.sources = True
        self.exposures = True
        self.columns = False
        self.visible_keys: frozenset[str] = frozenset()
        self.expanded: set[str] = set()
        self.effective_expanded: frozenset[str] = frozenset()
        self._revealed: set[str] = set()
        self.filters: set[str] = set()
        self.neighborhood: Neighborhood | None = None
        self.position_store: LineagePositions | None = None
        # Offsets from the graph origin, not a filtered rank's changing auto-layout.
        self._box_offsets: dict[str, tuple[float, float]] = {}
        self._layout_revision = 0
        self.graph_layout: GraphLayout | None = None
        self._routes: list[tuple[str, str, tuple, bool]] = []
        self._route_ports: list[tuple[float, float]] = []
        self._route_bounds: list[tuple[float, float, float, float]] = []
        self._node_order: tuple[str, ...] = ()
        self._node_tops: tuple[float, ...] = ()
        self._search_matches: list[_ProjectMatch] = []
        self._selector_matches: list[_ProjectMatch] = []
        self._selector_navigated = False
        self.impact_report: LineageImpactReport | None = None
        self.apply_ai = _ApplyAIButton('Apply AI…', id='lineage-apply-ai', variant='success', compact=True)
        self.yaml_entries: dict[str, frozenset[EntryKey]] = {}
        self.model_badges: WorkspaceModelBadges = WorkspaceModelBadges.empty()
        self._badges_revision = 0
        self.multi_selected: set[str] = set()
        self.execution_scope: GraphSelectionScope | None = None
        self.influence_mode: bool = False
        self.view = DagView(self)
        self.inspector = GraphInspector(self)
        self.hops = _HopBar(self)

    def compose(self) -> ComposeResult:
        with Horizontal(id='lineage-toolbar'):
            yield _SelectorInput('All', placeholder='+model+', compact=True, id='lineage-selector',
                                 tooltip='Filter the graph by resource and depth, e.g. +orders+ --exclude stg_noisy or All')
            yield Button('Find', id='lineage-find', compact=True)
            yield Button('View ▾', id='lineage-view', compact=True)
            yield Button('Actions', id='lineage-actions', compact=True)
            yield Button('Scope (0)', id='lineage-scope', compact=True,
                         tooltip='Review picks, including hidden ones, or the focused node. Resolve separately via dbt ls.')
            yield Static('', id='lineage-toolbar-space')
            yield self.apply_ai
            yield Button('Details', id='lineage-inspect-node', compact=True)
            yield Button(Content('[x]'), id='lineage-close', classes='pane-close', compact=True,
                         tooltip='Close Lineage (Esc / Ctrl+W)')
        yield Static('', id='lineage-active-view', markup=False)
        with Horizontal(id='lineage-trace-bar'):
            yield Static('', id='lineage-trace-label', markup=False)
            yield Button('End trace', id='lineage-end-trace', compact=True)
        with Horizontal(id='lineage-diff-bar'):
            yield Static('', id='lineage-diff-badge', markup=False)
            yield Button('Inspect Diff', id='lineage-inspect-diff', compact=True,
                         tooltip='Inspect code, column, and source diffs for the selected node')
            yield Button('dbt Build', id='lineage-build-selector', variant='primary', compact=True,
                         tooltip='Generate dbt build --select command for impacted nodes')
            yield Button('Init Git', id='lineage-init-git', variant='success', compact=True,
                         tooltip='Initialize a Git repository here for full Git history and Branch Compare')
            yield Button('Switch Refs', id='lineage-compare-switch', compact=True,
                         tooltip='Switch compared branches or local diff mode')
        yield OptionList(id='lineage-selector-results')
        yield _SearchInput(placeholder='Search sources, models, tests, columns…', id='lineage-search')
        yield OptionList(id='lineage-search-results')
        with Horizontal(id='lineage-graph-body'):
            yield self.view
            yield self.inspector
        with Horizontal(id='lineage-hop-controls'):
            yield Button('‹', id='lineage-hop-prev', compact=True, tooltip='Previous actual column edge')
            yield self.hops
            yield Button('›', id='lineage-hop-next', compact=True, tooltip='Next actual column edge')
        with Horizontal(id='lineage-foot'):
            yield Button('Review models…', id='lineage-review', variant='primary', compact=True)
            yield Static('', id='lineage-status', markup=False)
            yield Button('Clear selection', id='lineage-clear-selection', compact=True)

    def on_mount(self) -> None:
        self.query_one('#lineage-selector-results').display = False
        self.query_one('#lineage-search').display = False
        self.query_one('#lineage-search-results').display = False
        for button in self.query(Button):
            button.active_effect_duration = 0
        self.call_after_refresh(self._sync_controls)
        if self.graph:
            self.call_after_refresh(self.view.center_node, self.focused_key)

    def on_resize(self, event: events.Resize) -> None:
        self._fit_toolbar(event.size.width)

    def _fit_toolbar(self, width: int) -> None:
        # Reserve room for pending-file review even if it appears after resize.
        available = width - (13 if self.apply_ai.patch else 0)
        self.set_class(available < 90, 'narrow')
        self.set_class(available < 67, 'small')
        self.set_class(available < 44, 'tiny')
        self._sync_diff_badge()

    def _shortcut(self, name: str, default: str) -> str:
        bindings = getattr(getattr(self.app, 'session', None), 'keybindings', {})
        return key_label(bindings.get('lineage_' + name, default))

    def action_close(self) -> None:
        self.post_message(self.ActionRequested(self.focused_key, 'close'))

    def _sync_controls(self) -> None:
        if not self.is_mounted:
            return
        for name, binding, default, label in (
            ('find', 'search', 'slash', 'Find'), ('actions', 'menu', 'm', 'Actions'),
            ('inspect-node', 'inspector', 'i', 'Details'), ('end-trace', 'trace', 't', 'End trace'),
        ):
            self.query_one('#lineage-' + name, Button).label = f'{self._shortcut(binding, default)} {label}'
        self.query_one('#lineage-view').tooltip = Content('Filters, branches and camera · ' + self._shortcut('view', 'w'))
        self.query_one('#lineage-close').tooltip = Content('Close Lineage · ' + self._shortcut('close', 'ctrl+w'))
        self.query_one('#lineage-selector').tooltip = Content(
            f'Selector: {self.selector}\n'
            'Filter the graph by resource and depth, e.g. +orders+ --exclude stg_noisy or All'
        )
        for control in self.query('#lineage-toolbar Button, #lineage-selector'):
            if control.id in {'lineage-close', 'lineage-apply-ai', 'lineage-view'}:
                control.disabled = False
            else:
                control.disabled = self.graph is None
        active = []
        if self.neighborhood:
            active.append('Focus · ' + self._shortcut('isolate', 'z') + ' back')
        else:
            if excluded_tokens := self.selector_exclude_tokens():
                shown = ', '.join(excluded_tokens[:3])
                if len(excluded_tokens) > 3:
                    shown += f' +{len(excluded_tokens) - 3}'
                active.append(f'Excluding {len(excluded_tokens)}: {shown}')
            if self.filters:
                active.append('Filter: ' + ' or '.join(label for k, (label, _) in FILTERS.items() if k in self.filters))
        if self.tests:
            active.append('Tests')
        if not self.sources:
            active.append('Sources hidden')
        if not self.exposures:
            active.append('Exposures hidden')
        if self.columns:
            active.append('All columns')
        if self.influence_mode:
            active.append('Influence · joins, filters and grain, not values')
        state = self.query_one('#lineage-active-view', Static)
        state.display = bool(self.graph and active)
        state.update(' · '.join(active))
        self._sync_selection()
        self.query_one('#lineage-hop-controls').display = self.trace is not None
        multiple = bool(self.trace and len(self.trace.edges) > 1)
        self.query_one('#lineage-hop-prev').display = multiple
        self.query_one('#lineage-hop-next').display = multiple
        self._sync_diff_badge()
        self.update_status()

    def _sync_selection(self) -> None:
        if not self.is_mounted:
            return
        key = self.focused_key
        self.query_one('#lineage-actions', Button).disabled = not key
        inspect = self.query_one('#lineage-inspect-node', Button)
        inspect.disabled = not self.graph and not self.inspector.display
        inspect.set_class(self.inspector.display, 'active')
        review = self.review
        self.query_one('#lineage-trace-bar').display = review is not None
        button = self.query_one('#lineage-review', Button)
        button.display = review is not None
        button.disabled = not review or not review.models
        if review and self.graph:
            origin, column = review.origin
            label = self.query_one('#lineage-trace-label', Static)
            node = self.graph.node(origin)
            label.update(f'TRACE · {port_label(self.graph, origin, column)} · {review.evidence}')
            tip = f'{node.full_name}.{column} · Known downstream models only, not row influence.'
            if review.unresolved:
                names = ', '.join(self.graph.node(k).display_name for k in nsmallest(6, review.unresolved))
                tip += f'\nIncomplete evidence: {names}'
            label.tooltip = Content(tip)
            count = len(review.models)
            button.label = f'Review {count} {"model" if count == 1 else "models"}…' if count else 'No model picks'
            button.tooltip = Content(f'{self._shortcut("review_trace", "r")} · Review the origin model and known '
                                     'downstream value consumers. Use Scope → Downstream + for wider review.')
        self.inspector.sync()

    def toggle_inspector(self) -> None:
        if self.graph or self.inspector.display:
            self.inspector.display = not self.inspector.display
            self._sync_selection()
            self.focus_view()
            self.call_after_refresh(self.view.center_node, self.focused_key)

    def _statuses_changed(self) -> None:
        if self.filters and not self.neighborhood and self.graph:
            previous = self.focused_key
            self._rebuild()
            if previous != self.focused_key:
                self.view.center_node(self.focused_key)
        else:
            self.view.invalidate()
        self._sync_controls()

    def file_review(self, key: str, path: str) -> tuple[str, LinePatch | FileDiff, EntryKey | None] | None:
        """A card owns its authored file or a specific YAML declaration, never a sibling's edits."""
        patches, report = self.apply_ai.patch, self.impact_report
        if not path or not (patches or report):
            return None
        yaml_file = path.lower().endswith(('.yml', '.yaml'))
        if not yaml_file:
            if patches and path in patches:
                return path, patches[path], None
            if report and (diff := report.ai_file_diff(key, path)):
                return path, diff, None
            if not self.yaml_entries and not (report and report.ai_yaml_entries):
                return None
        resource = self.graph.index.resources.get(key) if self.graph else None
        if not resource:
            return None
        if not yaml_file:
            path = resource.properties_path
        entry = (resource.kind, resource.source, resource.name)
        if patches and entry in self.yaml_entries.get(path, ()):
            return path, patches[path], entry
        if report and entry in report.ai_yaml_entries.get(path, ()):
            return path, report.file_diffs[path], entry
        return None

    def has_file_review(self, key: str, path: str) -> bool:
        return self.file_review(key, path) is not None

    def set_pending_files(self, files: dict[str, LinePatch]) -> None:
        if files != self.apply_ai.patch:
            self.apply_ai.patch = files
            self.apply_ai.display = bool(files)
            self._fit_toolbar(self.size.width)
            self.yaml_entries = {p: staged_yaml_entries(patch) for p, patch in files.items()
                                 if p.lower().endswith(('.yml', '.yaml'))}
            single = next(iter(files)) if len(files) == 1 else ''
            entries = self.yaml_entries.get(single)
            self.apply_ai.label = 'Apply File' if single and not entries else 'Apply AI…'
            self.apply_ai.tooltip = (f'Apply the entire file: {single}' if single and not entries else
                                     'Apply a proposed dbt file or a single YAML entry')
            self._statuses_changed()

    def set_impact_report(self, report: LineageImpactReport | None) -> None:
        self.impact_report = report
        self._statuses_changed()

    def set_model_badges(self, badges: WorkspaceModelBadges) -> None:
        if badges.signature() != self.model_badges.signature():
            self.model_badges = badges
            self._badges_revision += 1
            self._statuses_changed()

    def toggle_multi_select(self, key: str) -> bool:
        if not self.graph or (key not in self.graph.nodes and key not in self.graph.test_nodes):
            return False
        self.multi_selected.symmetric_difference_update((key,))
        self._picks_changed()
        return key in self.multi_selected

    def set_picks(self, keys: frozenset[str]) -> None:
        self.multi_selected = set(keys)
        self._picks_changed()

    def _picks_changed(self) -> None:
        self.requested_review = None
        self.selection_revision += 1
        self._review_changed_at = monotonic()
        self.set_execution_scope(None)

    def clear_multi_select(self) -> None:
        if self.multi_selected:
            self.multi_selected.clear()
            self._picks_changed()

    @property
    def review_visible_keys(self) -> frozenset[str]:
        """Visibility after accepting a proposal removes the previous dbt ls overlay."""
        return self.visible_keys - self._scope_revealed if self._scope_revealed else self.visible_keys

    def set_execution_scope(self, scope: GraphSelectionScope | None) -> None:
        self.execution_scope = scope
        previous = self._scope_revealed
        self._scope_revealed = frozenset()
        if scope and self.graph:
            reveal = (scope.selected_keys | scope.excluded_keys | scope.indirect_test_keys) - (self.visible_keys - previous)
            self._scope_revealed = frozenset(k for k in reveal if k in self.graph.nodes or k in self.graph.test_nodes)
        if previous != self._scope_revealed:
            self._rebuild()
            self._sync_controls()
        else:
            self.view.invalidate()
            self.update_status()

    def _sync_diff_badge(self) -> None:
        if not self.is_mounted:
            return
        bar = self.query_one('#lineage-diff-bar')
        badge = self.query_one('#lineage-diff-badge', Static)
        report = self.impact_report
        if report is None:
            bar.display = False
            bar.remove_class('mode-git', 'mode-ai')
            return
        bar.display = True
        bar.set_class(report.mode.value == 'GIT_DIFF', 'mode-git')
        bar.set_class(report.mode.value == 'AI_REVIEW', 'mode-ai')
        is_shadow = report.mode.value == 'GIT_DIFF' and report.base_ref == 'shadow-base'
        inline = not self.has_class('tiny')
        self.query_one('#lineage-inspect-diff').display = inline
        self.query_one('#lineage-build-selector').display = inline
        self.query_one('#lineage-init-git').display = inline and is_shadow
        self.query_one('#lineage-compare-switch').display = inline and not is_shadow
        prefix = (
            f'BRANCH COMPARE · {report.label} (Read-only)'
            if report.mode.value == 'BRANCH_COMPARE'
            else f'AI REVIEW · {report.label} (Locked)'
            if report.mode.value == 'AI_REVIEW'
            else f'SHADOW DIFF (no .git) · {report.label}'
            if is_shadow
            else f'GIT DIFF · {report.label}'
        )
        badge.update(f'{prefix} · {report.summary_text()}')

    def update_status(self, error: str = '') -> None:
        if not self.is_mounted:
            return
        status = self.query_one('#lineage-status', Static)
        self.query_one('#lineage-clear-selection').display = bool(self.multi_selected)
        self.query_one('#lineage-scope', Button).label = f'Scope ({len(self.multi_selected)})'
        status.set_class(bool(error), 'error')
        if not self.graph:
            status.update(error or 'No lineage graph · open an indexed resource')
        else:
            parts = [error] if error else []
            if self.multi_selected:
                hidden = len(self.multi_selected - self.visible_keys)
                parts.append(f'{len(self.multi_selected)} picked' + (f' ({hidden} hidden)' if hidden else ''))
            if scope := self.execution_scope:
                parts.append(f'dbt ls ({scope.verb}): {scope.total_selected} selected, '
                             f'{len(scope.indirect_test_ids)} indirect tests, {len(scope.excluded_unique_ids)} excluded')
            elif self.review or self.multi_selected:
                parts.append('No scope resolved')
            if not self.visible_keys:
                parts.append(
                    'No matches · edit selector or filters'
                    if self.selector_exclude_tokens()
                    else 'No matches · View to adjust filters'
                )
            if self.graph.limited and not self.review:
                parts.append('Partial column evidence')
            if self.review:
                hidden_models = len(self.review.models - self.review_visible_keys)
                if hidden_models:
                    parts.append(f'{hidden_models} hidden in proposal')
                if self.review.partial or not self.review.models:
                    parts.append('Wider review: Scope → Downstream +')
            if not self.multi_selected and self.focused_key:
                pick = ' Pick individually' if self.review else ' Pick'
                parts.insert(0, self._shortcut('toggle_select', 'space') + pick)
            if not self.review and not error and not self.multi_selected and not self.execution_scope:
                total = len(self.visible_keys)
                parts.append(f'{total} {"node" if total == 1 else "nodes"} · {round(self.view.zoom * 100)}%')
                if self.focused_key:
                    parts.append(self._shortcut('columns', 'c') + ' columns · ' + self._shortcut('trace', 't') + ' trace')
            if self.view.zoom <= 0.15:
                parts.append('Overview limited · ' + self._shortcut('search', 'slash') + ' find')
            status.update(' · '.join(parts))

    def set_graph(self, graph: LineageGraph, focus: str = '') -> None:
        previous = self.graph
        if previous is graph:
            if focus and focus != self.focused_key:
                self.focus_node(focus, center=False, notify=False)
            return
        previous_focus = self.focused_key
        self.graph = graph
        available = graph.nodes.keys() | graph.test_nodes.keys()
        for removed in self._box_offsets.keys() - available:
            del self._box_offsets[removed]
        self._revealed.intersection_update(available)
        if self.neighborhood and self.neighborhood.root not in available:
            self.neighborhood = None
        self.expanded.intersection_update(available)
        self.multi_selected.intersection_update(available)
        self.execution_scope = None
        self.selection_revision += 1
        self.requested_review = None
        self._review_changed_at = monotonic()
        self._scope_revealed = frozenset()
        if previous is None:
            self.selector = 'All'
            self.focused_key = focus if focus in available else next(iter(graph.roots), next(iter(graph.nodes), ''))
        elif focus in available:
            self.focused_key = focus
        elif self.focused_key not in available:
            self.focused_key = next(iter(graph.roots), next(iter(graph.nodes), ''))
            self.selected_column = ''
        if self._trace_origin:
            key, column = self._trace_origin
            if key in graph.nodes and any(field.name == column for field in graph.node(key).columns):
                self._pin(graph.trace(key, column), (key, column))
            else:
                self._pin(None, None)
                self.selected_column = ''
        if self.focused_key and (self.focused_key != previous_focus or not any(
                c.name == self.selected_column for c in graph.node(self.focused_key).columns)):
            self.selected_column = self._traced_column(self.focused_key)
        try:
            selected = graph.select(self.selector, tests=self.tests, sources=self.sources, exposures=self.exposures)
        except ValueError:
            self.selector = 'All'
            selected = graph.select('All', tests=self.tests, sources=self.sources, exposures=self.exposures)
        self._rebuild(selected)
        self._sync_controls()
        if self.is_mounted:
            selector_input = self.query_one('#lineage-selector', Input)
            with selector_input.prevent(Input.Changed):
                selector_input.value = self.selector
            if previous is None:
                self.call_after_refresh(self.view.center_node, self.focused_key)

    def _route_pair(self, layout: GraphLayout, source: str, target: str,
                    source_row: float = 1.5, target_row: float = 1.5) -> tuple[Cubic, ...]:
        if source not in self._box_offsets and target not in self._box_offsets:
            return route_edge(layout, source, target, source_row=source_row, target_row=target_row)
        a, b = layout.boxes[source], layout.boxes[target]
        sx, sy = a.x + a.width, a.y + source_row
        tx, ty = b.x, b.y + target_row
        if tx >= sx + 2.0:
            middle = (sx + tx) / 2
            return (Cubic(sx, sy, middle, sy, middle, ty, tx, ty),)
        spread = max(6.0, min(18.0, (sx - tx) * 0.35 + 6.0))
        return (Cubic(sx, sy, sx + spread, sy, tx - spread, ty, tx, ty),)

    @staticmethod
    def _cubics_bounds(cubics: tuple[Cubic, ...]) -> tuple[float, float, float, float]:
        xs = tuple(value for cubic in cubics for value in (cubic.x0, cubic.x1, cubic.x2, cubic.x3))
        ys = tuple(value for cubic in cubics for value in (cubic.y0, cubic.y1, cubic.y2, cubic.y3))
        return min(xs), min(ys), max(xs), max(ys)

    def _apply_offsets(self, base: GraphLayout) -> GraphLayout:
        if not self._box_offsets:
            return base
        boxes = {}
        for key, box in base.boxes.items():
            position = self._box_offsets.get(key)
            boxes[key] = NodeBox(key, *position, box.width, box.height, box.rank) if position else box
        return GraphLayout(MappingProxyType(boxes), base.ranks, base.edges, base.width, base.height, base.cyclic)

    def load_positions(self, store: LineagePositions) -> None:
        self.position_store = store
        self._box_offsets = store.load()
        if store.error:
            self.notify(store.error, severity='warning')

    def save_positions(self) -> None:
        if self.position_store and not self.position_store.error:
            try:
                self.position_store.save(self._box_offsets)
            except ValueError as error:
                self.notify(str(error), title='Layout not saved', severity='warning')

    def reset_layout(self) -> None:
        self._box_offsets.clear()
        self.save_positions()
        self._rebuild()
        self.view.center_node(self.focused_key)

    def move_node(self, key: str, dx: float, dy: float, *, save: bool = True) -> None:
        layout = self.graph_layout
        if layout is None or key not in layout.boxes or (dx == 0.0 and dy == 0.0):
            return
        boxes = dict(layout.boxes)
        box = boxes[key]
        self._box_offsets[key] = box.x + dx, box.y + dy
        if save:
            self.save_positions()
        boxes[key] = NodeBox(box.key, box.x + dx, box.y + dy, box.width, box.height, box.rank)
        self.graph_layout = GraphLayout(MappingProxyType(boxes), layout.ranks, layout.edges,
                                        layout.width, layout.height, layout.cyclic)
        self._node_order = tuple(sorted(boxes, key=lambda item: (boxes[item].y, item)))
        self._node_tops = tuple(boxes[item].y for item in self._node_order)
        for index, (source, target, _, traced) in enumerate(self._routes):
            if source == key or target == key:
                source_row, target_row = self._route_ports[index]
                cubics = self._route_pair(self.graph_layout, source, target, source_row, target_row)
                self._routes[index] = (source, target, cubics, traced)
                self._route_bounds[index] = self._cubics_bounds(cubics)
        self._layout_revision += 1
        self.view.invalidate()

    def _rebuild(self, selected: frozenset[str] | None = None) -> None:
        if not self.graph:
            return
        if self.neighborhood:
            selected = self.neighborhood.visible(self.graph, sources=self.sources, exposures=self.exposures, tests=self.tests)
        else:
            if selected is None:
                selected = self.graph.select(self.selector, tests=self.tests, sources=self.sources, exposures=self.exposures)
            selected = matching_nodes(self.graph, selected, self.filters, self.model_badges,
                                      self.impact_report, self.has_file_review)
        if self._scope_revealed:
            self._scope_revealed = self._scope_revealed - selected - self._revealed
        self.visible_keys = frozenset(selected | self._revealed | self._scope_revealed)
        traced = {key for key, _ in self.trace.columns if key in self.visible_keys} if self.trace else set()
        if self.focused_key not in self.visible_keys:
            origin = self._trace_origin[0] if self._trace_origin else ''
            self.focused_key = origin if origin in traced else min(traced or self.visible_keys, default='')
            self.selected_column = self._traced_column(self.focused_key)
            self.hops.follow_cursor()
        self.effective_expanded = (self.visible_keys if self.columns else
                                   frozenset(self.visible_keys.intersection(self.expanded) | traced))
        layout = self._apply_offsets(layout_graph(self.graph, self.visible_keys, self.effective_expanded))
        self.graph_layout = layout
        self._node_order = tuple(sorted(layout.boxes, key=lambda key: (layout.boxes[key].y, key)))
        self._node_tops = tuple(layout.boxes[key].y for key in self._node_order)
        self._routes = [(source, target, self._route_pair(layout, source, target), False)
                        for source, target in layout.edges]
        self._route_ports = [(1.5, 1.5)] * len(self._routes)
        if self.trace:
            ports = {(key, column.name): position + 1.5 for key in traced
                     for position, column in enumerate(self.graph.node(key).columns)}
            for edge in self.trace.edges:
                if edge.source_model not in traced or edge.target_model not in traced:
                    continue
                s_row = ports[edge.source_model, edge.source_col]
                t_row = ports[edge.target_model, edge.target_col]
                cubics = self._route_pair(layout, edge.source_model, edge.target_model,
                                          source_row=s_row, target_row=t_row)
                self._routes.append((edge.source_model, edge.target_model, cubics, True))
                self._route_ports.append((s_row, t_row))
        self._route_bounds = [self._cubics_bounds(cubics) for _, _, cubics, _ in self._routes]
        self._layout_revision += 1
        self.view.invalidate()
        self.hops.refresh()

    def clear(self) -> None:
        self.graph, self.graph_layout = None, None
        self._pin(None, None)
        self._scope_revealed = frozenset()
        self.selection_revision += 1
        self.focused_key = self.selected_column = ''
        self.visible_keys = self.effective_expanded = frozenset()
        self.expanded.clear()
        self._revealed.clear()
        self.neighborhood = None
        self.filters.clear()
        self.position_store = None
        self.multi_selected.clear()
        self.execution_scope = None
        self._box_offsets.clear()
        self._routes.clear()
        self._route_ports.clear()
        self._route_bounds.clear()
        self._layout_revision += 1
        self._node_order = self._node_tops = ()
        self._search_matches.clear()
        self._selector_matches.clear()
        self._selector_navigated = False
        self.view.tooltip = self.hops.tooltip = None
        self.view.invalidate()
        if self.is_mounted:
            self._hide_selector_results()
            self.close_search(restore_focus=False)
            self.query_one('#lineage-search', Input).value = ''
            self.query_one('#lineage-search-results', OptionList).clear_options()
            self.query_one('#lineage-selector-results', OptionList).clear_options()
        self._sync_controls()

    def focus_view(self) -> None:
        self.view.focus()

    def _traced_column(self, key: str) -> str:
        if not key or not self.graph or not self.trace:
            return ''
        if self._trace_origin and key == self._trace_origin[0]:
            return self._trace_origin[1]
        return next((c.name for c in self.graph.node(key).columns if (key, c.name) in self.trace.columns), '')

    def focus_node(self, key: str, *, center: bool = True, notify: bool = True, column: str = '') -> None:
        if not self.graph or key not in self.graph.nodes and key not in self.graph.test_nodes:
            return
        changed = key != self.focused_key
        self.focused_key = key
        if changed or column:
            self.selected_column = column or self._traced_column(key)
            self.hops.follow_cursor()
        if key not in self.visible_keys:
            self._revealed.add(key)
            self._rebuild()
            self.update_status()
        if center:
            self.update_status()
            self.view.center_node(key)
        self.view.invalidate()
        if changed or column:
            self._sync_selection()
        if changed and notify:
            self.post_message(self.Focused(key))

    def _pin(self, trace: ColumnTrace | None, origin: tuple[str, str] | None) -> None:
        self.trace, self._trace_origin = trace, origin
        self.requested_review = None
        self.review = TraceReview.from_trace(self.graph, origin, trace) if self.graph and origin and trace else None
        self._trace_operations.clear()
        if trace:
            for edge in trace.edges:
                port = edge.target_model, edge.target_col
                if port not in self._trace_operations:
                    op = operation_label(edge)
                    self._trace_operations[port] = (f'{op} · line {edge.line}', op) if edge.line else (op,)
        self._review_changed_at = monotonic()

    def follow_column(self, key: str, column: str) -> None:
        if self.trace and (key, column) in self.trace.columns:
            self.focus_hop(key, column)
        else:
            self.show_trace(key, column)

    def request_review(self) -> None:
        if self.review and self.review.models:
            self.requested_review = self.review
            self.post_message(self.ActionRequested(self.review.origin[0], 'review-trace'))

    def show_trace(self, key: str, column: str, *, notify: bool = True) -> None:
        if not self.graph:
            return
        try:
            trace = self.graph.trace(key, column)
        except ValueError as error:
            self.update_status(str(error))
            return
        changed = self._trace_origin != (key, column)
        self.focus_node(key, center=False, notify=notify)
        self.selected_column = column
        self._pin(trace, (key, column))
        self.hops.position = 0
        self.hops.follow_cursor(initial=True)
        self._rebuild()
        self.view.zoom = max(1.0, self.view.zoom)
        self._sync_controls()
        self.view.center_node(key)
        if changed and notify:
            self.post_message(self.TraceChanged(key, column))

    def clear_trace(self, *, notify: bool = True, center: bool = True) -> None:
        changed = self.trace is not None or bool(self.selected_column)
        self._pin(None, None)
        self.selected_column = ''
        self._rebuild()
        self._sync_controls()
        if center:
            self.view.center_node(self.focused_key)
        if changed and notify:
            self.post_message(self.TraceChanged(self.focused_key))

    def focus_hop(self, key: str, column: str) -> None:
        self.focus_node(key, center=False, column=column)
        self.view.center_node(key)
        self.focus_view()

    def toggle_columns(self) -> None:
        key = self.focused_key
        if not self.graph or not key:
            return
        if key in self.effective_expanded:
            if self._traced_column(key):
                self.update_status('Trace keeps these columns open · ' + self._shortcut('trace', 't') + ' to end trace')
                return
            if self.columns:
                self.expanded.update(self.visible_keys)
                self.columns = False
            self.expanded.discard(key)
            self.selected_column = ''
        else:
            self.expanded.add(key)
            columns = self.graph.node(key).columns
            self.selected_column = columns[0].name if columns else ''
            self.view.zoom = max(1.0, self.view.zoom)
        self._rebuild()
        self._sync_controls()
        self.view.center_node(key)

    def _change_view(self, selected: frozenset[str] | None = None) -> None:
        previous = self.focused_key
        self._revealed.clear()
        self._scope_revealed = frozenset()
        self._rebuild(selected)
        if previous != self.focused_key and self.focused_key:
            self.post_message(self.Focused(self.focused_key))
        self._sync_controls()
        self.view.center_node(self.focused_key)

    def toggle_filter(self, name: str) -> None:
        if name == 'clear':
            self.filters.clear()
        elif name in FILTERS:
            self.filters.symmetric_difference_update((name,))
        else:
            return
        self.neighborhood = None
        self._change_view()

    def toggle_focus(self) -> None:
        if self.neighborhood:
            self.focused_key = self.neighborhood.root
            self.selected_column = self._traced_column(self.focused_key)
            self.neighborhood = None
        elif self.focused_key:
            self.neighborhood = Neighborhood(self.focused_key)
        else:
            return
        self._change_view()

    def branch_open(self, key: str, direction: str) -> bool:
        return self.neighborhood is not None and (key, direction) in self.neighborhood.branches

    def branch_count(self, key: str, direction: str) -> int:
        graph = self.graph
        if not graph or not key:
            return 0
        neighbors = graph.neighbors(key, direction)
        if self.sources and self.exposures:
            return len(neighbors)
        return sum((self.sources or graph.node(k).kind != 'source') and
                   (self.exposures or graph.node(k).kind != 'exposure') for k in neighbors)

    def toggle_branch(self, direction: str) -> None:
        key = self.focused_key
        if not self.branch_count(key, direction):
            return
        if not self.neighborhood or key in self._revealed or key in self._scope_revealed:
            self.neighborhood = Neighborhood(key)
        self.neighborhood.branches.symmetric_difference_update(((key, direction),))
        self._change_view()

    def selector_exclude_tokens(self) -> tuple[str, ...]:
        if not self.graph:
            return ()
        try:
            return parse_selector_expression(self.selector, known_keys=self.graph._node_keys).exclude_tokens
        except ValueError:
            return ()

    def is_excluded_in_selector(self, key: str) -> bool:
        return bool(self.graph and selector_excludes_node(self.graph, self.selector, key))

    def exclude_from_selector(self, key: str, *, upstream: bool = False, downstream: bool = False) -> bool:
        return self.exclude_nodes_from_selector(((key, upstream, downstream),))

    def exclude_nodes_from_selector(self, exclusions: Iterable[tuple[str, bool, bool]]) -> bool:
        if not self.graph:
            return False
        try:
            updated = selector_with_exclusions(self.graph, self.selector, exclusions)
        except ValueError as error:
            self.update_status(str(error))
            return False
        return self.apply_selector(updated)

    def remove_from_selector_exclusions(self, key: str) -> bool:
        if not self.graph:
            return False
        try:
            updated = selector_without_exclusion(self.graph, self.selector, key)
        except ValueError as error:
            self.update_status(str(error))
            return False
        return self.apply_selector(updated)

    def clear_selector_exclusions(self) -> bool:
        if not self.graph:
            return False
        try:
            updated = selector_without_exclusions(self.graph, self.selector)
        except ValueError as error:
            self.update_status(str(error))
            return False
        return self.apply_selector(updated)

    def apply_selector(self, selector: str) -> bool:
        if not self.graph:
            return False
        try:
            selected = self.graph.select(selector, tests=self.tests, sources=self.sources, exposures=self.exposures)
        except ValueError as error:
            self.update_status(str(error))
            return False
        self.selector = selector.strip()
        self.neighborhood = None
        if self.is_mounted:
            selector_input = self.query_one('#lineage-selector', Input)
            with selector_input.prevent(Input.Changed):
                selector_input.value = self.selector
                selector_input.cursor_position = len(self.selector)
        self._change_view(selected)
        return True

    def _selector_token_span(self, value: str, cursor: int | None = None) -> tuple[str, str, str, str, str, bool]:
        pos = len(value) if cursor is None else max(0, min(cursor, len(value)))
        start = pos
        while start > 0 and not value[start - 1].isspace():
            start -= 1
        end = pos
        while end < len(value) and not value[end].isspace():
            end += 1
        before, token, after = value[:start], value[start:end], value[end:]
        in_exclude = False
        for prior in before.split():
            if prior == '--exclude':
                in_exclude = True
            elif prior in {'--select', '-s'}:
                in_exclude = False
        match = _SELECTOR_PARTS.match(token)
        if not match:
            return before, '', token.strip(), '', after, in_exclude
        return before, match.group(1), match.group(2).strip(), match.group(3), after, in_exclude

    def _project_matches(self, query: str, *, selector_only: bool = False) -> list[_ProjectMatch]:
        if not self.graph:
            return []
        folded = query.casefold().strip()

        def fuzzy(primary: str, secondary: str = '') -> tuple[int, int, int, int] | None:
            if not folded:
                return (0, 0, 0, len(primary))
            p = primary.casefold()
            if p == folded:
                return (0, 0, 0, len(p))
            if p.startswith(folded):
                return (1, 0, 0, len(p))
            idx = p.find(folded)
            if idx >= 0:
                return (2, 0, idx, len(p))
            haystack = p + (' ' + secondary.casefold() if secondary else '')
            pos, gaps, first = -1, 0, -1
            for ch in folded:
                found = haystack.find(ch, pos + 1)
                if found < 0:
                    return None
                if first < 0:
                    first = found
                gaps += found - pos - 1
                pos = found
            return (3 if first < len(p) else 4, gaps, first, len(p))

        kind_order = {'model': 0, 'source': 1, 'seed': 1, 'snapshot': 1, 'exposure': 2,
                      'metric': 2, 'semantic_model': 2, 'analysis': 2, 'test': 3, 'unit_test': 3, 'column': 4}
        kind_tag = {'model': 'MDL', 'source': 'SRC', 'seed': 'SEED', 'snapshot': 'SNAP',
                    'exposure': 'EXP', 'metric': 'MET', 'semantic_model': 'SEM',
                    'analysis': 'ANA', 'test': 'TST', 'unit_test': 'UTST', 'column': 'COL'}
        scored: list[tuple[tuple, _ProjectMatch]] = []
        for node in self.graph.nodes.values():
            token = self.graph.selector_token(node.key)
            if not selector_only or token is not None:
                rank = fuzzy(node.display_name, node.full_name)
                if rank is not None:
                    tag = kind_tag.get(node.kind, node.kind.upper()[:4])
                    scored.append((
                        (rank[0], kind_order.get(node.kind, 2), rank[1], rank[2], rank[3], node.key),
                        _ProjectMatch(node.kind, node.key, '', token or node.display_name,
                                      f'[{tag}] {node.display_name} · {node.full_name}'),
                    ))
            if selector_only:
                continue
            for column in node.columns:
                qualified = f'{node.display_name}.{column.name}'
                col_rank = fuzzy(column.name, f'{qualified} {node.full_name}')
                if col_rank is not None:
                    # Also check direct match on qualified `model.column`.
                    q_rank = fuzzy(qualified, node.full_name)
                    if q_rank is not None and q_rank < col_rank:
                        col_rank = q_rank
                    col_type = compact_type(column.type)
                    scored.append((
                        (col_rank[0], kind_order['column'], col_rank[1], col_rank[2], col_rank[3],
                         node.key, column.name),
                        _ProjectMatch('column', node.key, column.name, qualified,
                                      f'[COL] {qualified} · {col_type} · {node.full_name}'),
                    ))
        seen_tests: set[str] = set()
        for node in self.graph.test_nodes.values():
            seen_tests.add(node.key)
            token = self.graph.selector_token(node.key)
            if selector_only and token is None:
                continue
            rank = fuzzy(node.display_name, node.full_name)
            if rank is not None:
                tag = kind_tag.get(node.kind, 'TST')
                scored.append((
                    (rank[0], kind_order['test'], rank[1], rank[2], rank[3], node.key),
                    _ProjectMatch('test', node.key, '', token or node.display_name,
                                  f'[{tag}] {node.display_name} · {node.full_name}'),
                ))
        if not selector_only:
            for node in self.graph.nodes.values():
                for test in node.tests:
                    if test.key in seen_tests:
                        continue
                    seen_tests.add(test.key)
                    test_name = f'{test.type}({test.column})' if test.column else test.type
                    rank = fuzzy(test_name, f'{node.display_name} {test.key}')
                    if rank is not None:
                        scored.append((
                            (rank[0], kind_order['test'], rank[1], rank[2], rank[3], node.key, test.key),
                            _ProjectMatch('test', node.key, test.column or '', node.display_name,
                                          f'[TST] {test_name} · on {node.display_name}'),
                        ))
        return [match for _, match in nsmallest(12, scored, key=lambda pair: pair[0])]

    def _activate_match(self, match: _ProjectMatch) -> None:
        if not self.graph:
            return
        if match.column:
            self.follow_column(match.key, match.column)
        else:
            self.focus_node(match.key)
            self.call_after_refresh(self.view.center_node, self.focused_key)

    def _hide_selector_results(self) -> None:
        self._selector_navigated = False
        if self.is_mounted:
            self.query_one('#lineage-selector-results').display = False

    def _update_selector_suggestions(self, value: str) -> None:
        if not self.graph or not self.is_mounted:
            return
        options = self.query_one('#lineage-selector-results', OptionList)
        selector_input = self.query_one('#lineage-selector', Input)
        before, _, core, _, _, in_exclude = self._selector_token_span(value, selector_input.cursor_position)
        if not core or core.casefold() == 'all' or core.startswith('-'):
            self._selector_matches = []
            options.clear_options()
            options.display = False
            self._selector_navigated = False
            return
        multi_term = in_exclude or bool(before.strip())
        matches = self._project_matches(core, selector_only=multi_term)
        self._selector_matches = matches
        self._selector_navigated = False
        options.clear_options()
        if not matches:
            options.display = False
            return
        options.add_options([Content(match.label) for match in matches])
        options.highlighted = 0
        options.display = True

    def _choose_selector_match(self, position: int | None, *, apply: bool = True) -> bool:
        if position is None or not (0 <= position < len(self._selector_matches)):
            return False
        match = self._selector_matches[position]
        selector_input = self.query_one('#lineage-selector', Input)
        self._hide_selector_results()
        before, prefix, _, suffix, after, in_exclude = self._selector_token_span(
            selector_input.value, selector_input.cursor_position,
        )
        multi_term = in_exclude or bool(before.strip())
        if not multi_term and (
            match.kind == 'column'
            or (match.kind == 'test' and match.key in (self.graph.test_nodes if self.graph else {}))
        ):
            with selector_input.prevent(Input.Changed):
                selector_input.value = self.selector
            self._activate_match(match)
            self.focus_view()
            return True
        completed = f'{before}{prefix}{match.insert}{suffix}{after}'
        cursor_pos = len(before) + len(prefix) + len(match.insert) + len(suffix)
        with selector_input.prevent(Input.Changed):
            selector_input.value = completed
            selector_input.cursor_position = cursor_pos
        if apply:
            if self.apply_selector(completed):
                self.focus_view()
        return True

    @on(Input.Changed, '#lineage-selector')
    def _selector_changed(self, event: Input.Changed) -> None:
        event.stop()
        if self.query_one('#lineage-selector', Input).has_focus:
            self._update_selector_suggestions(event.value)

    @on(events.DescendantBlur)
    def _selector_blurred(self, event: events.DescendantBlur) -> None:
        if event.widget.id == 'lineage-selector':
            focused = self.app.focused if self.is_mounted else None
            if focused is None or focused.id != 'lineage-selector-results':
                self._hide_selector_results()

    @on(OptionList.OptionSelected, '#lineage-selector-results')
    def _selector_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._choose_selector_match(event.option_index, apply=True)

    @on(Input.Submitted, '#lineage-selector')
    def _selector_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        options = self.query_one('#lineage-selector-results', OptionList)
        if options.display and self._selector_navigated and self._selector_matches:
            if self._choose_selector_match(options.highlighted, apply=True):
                return
        self._hide_selector_results()
        if self.apply_selector(event.value):
            self.focus_view()

    def open_view_menu(self) -> None:
        graph, key = self.graph, self.focused_key
        choices = []

        def item(name: str, label: str, *, checked: bool | None = None, enabled: bool = True) -> None:
            mark = '✓ ' if checked else '  ' if checked is not None else ''
            choices.append(Option(mark + label, id=name, disabled=not enabled or (not graph and name != 'compare')))

        for name, (label, _) in FILTERS.items():
            item('filter-' + name, label, checked=name in self.filters)
        item('filter-clear', 'Clear filters', enabled=bool(self.filters))
        excluded_tokens = self.selector_exclude_tokens()
        item(
            'exclude-clear',
            f'Clear exclusions ({len(excluded_tokens)})' if excluded_tokens else 'Clear exclusions',
            enabled=bool(excluded_tokens),
        )
        for name in ('tests', 'sources', 'exposures', 'columns'):
            item(name, 'All columns' if name == 'columns' else name.title(), checked=getattr(self, name))
        item('influence', 'Influence · rows, not values', checked=self.influence_mode)
        if self.has_class('small'):
            item('find', 'Find · ' + self._shortcut('search', 'slash'))
            item('inspect-node', 'Details · ' + self._shortcut('inspector', 'i'), checked=self.inspector.display)
        if self.has_class('tiny'):
            item('actions', 'Actions · ' + self._shortcut('menu', 'm'), enabled=bool(key))
            if self.impact_report:
                item('inspect-diff', 'Inspect Diff', enabled=bool(key))
                item('build-selector', 'dbt Build selector…')
                if self.impact_report.mode.value == 'GIT_DIFF' and self.impact_report.base_ref == 'shadow-base':
                    item('init-git', 'Init Git…')
        item('compare', 'Compare…')
        item('focus', ('Back' if self.neighborhood else 'Focus node') + ' · ' + self._shortcut('isolate', 'z'),
             enabled=bool(key or self.neighborhood))
        for direction, shortcut in (('upstream', 'u'), ('downstream', 'd')):
            count = self.branch_count(key, direction)
            sign = '−' if self.branch_open(key, direction) else '+'
            item(direction, f'{direction.title()} {sign}{count} · {self._shortcut(direction, shortcut)}', enabled=bool(count))
        item('fit', 'Fit view · ' + self._shortcut('fit', 'f'))
        item('zoom-in', 'Zoom in · ' + self._shortcut('zoom_in', 'plus,equals'))
        item('zoom-out', 'Zoom out · ' + self._shortcut('zoom_out', 'minus'))
        item('zoom-reset', 'Reset zoom · ' + self._shortcut('zoom_reset', '0'))
        item('reset-layout', 'Reset layout · all cards', enabled=bool(self._box_offsets))

        def chosen(name: str | None) -> None:
            if self.is_on_screen:
                self.focus_view()
                if name and self.graph is graph and self.focused_key == key:
                    self._control(name)

        self.app.push_screen(_ViewMenu(choices, self.query_one('#lineage-view', Button)), chosen)

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        name = (event.button.id or '').removeprefix('lineage-')
        event.stop()
        if name == 'view':
            self.open_view_menu()
        elif name == 'close':
            self.action_close()
        elif name not in ('review', 'clear-selection', 'end-trace') or event.time >= self._review_changed_at:
            self.focus_view()
            self._control(name)

    def _control(self, name: str) -> None:
        if name in {'compare', 'compare-switch', 'inspect-diff', 'build-selector', 'init-git', 'scope'}:
            action = 'compare' if name == 'compare-switch' else 'execution-scope' if name == 'scope' else name
            self.post_message(self.ActionRequested(self.focused_key, action))
        elif not self.graph:
            return
        elif name == 'find':
            self.open_search()
        elif name == 'review':
            self.request_review()
        elif name == 'end-trace':
            self.clear_trace()
        elif name == 'inspect-node':
            self.toggle_inspector()
        elif name == 'focus':
            self.toggle_focus()
        elif name in ('upstream', 'downstream'):
            self.toggle_branch(name)
        elif name.startswith('filter-'):
            self.toggle_filter(name.removeprefix('filter-'))
        elif name == 'exclude-clear':
            self.clear_selector_exclusions()
        elif name == 'clear-selection':
            self.clear_multi_select()
        elif name == 'reset-layout':
            self.reset_layout()
        elif name == 'influence':
            self.influence_mode = not self.influence_mode
            self.view.invalidate()
            self._sync_controls()
        elif name in {'tests', 'sources', 'exposures'}:
            old = getattr(self, name)
            setattr(self, name, not old)
            try:
                selected = self.graph.select(self.selector, tests=self.tests, sources=self.sources, exposures=self.exposures)
            except ValueError as error:
                setattr(self, name, old)
                self.update_status(str(error))
                return
            self._change_view(selected)
        elif name == 'columns':
            self.columns = not self.columns
            self.expanded.clear()
            if self.columns:
                self.view.zoom = max(1.0, self.view.zoom)
            else:
                self.selected_column = self._traced_column(self.focused_key)
            self._rebuild()
            self._sync_controls()
            self.view.center_node(self.focused_key)
        elif name == 'fit':
            self.view.action_fit()
        elif name == 'zoom-reset':
            self.view.action_reset()
        elif name in ('zoom-in', 'zoom-out'):
            self.view.action_zoom(1.2 if name == 'zoom-in' else 1 / 1.2)
        elif name == 'actions':
            self.view.action_menu()
        elif name in ('hop-prev', 'hop-next'):
            self.hops.action_step(-1 if name == 'hop-prev' else 1)

    def open_search(self) -> None:
        if self.graph and self.is_mounted:
            self._hide_selector_results()
            search = self.query_one('#lineage-search', Input)
            search.display = self.query_one('#lineage-search-results').display = True
            search.focus()
            self._search(search.value)

    def close_search(self, *, restore_focus: bool = True) -> None:
        if self.is_mounted:
            was_open = self.query_one('#lineage-search').display
            self.query_one('#lineage-search').display = False
            self.query_one('#lineage-search-results').display = False
            if restore_focus and self.display and (was_open or self.has_focus_within):
                self.focus_view()

    def _search(self, query: str) -> None:
        if not self.graph:
            return
        top = self._project_matches(query)
        self._search_matches = top
        options = self.query_one('#lineage-search-results', OptionList)
        options.clear_options()
        options.add_options([Content(match.label) for match in top])
        options.highlighted = 0 if top else None
        if not top:
            self.update_status('No indexed source, model, test, or column matches this search')
        else:
            self.update_status()

    @on(Input.Changed, '#lineage-search')
    def _search_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._search(event.value)

    def _choose_search(self, position: int | None) -> None:
        if position is not None and 0 <= position < len(self._search_matches):
            match = self._search_matches[position]
            self.close_search()
            self._activate_match(match)

    @on(Input.Submitted, '#lineage-search')
    def _search_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._choose_search(self.query_one('#lineage-search-results', OptionList).highlighted)

    @on(OptionList.OptionSelected, '#lineage-search-results')
    def _search_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._choose_search(event.option_index)
