"""Ephemeral lineage editor tab and explicit, source-guarded IDE actions."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from datapug.dbt import DbtError
from datapug.dbt_lineage import ColumnTrace, LineageGraph
from datapug.dbt_run import prepare_dbt_run
from datapug.sql import relation_parts, quote_identifier
from .lineage_canvas import LineageCanvas
from .lineage_inspector import DbtLineage

if TYPE_CHECKING:
    from .app import DataPugApp
    from .dbt_authoring import _Site


class LineageActions(ModalScreen[str | None]):
    BINDINGS = [Binding('escape', 'cancel', 'Cancel')]
    DEFAULT_CSS = """
    LineageActions { align: center middle; }
    LineageActions OptionList { width: 64; max-width: 90%; height: auto; max-height: 90%;
                               border: round $primary; background: $surface; }
    """

    def __init__(self, graph: LineageGraph, key: str) -> None:
        super().__init__()
        self.graph, self.key = graph, key

    def compose(self) -> ComposeResult:
        node = self.graph.node(self.key)
        build = node.kind in {'model', 'seed', 'snapshot'} and bool(node.path)
        choices = [Option('Open SQL', id='open', disabled=not node.path),
                   Option('Open in Split', id='split', disabled=not node.path)]
        for name, before, after in (('build', '', ''), ('build-up', '+', ''),
                                    ('build-down', '', '+'), ('build-both', '+', '+')):
            choices.append(Option(Content(f'dbt build -s {before}{node.display_name}{after}'), id=name, disabled=not build))
        choices.extend((Option('Preview / Query Table', id='preview', disabled=node.kind not in {'model', 'source', 'seed', 'snapshot'}),
                        Option("Copy ref('…')" if node.kind != 'source' else "Copy source('…')", id='copy',
                               disabled=node.kind not in {'model', 'source', 'seed', 'snapshot'})))
        menu = OptionList(*choices, id='lineage-node-actions', markup=False)
        menu.border_title = Content(node.display_name)
        yield menu

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    @on(OptionList.OptionSelected)
    def _choose(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option_id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class LineageWorkspace:
    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self.graph: LineageGraph | None = None
        self.trace: ColumnTrace | None = None
        self.selected: tuple[str, str] | None = None
        self.root = ''
        self.requested_focus = ''
        self.is_open = self.visible = self.split = False
        self._context: tuple | None = None

    def context(self) -> tuple | None:
        ide = self.ide
        if not ide.session.dbt_enabled or ide.function_mode:
            return None
        home = ide._dbt_home
        return (ide._workspace_key, id(ide.session.source), home, ide.session.dbt_target_settings(home), ide.session.dialect)

    @property
    def current(self) -> bool:
        authoring = self.ide.dbt_authoring
        if self.graph is None or self._context != self.context() or self.graph is not authoring._feedback.graph:
            return False
        published, current = authoring._published, authoring._site()
        # A focus-only neighborhood request does not invalidate cached navigation.
        # Document, source, metadata and settings changes still revoke every action.
        return (published is not None and current is not None and
                (current == published or replace(current, graph_focus=published.graph_focus) == published))

    @property
    def canvas(self) -> LineageCanvas:
        return self.ide.query_one(LineageCanvas)

    def reset(self) -> None:
        self.graph = None
        self.trace = None
        self.selected = None
        self.root = self.requested_focus = ''
        self.is_open = self.visible = self.split = False
        self.canvas.clear()

    def sync(self) -> None:
        context = self.context()
        if context != self._context:
            self._context = context
            self.reset()
        self.canvas.display = self.visible and not self.ide.function_mode
        self.ide.query_one('#dbt-compile-split').set_class(self.visible and not self.split, 'lineage-full')
        tab = self.ide.query_one('#lineage-tab')
        tab.display = self.is_open and not self.ide.function_mode
        tab.set_class(self.visible, 'active-lineage-tab')
        self.ide.query_one('#active-page-tab').set_class(self.visible and not self.split, 'inactive-document-tab')

    def dirty_paths(self, home: str) -> frozenset[str]:
        """Reuse the existing Git snapshot and draft baselines; no file or Git I/O."""
        ide = self.ide
        dirty = {link['path'] for _, link, draft in ide._dbt_page_drafts(home) if draft.dirty}
        badge = ide.git_badge
        status = badge._snapshot[0] if badge._target == (home, ide._workspace_key) else None
        if status is not None:
            project = Path(home)
            for change in status.changes:
                path = Path(status.root) / change.path
                if path.is_relative_to(project):
                    dirty.add(path.relative_to(project).as_posix())
        return frozenset(dirty)

    def publish(self, site: _Site, graph: LineageGraph | None) -> None:
        self.sync()
        self.graph = graph
        if graph is None:
            self.trace = None
            self.canvas.clear()
            return
        if self.root not in graph.nodes:
            self.root = next(iter(graph.roots), '')
        if self.selected:
            key, column = self.selected
            if key in graph.nodes and any(c.name == column for c in graph.nodes[key].columns):
                self.trace = graph.trace(key, column)
            else:
                self.selected = None
                self.trace = None
        if self.is_open:
            focus = self.canvas.focused_key or self.requested_focus or self.root
            self.canvas.set_graph(graph, focus=focus)
            if self.selected and self.canvas.trace != self.trace:
                self.canvas.show_trace(*self.selected, notify=False)

    def open_graph(self, key: str = '') -> None:
        ide = self.ide
        if not ide.session.dbt_enabled or ide.function_mode or ide._modal_open() or not ide._finish_yaml_edit():
            return
        self.sync()
        if key:
            self.root = key
            self.requested_focus = key
        elif not self.root and self.graph and self.graph.roots:
            self.root = self.requested_focus = self.graph.roots[0]
        self.is_open = self.visible = True
        self.split = False
        ide.palette.close()
        ide.workspace_layout.show_editor()
        ide._sync_layout()
        if self.graph:
            self.canvas.set_graph(self.graph, focus=self.root)
            if self.selected:
                self.canvas.show_trace(*self.selected, notify=False)
        ide.call_after_refresh(self.canvas.focus_view)
        ide.dbt_authoring.request()

    def show_sql(self) -> None:
        if self.visible:
            self.visible = self.split = False
            self.ide._sync_layout()

    def close(self) -> None:
        self.is_open = self.visible = self.split = False
        self.requested_focus = ''
        self.ide._sync_layout()
        self.ide._focus_editor()

    def _match_schema_node(self, dataset: str) -> str:
        """Resolve an Explorer Schema table name to its matching LineageGraph node key."""
        graph = self.graph
        if graph is None:
            return ''
        parts = relation_parts(dataset, dialect=graph.index.dialect) or (dataset,)
        folded_parts = tuple(part.casefold() for part in parts)
        table_name = folded_parts[-1]
        schema_name = folded_parts[-2] if len(folded_parts) >= 2 else ''
        best: tuple[int, str] | None = None
        for node in graph.nodes.values():
            score: int | None = None
            if node.relation:
                node_parts = tuple(p.casefold() for p in (relation_parts(node.relation, dialect=graph.index.dialect) or (node.relation,)))
                if node_parts == folded_parts:
                    score = 0
                elif len(node_parts) >= 2 and len(folded_parts) >= 2 and node_parts[-2:] == folded_parts[-2:]:
                    score = 1
                elif node_parts[-1] == table_name and (not schema_name or not node.schema or node.schema.casefold() == schema_name):
                    score = 2
            if score is None:
                resource = graph.index.resources.get(node.key)
                res_schema = (node.schema or (resource.source if resource and resource.kind == 'source' else '')).casefold()
                res_name = ((resource.name if resource else node.display_name) or node.display_name).casefold()
                if schema_name and res_schema == schema_name and res_name == table_name:
                    score = 1
                elif node.display_name.casefold() == table_name or res_name == table_name:
                    score = 2 if (not schema_name or not res_schema or res_schema == schema_name) else 3
                elif node.full_name.casefold() == '.'.join(folded_parts):
                    score = 1
            if score is not None:
                candidate = (score, node.key)
                if best is None or candidate < best:
                    best = candidate
        return best[1] if best is not None else ''

    def focus_schema_target(self, dataset: str, column: str = '') -> bool:
        """Focus or trace a Schema tree table/column inside the open Lineage canvas."""
        if not self.visible or self.graph is None:
            return False
        key = self._match_schema_node(dataset)
        if not key:
            message = f'No lineage node matches {dataset}'
            self.canvas.update_status(message)
            self.ide._set_status(message)
            return False
        node = self.graph.node(key)
        if column:
            matched_col = next((col.name for col in node.columns if col.name.casefold() == column.casefold()), '')
            if matched_col:
                self.canvas.show_trace(key, matched_col)
                self.canvas.focus_view()
                self.ide._set_status(f'Traced {node.display_name}.{matched_col} in Lineage')
                return True
            if self.canvas.trace is not None:
                self.canvas.clear_trace(center=False)
            self.canvas.focus_node(key, center=True)
            self.focus_node(key)
            self.canvas.focus_view()
            message = f'Focused {node.display_name} · column {column} not indexed in lineage'
            self.canvas.update_status(message)
            self.ide._set_status(message)
            return True
        if self.canvas.trace is not None:
            self.canvas.clear_trace(center=False)
        self.canvas.focus_node(key, center=True)
        self.focus_node(key)
        self.canvas.update_status(f'Focused {node.display_name}')
        self.ide._set_status(f'Focused {node.display_name} in Lineage')
        return True

    def focus_node(self, key: str) -> None:
        graph = self.graph
        if graph is None or key not in graph.nodes or self._context != self.context():
            return
        node = graph.nodes[key]
        if key not in graph.analyzed_keys and node.path.lower().endswith('.sql'):
            self.requested_focus = key
            self.ide.dbt_authoring.request()

    def select_column(self, key: str, column: str, *, jump: bool = False) -> None:
        if not self.current:
            return
        graph = self.graph
        assert graph is not None
        self.selected = (key, column) if column else None
        self.trace = graph.trace(key, column) if column else None
        if self.visible and self.canvas.trace != self.trace:
            if column:
                self.canvas.show_trace(key, column, notify=False)
            else:
                self.canvas.clear_trace(notify=False)
        self.ide.query_one(DbtLineage).highlight_trace()
        if jump and column:
            node = graph.nodes[key]
            field = next(c for c in node.columns if c.name == column)
            if field.offset is not None and node.path:
                text = graph.index.read(node.path)
                # Navigate the indexed authored location, never a stale converted preview offset.
                row = (field.line or 1) - 1
                start = text.rfind('\n', 0, field.offset) + 1
                site = self.ide.dbt_authoring._published
                assert site is not None
                self.ide.dbt_authoring._open_resource(site, graph.index, node.path, row, field.offset - start)
        self.focus_node(key)

    def open_node(self, key: str, *, split: bool = False) -> None:
        if not self.current:
            return
        graph = self.graph
        assert graph is not None
        node = graph.node(key)
        if not node.path:
            self.ide._set_status('No authored file for this catalog or package resource.')
            return
        home, workspace = self.ide._dbt_home, self.ide._workspace_key
        self.show_sql()
        self.ide.open_dbt_file(home, node.path, row=node.row)
        link = self.ide._dbt_file
        if split and link and (link['project_dir'], link['path'], self.ide._workspace_key) == (home, node.path, workspace):
            self.is_open = self.visible = self.split = True
            self.ide._sync_layout()
            self.canvas.set_graph(graph, focus=key)
            self.ide.editor.focus()

    def menu(self, key: str) -> None:
        if not self.current or self.ide._modal_open():
            return
        graph, context = self.graph, self._context
        assert graph is not None

        def selected(action: str | None) -> None:
            if action and self.graph is graph and self._context == context and self.current:
                self.perform(key, action)

        self.ide.push_screen(LineageActions(graph, key), selected)

    def reference(self, key: str) -> str:
        assert self.graph is not None
        resource = self.graph.index.resources.get(key)
        if resource is None:
            raise DbtError('This catalog relation has no dbt ref or source declaration.')
        if resource.kind == 'source':
            return f'source({resource.source!r}, {resource.name!r})'
        args = f'{resource.package!r}, {resource.name!r}' if resource.package != self.graph.index.package else repr(resource.name)
        if resource.version:
            args += f', version={resource.version!r}'
        return f'ref({args})'

    def perform(self, key: str, action: str) -> None:
        if not self.current:
            return
        if action in {'open', 'split'}:
            self.open_node(key, split=action == 'split')
        elif action == 'copy':
            try:
                self.ide.copy_to_clipboard(self.reference(key))
            except DbtError as exc:
                self.ide._set_status(str(exc))
            else:
                self.ide._set_status('dbt reference copied')
        elif action == 'preview':
            self.preview(key)
        elif action in {'build', 'build-up', 'build-down', 'build-both'}:
            self.build(key, upstream=action in {'build-up', 'build-both'}, downstream=action in {'build-down', 'build-both'})

    def preview(self, key: str) -> None:
        ide, graph = self.ide, self.graph
        if not self.current or ide._navigation_busy('Open table query') or not ide._finish_yaml_edit():
            return
        assert graph is not None
        node = graph.node(key)
        if node.kind not in {'source', 'model', 'seed', 'snapshot'}:
            return
        try:
            parts = relation_parts(node.relation, dialect=graph.index.dialect) if node.relation else None
            if parts:
                sql = 'SELECT * FROM ' + '.'.join(map(quote_identifier, parts)) + ' LIMIT 100'
            else:
                template = 'SELECT * FROM {{ ' + self.reference(key) + ' }} LIMIT 100'
                sql, _ = ide.session.dbt_project(ide._dbt_home).query_views(template, **ide._dbt_conversion_target())
        except (DbtError, OSError) as exc:
            ide._set_status(str(exc) if isinstance(exc, DbtError) else 'Cannot read this project relation mapping.')
            return
        self.show_sql()
        ide._flush_workspace()
        ide._load_document(sql)

    def build(self, key: str, *, upstream: bool, downstream: bool) -> None:
        ide, graph = self.ide, self.graph
        if not self.current or not ide._dbt_action_allowed('Build lineage selection'):
            return
        assert graph is not None
        node = graph.node(key)
        if node.kind not in {'model', 'seed', 'snapshot'} or not node.path:
            return
        before, after = '+' if upstream else '', '+' if downstream else ''
        selected = graph.select(f'{before}{key}{after}')
        paths = {graph.node(k).path for k in selected if graph.node(k).path}
        home, context = ide._dbt_home, self._context

        def saved() -> bool:
            return (context == self.context() and not any(link['path'] in paths and draft.dirty
                    for _, link, draft in ide._dbt_page_drafts(home)))

        if not saved():
            ide._set_status('Save the selected model drafts before running dbt build.')
            return
        # Path selection avoids accidentally building a same-named package model.
        selection = f'{before}path:{node.path}{after}'
        settings, runtime = ide.session.dbt_target_settings(home), ide.session.dbt_runtime_path
        ide._launch_dbt(lambda values: prepare_dbt_run(home, '', '', settings, 'build', select=selection,
                                                       runtime_path=runtime, vars_override=values),
                        label=f'Build {before}{node.display_name}{after}', file_guard=saved)
