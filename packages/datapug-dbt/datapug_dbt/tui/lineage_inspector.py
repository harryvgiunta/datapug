"""A one-hop inspector. The project graph lives in the editor canvas, not a tree."""
from __future__ import annotations

from typing import TYPE_CHECKING

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.widgets import Button, Collapsible, Select, Static

from datapug_dbt.dbt_lineage import LineageGraph, compact_type, layer_badge
from .model_badges import EMPTY_BADGES, ModelBadges, WorkspaceModelBadges

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp
    from .dbt_authoring import _Feedback
    from datapug_dbt.dbt_index import DbtIndex


class LineageRow(Horizontal, can_focus=True):
    BINDINGS = [Binding('enter', 'activate', 'Open'), Binding('up,k', 'step(-1)', 'Previous', show=False),
                Binding('down,j', 'step(1)', 'Next', show=False)]
    DEFAULT_CSS = """
    LineageRow { height: 1; width: 1fr; min-width: 0; }
    LineageRow:focus { background: $primary 20%; text-style: bold; }
    LineageRow:hover { background: $primary 10%; }
    LineageRow.traced { color: $primary; text-style: bold; }
    LineageRow .lineage-pill { width: 4; color: $text-muted; }
    LineageRow .lineage-name { width: 1fr; min-width: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    LineageRow .lineage-badges { width: auto; max-width: 24; margin-left: 1; color: $text-muted;
                               text-wrap: nowrap; text-overflow: ellipsis; }
    """

    class Chosen(Message):
        def __init__(self, row: LineageRow) -> None:
            super().__init__()
            self.row = row

    def __init__(self, label: str, *, kind: str, key: str = '', column: str = '', pill: str = '',
                 badges: str | Text = '', tooltip: str = '', path: str = '', row: int = 0,
                 base_badges: str = '', base_tooltip: str = '') -> None:
        super().__init__(classes='lineage-row')
        self.kind, self.key, self.column = kind, key, column
        self.label, self.pill, self.badges = label, pill, badges
        self.base_badges = base_badges or (badges if isinstance(badges, str) else badges.plain)
        self.base_tooltip = base_tooltip or tooltip or label
        self.path, self.row = path, row
        self.tooltip = Content(tooltip or label)

    def compose(self) -> ComposeResult:
        if self.pill:
            yield Static(self.pill, classes='lineage-pill', markup=False)
        yield Static(self.label, classes='lineage-name', markup=False)
        if self.badges or self.kind == 'model':
            widget = Static(self.badges, classes='lineage-badges', markup=False)
            widget.display = bool(self.badges)
            yield widget

    def update_status_badges(self, status_badges: ModelBadges) -> None:
        if self.kind != 'model':
            return
        combined = Text()
        if status_badges.any:
            combined.append_text(status_badges.rich_text())
            if self.base_badges:
                combined.append(' ')
        if self.base_badges:
            combined.append(self.base_badges, style='dim')
        self.badges = combined
        if self.is_mounted:
            try:
                badge_widget = self.query_one('.lineage-badges', Static)
                badge_widget.display = bool(combined.plain)
                badge_widget.update(combined)
            except Exception:
                pass
        tip_lines = [self.base_tooltip, *status_badges.tooltip_lines()]
        self.tooltip = Content('\n'.join(tip_lines))

    def action_activate(self) -> None:
        self.post_message(self.Chosen(self))

    def on_click(self, event: events.Click) -> None:
        if event.button == 1:
            event.stop()
            self.focus()
            self.action_activate()

    def action_step(self, direction: int) -> None:
        inspector = next(parent for parent in self.ancestors if isinstance(parent, DbtLineage))
        rows = [r for r in inspector.query(LineageRow) if all(p.display for p in (r, *r.ancestors))]
        if self in rows:
            rows[(rows.index(self) + direction) % len(rows)].focus()


class DbtLineage(Vertical, can_focus=True):
    BINDINGS = [Binding('g', 'open_graph', 'Open Graph', id='lineage_inspector_open')]
    DEFAULT_CSS = """
    DbtLineage { height: 1fr; min-width: 0; }
    #lineage-heading { height: 1; }
    #lineage-title { width: 1fr; text-style: bold; text-wrap: nowrap; text-overflow: ellipsis; }
    #lineage-layer { width: auto; color: $primary; margin-left: 1; }
    #lineage-open { height: 1; min-width: 0; width: 100%; padding: 0; margin: 0; }
    #lineage-resource { height: 3; margin: 0; }
    #lineage-sections { height: 1fr; padding: 0; }
    DbtLineage Collapsible { padding: 0; margin: 0; border: none; }
    DbtLineage CollapsibleTitle { padding: 0; }
    DbtLineage Collapsible > Contents { padding: 0; }
    DbtLineage .lineage-list { height: auto; }
    #lineage-summary { height: auto; max-height: 3; color: $text-muted; }
    #lineage-problems { height: 1; min-width: 0; width: 100%; padding: 0; }
    """

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__()
        self.ide = ide
        self.graph: LineageGraph | None = None
        self.key = ''
        self.path = ''
        self._generation = 0
        self._limits: dict[str, int] = dict.fromkeys(('upstream', 'columns', 'downstream', 'tests'), 100)

    def compose(self) -> ComposeResult:
        with Horizontal(id='lineage-heading'):
            yield Static('Open a dbt resource', id='lineage-title', markup=False)
            yield Static('', id='lineage-layer', markup=False)
        yield Button('Open Graph · G', id='lineage-open', compact=True, disabled=True,
                     tooltip='Open the full lineage editor tab (G here; Alt+L in the workspace)')
        yield Select([], allow_blank=True, id='lineage-resource', prompt='Resource in this file')
        with VerticalScroll(id='lineage-sections'):
            for section in self._limits:
                with Collapsible(title=section.title() + ' (0)', collapsed=section == 'tests', id='lineage-' + section):
                    yield Vertical(classes='lineage-list', id='lineage-' + section + '-rows')
        yield Button('Problems', id='lineage-problems', compact=True)
        yield Button('Explain Evidence', id='lineage-explain-evidence', compact=True,
                     tooltip='Explain provenance and any dynamic Jinja or analysis gaps for this node')
        yield Static('Offline · indexed dependencies only', id='lineage-summary', markup=False)

    def on_mount(self) -> None:
        self.query_one('#lineage-resource').display = False
        self.query_one('#lineage-problems').display = False
        self.query_one('#lineage-explain-evidence').display = False

    def focus_view(self) -> None:
        row = next((r for r in self.query(LineageRow) if r.is_on_screen), None)
        button = self.query_one('#lineage-open', Button)
        # Keep G scoped to the inspector while the project is still indexing.
        (row or (self if button.disabled else button)).focus()

    def clear(self, label: str, *, project: LineageGraph | None = None) -> None:
        self._generation += 1
        self.graph = project
        self.key = self.path = ''
        title = self.query_one('#lineage-title', Static)
        title.update(label)
        title.tooltip = None
        self.query_one('#lineage-layer', Static).update('')
        self.query_one('#lineage-open', Button).disabled = project is None
        self.query_one('#lineage-sections').display = False
        self.query_one('#lineage-resource').display = False
        self.query_one('#lineage-explain-evidence').display = False
        summary = ''
        if project is not None:
            count = len(project.nodes)
            summary = f'{count} indexed resource{"s" if count != 1 else ""} · Offline'
        self.query_one('#lineage-summary', Static).update(summary)

    async def show(self, index: DbtIndex | None, path: str, feedback: _Feedback) -> None:
        graph = feedback.graph
        problems = len(feedback.analysis.diagnostics) + len(feedback.index_notes)
        button = self.query_one('#lineage-problems', Button)
        button.display = bool(problems)
        button.label = f'Problems ({problems})'
        if graph is None:
            self.clear('Project index unavailable' if feedback.index_notes else 'Open a dbt project')
            return
        if not graph.nodes:
            self.clear('No lineage resources indexed')
            return
        if not graph.roots or not path:
            self.clear('Project lineage', project=graph)
            return
        self.graph = graph
        if path != self.path:
            self.path = path
            self.key = graph.roots[0]
            self._limits = dict.fromkeys(self._limits, 100)
            self.query_one('#lineage-tests', Collapsible).collapsed = True
        if self.key not in graph.roots:
            self.key = graph.roots[0]
        selector = self.query_one('#lineage-resource', Select)
        with self.prevent(Select.Changed):
            selector.set_options([(graph.nodes[key].display_name, key) for key in graph.roots])
            selector.value = self.key
        selector.display = len(graph.roots) > 1
        await self._populate()

    async def _populate(self) -> None:
        graph, key = self.graph, self.key
        if graph is None or key not in graph.nodes:
            return
        self._generation += 1
        generation = self._generation
        node = graph.nodes[key]
        status_snapshot = getattr(self.ide, 'model_badges', None) or WorkspaceModelBadges.empty()
        self._update_heading(node, status_snapshot)
        self.query_one('#lineage-layer', Static).update(layer_badge(node.layer))
        self.query_one('#lineage-open', Button).disabled = False
        self.query_one('#lineage-sections').display = True
        self.query_one('#lineage-explain-evidence').display = True
        node_ev = graph.node_evidence.get(key)
        if node_ev is not None:
            src_summary = ', '.join(node_ev.sources)
            if node_ev.dynamic_constructs:
                summary_text = f'{src_summary} · Unresolved due to dynamic Jinja ({", ".join(node_ev.dynamic_constructs[:2])})'
            elif not node_ev.complete:
                summary_text = f'{src_summary} · Partial column evidence'
            else:
                summary_text = f'Evidence: {src_summary} · Offline'
        else:
            summary_text = (
                'Partial column evidence · focus a card to inspect nearby SQL' if graph.limited else
                'Offline · indexed dependencies only'
            )
        self.query_one('#lineage-summary', Static).update(summary_text)
        groups = {
            'upstream': tuple(graph.nodes[k] for k in graph.upstream.get(key, ())
                              if graph.nodes[k].kind in {'model', 'source', 'seed', 'snapshot'}),
            'columns': node.columns,
            'downstream': tuple(graph.nodes[k] for k in graph.downstream.get(key, ())
                                if graph.nodes[k].kind in {'model', 'seed', 'snapshot', 'exposure'}),
            'tests': node.tests,
        }
        names = {}
        for n in graph.nodes.values():
            names[n.display_name] = names.get(n.display_name, 0) + 1
        for section, entries in groups.items():
            parent = self.query_one('#lineage-' + section + '-rows', Vertical)
            await parent.remove_children()
            if generation != self._generation:
                return
            self.query_one('#lineage-' + section, Collapsible).title = f'{section.title()} ({len(entries)})'
            rows = []
            for item in entries[:self._limits[section]]:
                if section == 'columns':
                    marks = {'not_null': 'NN', 'unique': 'UQ', 'relationships': 'REL', 'accepted_values': 'AV'}
                    labels = tuple(dict.fromkeys(marks.get(t.type.rsplit('.', 1)[-1], 'T') for t in item.tests))
                    dtype = compact_type(item.type)
                    badges = f'{dtype} {" ".join(labels)}'.strip()
                    if len(badges) > 10:
                        badges = f'{dtype} {labels[0]}+{len(labels) - 1}'
                    rows.append(LineageRow(item.name, kind='column', key=key, column=item.name,
                                          badges=badges,
                                          tooltip=f'{node.full_name}.{item.name}\n{item.type or "Unknown type"}' +
                                          ''.join(f'\n{t.type}: {t.status}' for t in item.tests)))
                elif section == 'tests':
                    label = f'{item.column} · {item.type}' if item.column else item.type
                    rows.append(LineageRow(label, kind='test', key=item.key, path=item.path, row=item.row,
                                          badges={'pass': 'PASS', 'fail': 'FAIL'}.get(item.status, '?'), tooltip=label))
                else:
                    label = item.display_name
                    if names[label] > 1:
                        resource = graph.index.resources.get(item.key)
                        qualifier = item.schema or (resource.package if resource else '')
                        label += f' · {qualifier}' if qualifier else ''
                    item_badges = status_snapshot.for_node(
                        item.key, node_path=item.path, kind=item.kind, name=item.display_name,
                    )
                    col_count = str(len(item.columns))
                    rendered_badges = Text()
                    if item_badges.any:
                        rendered_badges.append_text(item_badges.rich_text())
                        rendered_badges.append(' ')
                    rendered_badges.append(col_count, style='dim')
                    tip = '\n'.join([item.full_name, *item_badges.tooltip_lines()])
                    rows.append(LineageRow(label, kind='model', key=item.key, pill=layer_badge(item.layer),
                                          badges=rendered_badges, tooltip=tip, path=item.path,
                                          base_badges=col_count, base_tooltip=item.full_name))
            if len(entries) > self._limits[section]:
                rows.append(Button(f'More ({len(entries) - self._limits[section]})', name=section,
                                   classes='lineage-more', compact=True))
            if not rows:
                rows.append(Static('None indexed' if section != 'columns' else 'No known columns', markup=False))
            await parent.mount(*rows)
        self.highlight_trace()

    @on(Select.Changed, '#lineage-resource')
    async def _resource_changed(self, event: Select.Changed) -> None:
        event.stop()
        if self.graph and event.value in self.graph.roots:
            self.key = str(event.value)
            await self._populate()

    @on(Button.Pressed, '.lineage-more')
    async def _more(self, event: Button.Pressed) -> None:
        event.stop()
        assert event.button.name is not None
        self._limits[event.button.name] += 100
        await self._populate()

    @on(Button.Pressed, '#lineage-open')
    def action_open_graph(self) -> None:
        workspace = self.ide.lineage
        if self.graph is workspace.graph and workspace.current:
            workspace.open_graph(self.key)

    @on(Button.Pressed, '#lineage-problems')
    def _problems(self) -> None:
        self.ide.action_dbt_problems()

    @on(Button.Pressed, '#lineage-explain-evidence')
    def _explain_evidence(self) -> None:
        if self.key:
            self.ide.lineage.explain_evidence(self.key)

    @on(LineageRow.Chosen)
    def _choose(self, event: LineageRow.Chosen) -> None:
        event.stop()
        if not self.key or not self.ide.dbt_authoring.current:
            return
        row = event.row
        if row.kind == 'column':
            self.ide.lineage.select_column(row.key, row.column, jump=True)
            self.highlight_trace()
        elif row.kind == 'test':
            if row.path:
                self.ide.open_dbt_file(self.ide._dbt_home, row.path, row=row.row)
        else:
            self.ide.lineage.open_node(row.key)

    def _update_heading(self, node, status_snapshot: WorkspaceModelBadges) -> None:
        title = self.query_one('#lineage-title', Static)
        node_badges = status_snapshot.for_node(
            node.key, node_path=node.path, kind=node.kind, name=node.display_name,
        )
        heading = Text(node.display_name)
        if node_badges.any:
            heading.append(' ')
            heading.append_text(node_badges.rich_text())
        title.update(heading)
        title.tooltip = Content('\n'.join([node.full_name, *node_badges.tooltip_lines()]))

    def refresh_badges(self, status_snapshot: WorkspaceModelBadges | None = None) -> None:
        if not self.is_mounted or self.graph is None or self.key not in self.graph.nodes:
            return
        snapshot = status_snapshot or getattr(self.ide, 'model_badges', None) or WorkspaceModelBadges.empty()
        self._update_heading(self.graph.nodes[self.key], snapshot)
        for row in self.query(LineageRow):
            if row.kind == 'model' and row.key in self.graph.nodes:
                item = self.graph.nodes[row.key]
                row.update_status_badges(snapshot.for_node(
                    item.key, node_path=item.path, kind=item.kind, name=item.display_name,
                ))

    def highlight_trace(self) -> None:
        trace = self.ide.lineage.trace
        columns = trace.columns if trace else frozenset()
        keys = {key for key, _ in columns}
        for row in self.query(LineageRow):
            row.set_class((row.key, row.column) in columns if row.kind == 'column' else row.key in keys, 'traced')
