"""Selection details for the full lineage graph, from the canvas's cached snapshot."""
from __future__ import annotations

from collections import Counter
from time import monotonic
from typing import TYPE_CHECKING

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from .lineage_explore import port_label, transformation_detail

if TYPE_CHECKING:
    from datapug_dbt.dbt_lineage import ColumnTrace, LineageGraph, LineageNode
    from .lineage_canvas import LineageCanvas


class _ResizeGrip(Static, can_focus=True):
    BINDINGS = [Binding('left', 'resize(2)', 'Widen', show=False),
                Binding('right', 'resize(-2)', 'Narrow', show=False)]
    ALLOW_SELECT = False

    def __init__(self, inspector: GraphInspector) -> None:
        super().__init__('┊', id='lineage-inspector-grip')
        self.inspector = inspector
        self.tooltip = 'Drag or use Left / Right to resize'
        self._start: tuple[int, int] | None = None

    def action_resize(self, delta: int) -> None:
        self.inspector.resize_panel(self.inspector.size.width + delta)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            event.stop()
            self.focus()
            self._start = event.screen_x, self.inspector.size.width
            self.capture_mouse()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._start is not None:
            event.stop()
            x, width = self._start
            self.inspector.resize_panel(width + x - event.screen_x)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._start is not None:
            event.stop()
            self.cancel()

    def on_mouse_release(self) -> None:
        self._start = None

    def cancel(self) -> None:
        if self._start is not None:
            self._start = None
            self.release_mouse()

    def on_hide(self) -> None:
        self.cancel()

    def on_unmount(self) -> None:
        self.cancel()


class GraphInspector(Horizontal):
    """Dock in the graph body, switching to a separate layout layer in tight spaces."""

    BINDINGS = [Binding('escape', 'dismiss_inspector', 'Close inspector', show=False)]
    DEFAULT_CSS = """
    GraphInspector { dock: right; width: 42; height: 100%; max-width: 100%; background: $panel; color: $text; }
    #lineage-inspector-grip {
        width: 1; height: 100%; background: $primary 30%; content-align: center middle; pointer: ew-resize;
    }
    #lineage-inspector-grip:hover, #lineage-inspector-grip:focus { background: $primary; }
    GraphInspector Horizontal { height: 1; }
    GraphInspector Button { height: 1; min-width: 0; width: 1fr; margin: 0 1 0 0; padding: 0; }
    GraphInspector Button:focus { text-style: bold reverse; }
    #lineage-inspector-title {
        width: 1fr; height: 1; padding-left: 1; text-style: bold; text-wrap: nowrap; text-overflow: ellipsis;
    }
    #lineage-inspector-close { width: 4; margin: 0; }
    #lineage-inspector-details { padding: 0 1; scrollbar-size: 1 1; }
    #lineage-inspector-details:focus { background-tint: $primary 6%; }
    #lineage-inspector-actions { margin: 1 0 0 0; }
    #lineage-inspector-identity { margin-bottom: 1; }
    #lineage-inspector-evidence { color: $text-muted; }
    #lineage-inspector-selection { text-style: bold; color: $accent; }
    GraphInspector .section { text-style: bold; margin-top: 1; background: $primary 15%; }
    GraphInspector OptionList { height: auto; max-height: 6; scrollbar-size: 1 1; background: $panel; }
    GraphInspector OptionList:blur > .option-list--option-highlighted { background: $panel; color: $text; }
    """

    _MIN_WIDTH = 30
    _MAX_WIDTH = 72
    _GRAPH_WIDTH = 60
    _SECTIONS = ('columns', 'upstream', 'downstream', 'tests')

    def __init__(self, canvas: LineageCanvas) -> None:
        super().__init__(id='lineage-graph-inspector')
        self.display = False
        self.canvas = canvas
        self._grip = _ResizeGrip(self)
        self._preferred = 42
        self._body_width = 0
        self._graph: LineageGraph | None = None
        self._key = ''
        self._selected_at = 0.0
        self._trace: ColumnTrace | None = None
        self._column = ''
        self._headings = {name: Static(markup=False, classes='section', id=f'lineage-inspector-{name}-title')
                          for name in self._SECTIONS}
        self._lists = {name: OptionList(id=f'lineage-inspector-{name}', compact=True, markup=False)
                       for name in self._SECTIONS}

    def compose(self) -> ComposeResult:
        yield self._grip
        with Vertical():
            with Horizontal():
                yield Static('Node inspector', markup=False, id='lineage-inspector-title')
                yield Button(Content('[x]'), id='lineage-inspector-close', compact=True,
                             tooltip='Close inspector (Esc)')
            with VerticalScroll(id='lineage-inspector-details'):
                yield Static(markup=False, id='lineage-inspector-identity')
                yield Static(markup=False, id='lineage-inspector-status')
                with Horizontal(id='lineage-inspector-actions'):
                    yield Button('Edit', id='lineage-inspector-edit', name='edit', compact=True)
                    yield Button('Show', id='lineage-inspector-show', name='show', compact=True)
                    yield Button('Menu', id='lineage-inspector-menu', name='menu', compact=True)
                with Horizontal(id='lineage-inspector-review'):
                    yield Button('Diff', id='lineage-inspector-diff', name='inspect-diff', compact=True)
                    yield Button('AI…', id='lineage-inspector-ai', name='ai-prompt', compact=True)
                for name in self._SECTIONS:
                    yield self._headings[name]
                    if name == 'columns':
                        yield Static(markup=False, id='lineage-inspector-selection')
                    yield self._lists[name]
                yield Static(markup=False, id='lineage-inspector-evidence')

    def on_mount(self) -> None:
        # A fixed-width child needn't receive a Resize when just its parent narrows.
        self.screen.screen_layout_refresh_signal.subscribe(self, self._fit_body, immediate=True)

    def _fit_body(self, _screen=None) -> None:
        if not self.display or not isinstance(self.parent, Horizontal):
            return
        width = self.parent.content_size.width
        if not width or width == self._body_width:
            return
        self._grip.cancel()
        self._body_width = width
        # A dock only reserves space in its own layer. Both layers are clipped to
        # the body, unlike a screen overlay which could obscure graph controls.
        self.styles.layer = 'inspector' if width < self._GRAPH_WIDTH + 42 else 'default'
        self.styles.width = self._clamp(self._preferred)

    def _clamp(self, width: int) -> int:
        available = self._body_width if self.layer == 'inspector' else self._body_width - self._GRAPH_WIDTH
        return min(available, self._MAX_WIDTH, max(self._MIN_WIDTH, width))

    def resize_panel(self, width: int) -> None:
        self._preferred = self._clamp(width)
        self.styles.width = self._preferred

    def action_dismiss_inspector(self) -> None:
        self._grip.cancel()
        if self.display:
            self.canvas.toggle_inspector()

    def _text(self, field: str, value: str) -> None:
        widget = self.query_one(f'#lineage-inspector-{field}', Static)
        if widget.content != value:
            widget.update(value)
        widget.display = bool(value)

    def sync(self) -> None:
        """Synchronously revoke old targets; never remount controls on cursor moves."""
        if not self.is_mounted:
            return
        if not self.display:
            self._grip.cancel()
            self._graph = self._trace = None
            self._key = self._column = ''
            return
        self._fit_body()
        canvas = self.canvas
        graph, key = canvas.graph, canvas.focused_key
        if not graph or not key or key not in graph.nodes and key not in graph.test_nodes:
            self._grip.cancel()
            self._graph = self._trace = None
            self._key = self._column = ''
            self._text('title', 'Node inspector')
            self._text('identity', 'Select a node to inspect.' if graph else 'No lineage graph.')
            for field in ('selection', 'status', 'evidence'):
                self._text(field, '')
            for name in self._SECTIONS:
                self._headings[name].update('')
                self._headings[name].display = self._lists[name].display = False
                self._lists[name].clear_options()
            for button in self.query('#lineage-inspector-details Button'):
                button.display = False
            return

        changed = self._graph is not graph or key != self._key
        node = graph.node(key)
        if changed:
            self._graph, self._key = graph, key
            # A queued Button.Pressed from the old node must not target the new one.
            self._selected_at = monotonic()
            self._describe(graph, node)
            self.query_one('#lineage-inspector-details', VerticalScroll).scroll_home(animate=False)
        self._status_and_actions(node)
        if changed or self._trace is not canvas.trace or self._column != canvas.selected_column:
            self._sync_columns(node, changed or self._trace is not canvas.trace)

    def _section(self, name: str, options: list[Option], summary: str = '') -> None:
        heading, rows = self._headings[name], self._lists[name]
        heading.update(f'{name.title()} ({len(options)}){summary}')
        heading.display = True
        rows.display = bool(options)
        if options:
            rows.set_options(options)
            rows.highlighted = 0
        else:
            rows.clear_options()

    def _describe(self, graph: LineageGraph, node: LineageNode) -> None:
        key = node.key
        resource = graph.index.resources.get(key)
        self._text('title', node.display_name)
        identity = [resource.label if resource else f'{node.display_name} [{node.kind}]']
        if resource and resource.artifact_materialized:
            identity.append(f'Materialized (manifest): {resource.artifact_materialized}')
        if node.relation:
            identity.append(f'Relation: {node.relation}')
        elif resource and resource.artifact_relation:
            identity.append(f'Relation (manifest): {resource.artifact_relation}')
        elif node.schema or node.database:
            identity.append(node.full_name)
        if node.path:
            identity.append(node.path)
        if node.dirty:
            identity.append('Unsaved changes')
        evidence = graph.node_evidence.get(key)
        lines = []
        if evidence:
            lines.append(('Evidence: ' if evidence.complete else 'Partial evidence: ') + ', '.join(evidence.sources))
            lines.extend(evidence.reasons)
        self._text('evidence', '\n'.join(lines))

        upstream = graph.upstream.get(key, ())
        if key in graph.test_nodes:
            upstream = tuple(k for k in graph.index.upstream.get(key, ()) if k in graph.nodes)
            for owner in upstream:
                result = next((test for test in graph.nodes[owner].tests if test.key == key), None)
                if result:
                    identity.append(f'Test status: {result.status}')
                    break
        self._text('identity', '\n'.join(identity))
        self.query_one('#lineage-inspector-edit').display = bool(node.path)
        show = self.query_one('#lineage-inspector-show', Button)
        show.display = bool(node.path)
        show.label = 'Show SQL' if node.path.lower().endswith('.sql') else 'Show'
        self.query_one('#lineage-inspector-ai').display = True
        self.query_one('#lineage-inspector-menu').display = True

        for name, keys in (('upstream', upstream), ('downstream', graph.downstream.get(key, ()))):
            self._section(name, [Option(graph.nodes[k].full_name, id=k) for k in keys])
        counts = Counter(test.status for test in node.tests)
        summary = ''.join(f' · {count} {status}' for status, count in counts.items())
        self._section('tests', [Option(' · '.join(filter(None, (test.column, test.type, test.status))),
                                       id=test.key, disabled=test.key not in graph.test_nodes)
                                for test in node.tests], summary)

    def _status_and_actions(self, node: LineageNode) -> None:
        canvas = self.canvas
        badges = canvas.model_badges.for_node(node.key, node_path=node.path, kind=node.kind,
                                               name=node.display_name, package=node.package)
        report = canvas.impact_report
        lines = list(badges.tooltip_lines())
        if not badges.failed and badges.run_status not in {'pass', 'stale_pass'}:
            lines.insert(0, 'Last run: ' + ('FAILED' if badges.run_status == 'fail' else 'unknown'))
        if not badges.ai_pending and canvas.has_file_review(node.key, node.path):
            lines.append('Pending AI edits')
        if report and (impact := report.impact_for(node.key)):
            lines.append(f'Diff ({report.label}): {impact.status.value.replace("_", " ")}')
        self._text('status', '\n'.join(lines))
        self.query_one('#lineage-inspector-diff').display = report is not None

    def _sync_columns(self, node: LineageNode, rebuild: bool) -> None:
        self._trace, self._column = self.canvas.trace, self.canvas.selected_column
        trace = self._trace
        if rebuild:
            options = []
            for field in node.columns:
                traced = trace is not None and (node.key, field.name) in trace.columns
                label = field.name + (f' · {field.type}' if field.type else '')
                options.append(Option(('◆ ' if traced else '') + label, id=field.name))
            self._section('columns', options, ' · Enter to trace' if options else '')
        rows = self._lists['columns']
        selected = next((i for i, field in enumerate(node.columns) if field.name == self._column), None)
        rows.highlighted = selected if selected is not None else (0 if node.columns else None)
        detail = f'Cursor: {self._column}' if selected is not None else ''
        if trace is not None and self.canvas.review and self._graph:
            origin = port_label(self._graph, *self.canvas.review.origin)
            detail += ('\n' if detail else '') + f'◆ Trace: {origin}'
            inputs = [edge for edge in trace.edges if (edge.target_model, edge.target_col) == (node.key, self._column)]
            for edge in inputs[:3]:
                source = port_label(self._graph, edge.source_model, edge.source_col)
                detail += f'\nFrom {source} · {transformation_detail(edge)}'
            if len(inputs) > 3:
                detail += f'\n+{len(inputs) - 3} more traced inputs'
        self._text('selection', detail)

    def _current(self) -> bool:
        return (self.display and self._graph is not None and self._graph is self.canvas.graph
                and self._key == self.canvas.focused_key)

    @on(OptionList.OptionSelected)
    def _navigate(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        rows, target = event.option_list, event.option_id
        if (not self._current() or not target or event.option_index >= rows.option_count or
                rows.get_option_at_index(event.option_index) is not event.option):
            return
        if rows is self._lists['columns']:
            self.canvas.follow_column(self._key, target)
        else:
            self.canvas.focus_node(target)
        self.canvas.focus_view()

    @on(Button.Pressed)
    def _request(self, event: Button.Pressed) -> None:
        event.stop()
        button = event.button
        if button.id == 'lineage-inspector-close':
            self.action_dismiss_inspector()
        elif self._current() and event.time >= self._selected_at and button.display and button.name:
            self.canvas.post_message(self.canvas.ActionRequested(self._key, button.name))
