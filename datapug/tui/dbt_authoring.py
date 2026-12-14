"""Live, offline dbt editor feedback. One bounded worker owns project indexing."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text
from textual.containers import Vertical
from textual.widgets import TabbedContent, TextArea
from textual.widgets.text_area import Document

from datapug.dbt import DbtError
from datapug.dbt_analysis import DbtAnalysis, Diagnostic, Insight, analyze_file, analyze_native_sql
from datapug.dbt_compiled_mapping import counterpart
from datapug.dbt_files import DbtFiles, file_revision
from datapug.dbt_index import DbtIndex, IndexNote
from datapug.dbt_lineage import LineageGraph
from datapug.dbt_model_overlay import model_overlay
from datapug.dbt_profiles import DbtTargetSettings
from datapug.dbt_references import DbtReference, find_references, local_symbol_at
from datapug.dbt_source_edits import _SourceScan, scan_missing_sources
from .lineage_inspector import DbtLineage
from .dbt_completion import complete_dbt_sql
from .dbt_model_completion import complete_dbt, complete_description
from .problems import ProblemsPanel

if TYPE_CHECKING:
    from datapug.sql import SchemaContext
    from .query_editor import QueryTextArea
    from .app import DataPugApp


_DELAY = 0.32
_TRACE_FILES = 32
_TRACE_SITES = 1024  # Bound non-SQL dependencies and high fan-out, too.


def _doc(editor: TextArea) -> Document:
    assert isinstance(editor.document, Document)
    return editor.document


@dataclass(frozen=True)
class _Site:
    workspace: str
    page: str
    home: str
    target: DbtTargetSettings
    path: str
    text: str
    dialect: str
    schema_id: int
    linked: bool
    trace: bool
    epoch: int
    native: bool
    editor_id: int
    revision: int
    source_id: str
    source_identity: int
    sources_path: str
    graph_focus: str = ''
    dirty_paths: frozenset[str] = frozenset()


@dataclass
class _Feedback:
    analysis: DbtAnalysis
    graph: LineageGraph | None = None
    trace_limited: bool = False
    index_notes: tuple[IndexNote, ...] = ()
    source_scan: _SourceScan | None = None


def _analyze(index: DbtIndex | None, site: _Site, schema: SchemaContext) -> _Feedback:
    if site.native:
        analysis = analyze_native_sql(site.text, site.dialect, schema, index=index,
                                      path=site.path if site.linked else '')
    else:
        analysis = analyze_file(index, site.path, site.text, site.dialect, schema) if site.path else DbtAnalysis()
    graph = None
    limited = False
    if site.trace and index is not None:
        roots = tuple(r for r in index.for_path(site.path) if site.linked
                      and r.kind in {'model', 'source', 'seed', 'snapshot', 'exposure', 'metric', 'semantic_model', 'analysis'})
        limited = len(roots) > _TRACE_SITES // 2
        roots = roots[:_TRACE_SITES // 2]
        root_keys = tuple(r.key for r in roots)
        related: dict[str, DbtAnalysis] = {}
        parsed: dict[str, DbtAnalysis] = {}
        if roots:
            try:
                authored = index.read(site.path)
            except (DbtError, OSError):
                authored = site.text
            source_analysis = (analysis if authored == site.text else
                               analyze_file(index, site.path, authored, site.dialect, schema))
            parsed[site.path] = source_analysis
            related = {resource.key: source_analysis for resource in roots if resource.path == site.path}
        # Focus guides bounded column analysis, not which resources belong to the open file.
        starts = root_keys
        if site.graph_focus in index.resources:
            starts = (site.graph_focus, *(key for key in root_keys if key != site.graph_focus))
        elif not starts:
            # A project view has no file root. Seed the usual traversal from one local SQL model.
            starts = tuple(islice((r.key for r in index.resources.values()
                                   if r.kind == 'model' and r.path.lower().endswith('.sql')), 1))
        pending = deque((key, edges) for key in starts for edges in (index.upstream, index.downstream))
        remaining = _TRACE_SITES - len(pending)
        visited: set[tuple[str, bool]] = set()
        while pending:
            key, edges = pending.popleft()
            direction = edges is index.upstream
            if (key, direction) in visited:
                continue
            visited.add((key, direction))
            node = index.resources[key]
            path = node.path
            if path and Path(path).suffix.lower() == ".sql" and key not in related:
                if path not in parsed:
                    if len(parsed) >= _TRACE_FILES:
                        limited = True
                        continue
                    try:
                        text = index.read(path)
                    except (DbtError, OSError):
                        continue
                    parsed[path] = analyze_file(index, path, text, site.dialect, schema)
                related[key] = parsed[path]
            children = tuple(child for child in edges.get(key, ())
                             if index.resources[child].kind not in {'test', 'unit_test'})
            count = min(remaining, len(children))
            limited |= count < len(children)
            pending.extend((child, edges) for child in islice(children, count))
            remaining -= count
        graph = LineageGraph(index, related, root_keys, dirty_paths=site.dirty_paths, limited=limited)
    return _Feedback(analysis, graph, limited, index.warning_notes if index is not None else ())


class DbtAuthoring:
    """Debounce edits and publish only to the captured workspace, page and text."""

    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self._epoch = 0
        self._index: DbtIndex | None = None
        self._index_key: tuple | None = None
        self._index_drafts: dict[str, str] = {}
        self._overlay_gen = 0
        self._requested: _Site | None = None
        self._published: _Site | None = None
        self._pending_navigation: tuple[_Site, int, Callable[[], None]] | None = None
        self._feedback = _Feedback(DbtAnalysis())
        self._timer = None
        self._running = False
        self._editor: QueryTextArea | None = None
        self._badge_invalidated_for: tuple[str, str] | None = None

    def _site(self) -> _Site | None:
        ide = self.ide
        if not ide._workspace_ready or ide._closing:
            return None
        editor = ide.active_sql_editor()
        function = ide.function_mode
        source_id = ide.function_editor.source_id if function else ide.session.active_id
        source = ide.session.sources.get(source_id)
        if source is None:
            return None
        schema_id = id(self._schema(source_id))
        enabled = ide.session.dbt_enabled and not function
        link = ide._dbt_file if enabled else None
        path = link['path'] if link else 'query.sql' if editor.file_format == 'sql' else ''
        views = ide._dbt_views if link else {}
        converted = bool(views and views.get('sql') != views.get('jinja') and not editor.dbt_template)
        native = editor.file_format == 'sql' and (not enabled or converted or not (link or editor.dbt_template))
        if not native and not enabled:
            path = ''
        trace = (enabled and (ide.lineage.is_open or ide.pane_visible('schema')
                 and ide.query_one('#explorer-tabs', TabbedContent).active == 'tab-dbt'
                 and ide.query_one('#dbt-panels', TabbedContent).active == 'dbt-panel-lineage'))
        home = ide._dbt_home if enabled else ''
        page = ide.function_editor._draft_identity if function else ide._document_identity
        target = ide.session.dbt_target_settings(home, source_id)
        return _Site(ide._workspace_key, page, home, target, path, editor.text if path else '',
                     editor.dialect, schema_id, bool(link), trace, self._epoch, native, id(editor),
                     editor._syntax_revision, source_id, id(source), ide.session.dbt_sources_path if enabled else '',
                     ide.lineage.requested_focus if enabled else '',
                     ide.lineage.dirty_paths(home) if enabled and trace else frozenset())

    def _schema(self, source_id: str) -> SchemaContext:
        session = self.ide.session
        if source_id == session.active_id:
            return session.schema
        with session.target_source(source_id):
            return session.schema

    def invalidate(self) -> None:
        self._epoch += 1
        self._badge_invalidated_for = None
        self.request()

    def saved(self, home: str, path: str, text: str, *, new: bool = False) -> None:
        """Advance the cached SQL model overlay after autosave without a full project re-index."""
        if (
            not new
            and path.lower().endswith('.sql')
            and self._index is not None
            and self._index_key is not None
            and home == self._index_key[1]
        ):
            updated = model_overlay(self._index, self._index_drafts, {**self._index_drafts, path: text})
            if updated is not None:
                self._index = updated
                next_drafts = dict(self._index_drafts)
                next_drafts.pop(path, None)
                self._index_drafts = next_drafts
                self._overlay_gen += 1
                self.request()
                return
        self.invalidate()

    def opened(self, home: str, path: str, text: str) -> None:
        """A newly read disk baseline can supersede a cached graph input."""
        if self._index is None or self._index_key is None or home != self._index_key[1]:
            return
        try:
            previous = self._index.read(path)
        except DbtError:
            if Path(path).suffix.lower() in {'.yml', '.yaml'}:
                self.invalidate()  # A newly created YAML file can introduce project variable names.
            return
        if previous != text:
            self.invalidate()

    def request(self) -> None:
        site = self._site()
        previous = self._requested
        if site == previous:
            return
        self._requested = site
        # Immediately invalidate/recompute cached execution badges on the first edit to a file
        # (zero I/O) so pre-edit passing badges downgrade to stale immediately without
        # re-collecting all workspace badges on every subsequent keystroke.
        if (
            site is not None
            and previous is not None
            and site.text != previous.text
            and self.ide.runs.records
        ):
            edit_key = (site.home, site.path)
            if self._badge_invalidated_for != edit_key:
                self._badge_invalidated_for = edit_key
                self.ide.refresh_model_badges()
        if self._pending_navigation is not None and self._pending_navigation[0] != site:
            self._pending_navigation = None
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if site is None or previous is None or (site.workspace, site.home, site.target, site.dialect, site.source_identity) != (
                previous.workspace, previous.home, previous.target, previous.dialect, previous.source_identity):
            self._index = self._index_key = None
            self._index_drafts = {}
            self.ide.lineage.sync()
        if self._editor is not None:
            self._editor.set_dbt_feedback()
        self._editor = self.ide.active_sql_editor() if site else None
        if self._editor is not None:
            self._editor.set_dbt_feedback(navigate=self._navigate_hover)
        problems = self.ide.query_one(DbtProblems)
        problems.clear("Checking this draft offline…" if site and site.path else "Open a SQL or dbt file to check it.")
        if site is None or previous is None or (site.workspace, site.home, site.path, site.page) != (
                previous.workspace, previous.home, previous.path, previous.page):
            self.ide.query_one(DbtLineage).clear("Indexing lineage…" if site and site.path else "Open a dbt resource.")
        if site is None:
            self._published = None
            self._feedback = _Feedback(DbtAnalysis())
            return

        def launch_if_pending() -> None:
            # Stopping a Textual timer cannot retract a callback already queued on the app.
            if self._requested is site and self._timer is not None:
                self._launch()

        self._timer = self.ide.set_timer(_DELAY, launch_if_pending)

    def _launch(self) -> None:
        self._timer = None
        if self._running or self._requested is None or self.ide._closing:
            return
        site = self._requested
        if site != self._site():
            self.request()
            return
        drafts = self.ide._dbt_project_drafts(site.home) if site.home else {}
        key = (site.workspace, site.home, site.dialect, site.target, site.epoch, site.source_identity)
        schema = self._schema(site.source_id)
        self._running = True
        self.ide.run_worker(self._work(site, key, drafts, schema),
                            group="dbt-authoring", exit_on_error=False)

    async def _work(self, site: _Site, key: tuple, drafts: dict[str, str], schema: SchemaContext) -> None:
        ide = self.ide
        allow_fixes = (site.home and site.home == ide.session.dbt_project_dir and (site.linked or not site.native)
                       and not self._unsafe_source_drafts(site.home))
        reader = ide._dbt_draft_reader(site.home) if allow_fixes else None

        def build() -> tuple[DbtIndex | None, _Feedback]:
            index = model_overlay(cached, previous_drafts, drafts) if cached is not None else None
            index_error = ""
            if site.home and index is None:
                try:
                    index = DbtIndex(DbtFiles(site.home), drafts, dialect=site.dialect, target_settings=site.target)
                except (DbtError, OSError, RecursionError) as exc:
                    index_error = str(exc)
            feedback = _analyze(index, site, schema)
            requests = {h.missing_source for h in feedback.analysis.hovers if h.missing_source is not None}
            if index is not None and requests and reader is not None:
                read_file, paths = reader
                try:
                    feedback.source_scan = scan_missing_sources(index, lambda p: read_file(index.project, p),
                                                                requests, paths, site.sources_path)
                except (DbtError, OSError, RecursionError):
                    pass  # Incomplete declarations must not authorize a write.
            if requests:
                scan = feedback.source_scan
                available = {r for r in requests if scan is not None and scan.destination(r) is not None}
                feedback.analysis = replace(feedback.analysis, hovers=tuple(
                    replace(h, missing_source=None) if h.missing_source is not None and h.missing_source not in available else h
                    for h in feedback.analysis.hovers))
            if index_error:
                feedback.index_notes = (IndexNote(index_error),)
            return index, feedback

        cached = self._index if key == self._index_key else None
        previous_drafts = self._index_drafts
        start_gen = self._overlay_gen
        try:
            index, feedback = await asyncio.to_thread(build)
            current = self._site()
            if (current is not None and self._overlay_gen == start_gen
                    and (current.workspace, current.home, current.dialect, current.target, current.source_identity) == (
                    site.workspace, site.home, site.dialect, site.target, site.source_identity) and current.epoch == site.epoch):
                self._index_key, self._index, self._index_drafts = key, index, drafts
            if site != current or site != self._requested:
                return
            self._feedback = feedback
            self._published = site
            editor = self.ide.active_sql_editor()
            editor.set_dbt_feedback(feedback.analysis.diagnostics, feedback.analysis.hovers,
                                    can_open=self._can_open, navigate=self._navigate_hover, add_source=self._add_missing_source)
            self.ide._refresh_alias_origin()
            self.ide.query_one(DbtProblems).show(site, feedback)
            if site.trace:
                self.ide.lineage.publish(site, feedback.graph)
                await self.ide.query_one(DbtLineage).show(index, site.path if site.linked else '', feedback)
            self._badge_invalidated_for = None
            self.ide.refresh_model_badges()
            if not self.ide.function_mode and (self.ide.palette.is_open or self.ide.focused is editor and not site.native):
                self.ide.palette.queue_sync()
            if self._pending_navigation is not None and self._pending_navigation[0] == site:
                _, selection_revision, navigate = self._pending_navigation
                self._pending_navigation = None
                if not self.ide._modal_open() and editor.has_focus and editor.selection_revision == selection_revision:
                    navigate()
        finally:
            self._running = False
            if (self._requested is not None and self._requested != site and self._timer is None
                    and not self.ide._closing):
                self._launch()

    @property
    def current(self) -> bool:
        return self._published is not None and self._published == self._site()

    def _defer_navigation(self, site: _Site, navigate: Callable[[], None]) -> None:
        self.request()
        self._pending_navigation = (site, self.ide.active_sql_editor().selection_revision, navigate)
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if not self._running:
            self._launch()

    def open_definition(self, offset: int | None = None, *, prefer_alias_definition: bool = False) -> bool:
        """Return False only when an unlinked native project relation may need conversion."""
        site = self._site()
        if site is None or not site.path or self.ide._modal_open():
            return True
        editor = self.ide.active_sql_editor()
        if self._published != site:
            self._defer_navigation(
                site, lambda: self.ide.action_dbt_definition(offset, prefer_alias_definition=prefer_alias_definition))
            return True
        index = self._index
        if index is not None and not site.native and (offset is not None or editor.selection.is_empty):
            pos = offset if offset is not None else _doc(editor).get_index_from_location(editor.cursor_location)
            try:
                local = local_symbol_at(index, site.path, site.text, pos)
            except DbtError as exc:
                self.ide._set_status(str(exc))
                return True
            if local is not None:
                self._open_resource(site, index, local.path, local.row, index.symbol_columns[local.key])
                return True
        insight = editor.relation_insight(offset)
        if prefer_alias_definition and insight is not None and insight.alias_definition is not None:
            a_start, a_end = insight.alias_definition
            if 0 <= a_start < a_end <= len(site.text):
                at_declaration = (insight.start, insight.end) == (a_start, a_end)
                if not at_declaration:
                    # A derived subquery's inline body (SELECT ...) sits right at the FROM clause.
                    if (insight.definition is not None and insight.alias_relation is not None
                            and insight.definition[0] == insight.alias_relation[0]):
                        target_span = insight.definition
                    else:
                        target_span = insight.alias_definition
                    editor.dismiss_feedback_hover()
                    editor.reveal_relation_definition(target_span)
                    line_no = _doc(editor).get_location_from_index(target_span[0])[0] + 1
                    label = insight.alias or site.text[a_start:a_end]
                    self.ide._set_status(f"Jumped to alias {label} definition (Ln {line_no}).")
                    return True
                if not self._can_open(insight):
                    editor.dismiss_feedback_hover()
                    label = insight.alias or site.text[a_start:a_end]
                    self.ide._set_status(f"Already at alias {label} definition.")
                    return True
        if insight is not None and self._can_open(insight):
            editor.dismiss_feedback_hover()
            self._navigate_hover(insight)
            return True
        if (site.native and not site.linked and site.home
                and not (insight and (insight.column_reference_start is not None or insight.alias or insight.resource_key))
                and (offset is not None or editor.selection.is_empty)):
            return False
        self.ide._set_status('No local definition at this location.')
        return True

    def _can_open(self, insight: Insight) -> bool:
        # Hover only consults published metadata, never the project or a provider.
        site = self._published
        if site is None or insight.column_reference_start is not None:
            return False
        if insight.definition is not None:
            start, end = insight.definition
            return 0 <= start < end <= len(site.text)
        if insight.resource_key:
            resource = self._index.resources.get(insight.resource_key) if self._index else None
            return bool(site.home and resource and resource.path)
        return bool(insight.catalog_name and site.source_id == self.ide.session.active_id
                    and insight.catalog_name in self.ide.session.source.datasets)

    def _navigate_hover(self, insight: Insight) -> None:
        ide, site, index = self.ide, self._published, self._index
        if (site is None or not self.current or ide._modal_open() or not self._can_open(insight)
                or insight not in self._feedback.analysis.hovers):
            return
        if insight.definition is not None:
            ide.active_sql_editor().reveal_relation_definition(insight.definition)
            return
        if not insight.resource_key:
            if not ide.reveal_catalog_relation(insight.catalog_name):
                ide._set_status('This relation is not available in the current catalog.')
            return
        if index is None or ide.function_mode or not ide.session.dbt_enabled or not site.home:
            return
        resource = index.resources.get(insight.resource_key)
        if resource is None or not resource.path:
            return
        self._open_resource(site, index, resource.path, resource.row)

    def _open_resource(self, site: _Site, index: DbtIndex, path: str, row: int, column: int = 0) -> None:
        ide = self.ide
        try:
            revision = file_revision(index.read(path))
            drafts = ide._dbt_project_drafts(site.home)
            target = drafts.get(path)
            if target is None:
                target = DbtFiles(site.home).read(path).text
            if file_revision(target) != revision:
                ide._set_status('Definition differs from the indexed draft. Refresh the dbt project and try again.')
                self.invalidate()
                return
        except (DbtError, OSError):
            ide._set_status('The indexed definition is no longer available.')
            return
        ide.open_dbt_file(site.home, path)
        if (ide._workspace_key == site.workspace and ide._dbt_file
                and ide._dbt_file['project_dir'] == site.home and ide._dbt_file['path'] == path
                and file_revision(ide.editor.text) == revision):
            ide.editor.move_cursor((min(row, ide.editor.document.line_count - 1), column))

    def _unsafe_source_drafts(self, home: str) -> bool:
        # A single YAML document cannot represent two different pages' edits. A dirty
        # project/ignore file could also change which declarations are authoritative.
        seen = set()
        for page, link, state in self.ide._dbt_page_drafts(home, all_sources=True):
            path = link['path']
            if (path == 'dbt_project.yml' or Path(path).name in {'.dbtignore', '.gitignore'}) and state.authored_dirty:
                return True
            if Path(path).suffix.lower() not in {'.yml', '.yaml'}:
                continue
            key = page['source'], path.casefold()
            if key in seen or page['source'] != self.ide._workspace_key and state.dirty:
                return True
            seen.add(key)
        return False

    def _add_missing_source(self, insight: Insight) -> None:
        ide, site, index = self.ide, self._published, self._index
        request, scan = insight.missing_source, self._feedback.source_scan
        if (site is None or index is None or scan is None or request is None or not self.current
                or site.home != ide.session.dbt_project_dir or not ide._dbt_action_allowed('Add missing source')
                or insight not in self._feedback.analysis.hovers):
            return
        if self._unsafe_source_drafts(site.home):
            ide._set_status('Review conflicting project drafts before adding a source.')
            self.invalidate()
            return
        read_file, paths = ide._dbt_draft_reader(site.home)
        drafts = ide._dbt_project_drafts(site.home)
        model_revision = ide._dbt_file['revision'] if site.linked and ide._dbt_file is not None else None
        schema = self._schema(site.source_id)

        def plan():
            project = DbtFiles(site.home)
            if (project.config_revision != index.project.config_revision or model_revision is not None
                    and project.read(site.path, missing=True).revision != model_revision):
                raise DbtError('The project or model changed on disk. Refresh before adding a source.')
            # Recheck package/manifest resolution as well as local, possibly dirty YAML.
            fresh = DbtIndex(project, drafts, dialect=site.dialect, target_settings=site.target)
            if not any(h.start == insight.start and h.end == insight.end and h.missing_source == request
                       for h in _analyze(fresh, replace(site, trace=False), schema).analysis.hovers):
                raise DbtError('The relation changed since inspection. Inspect it again.')
            checked = scan_missing_sources(fresh, lambda p: read_file(project, p), {request}, paths, site.sources_path)
            if scan.snapshots != checked.snapshots or scan.destination(request) != checked.destination(request):
                raise DbtError('Source declarations changed since inspection. Inspect the relation again.')
            return project, checked.draft(request)

        async def apply() -> None:
            try:
                project, draft = await asyncio.to_thread(plan)
                if (not self.current or self._published != site or self._index is not index
                        or ide.session.dbt_project_dir != site.home or not ide._dbt_action_allowed('Add missing source')):
                    return
                if self._unsafe_source_drafts(site.home) or drafts != ide._dbt_project_drafts(site.home):
                    raise DbtError('Project drafts changed since inspection. Inspect the relation again.')
                ide._publish_dbt_edits(project, [draft])
            except (DbtError, OSError, RecursionError) as exc:
                if self._site() == site:
                    ide._set_status(str(exc) or 'Unable to safely add this source declaration.')
                    self.invalidate()

        ide.run_worker(apply(), group='dbt-add-source', exclusive=True, exit_on_error=False)

    def jump_to_diagnostic(self, problem: Diagnostic) -> None:
        if self.current:
            editor = self.ide.active_sql_editor()
            editor.move_cursor(editor.dbt_diagnostic_location(problem.start))
            if self.ide.function_mode:
                editor.focus()
            else:
                self.ide.focus_raw_editor()

    def complete(self, document: str, offset: int, manual: bool):
        if not self.ide.session.dbt_enabled or self.ide.function_mode:
            return None
        if self.ide.editor.file_format == 'yaml':
            path = self.ide._dbt_file['path'] if self.ide._dbt_file else ''
            return complete_description(self._index, path, document, offset)
        if '{{' in document or '{%' in document or '{#' in document:
            jinja = complete_dbt(self._index, document, offset, manual)
            if jinja is not None:
                if manual and not jinja.items:
                    return replace(jinja, hint=('Open or refresh the dbt project to load offline metadata.' if self._index is None
                                                else 'No matching template suggestions. Check the call, name and dbt project.'))
                return jinja
        if not self.ide.editor.dbt_template and (not self.ide._dbt_file or self.ide._dbt_preview_key() is not None):
            return None  # An ordinary query/converted SQL view keeps the native popup.
        return complete_dbt_sql(self._index, document, offset, self.ide.session.schema,
                                dialect=self.ide.editor.dialect, manual=manual,
                                auto_cte_from=(self.ide.session.completion_auto_from
                                               and self.ide.session.completion_auto_cte_from),
                                qualify_columns=self.ide.session.completion_qualify_columns,
                                path=self.ide._dbt_file['path'] if self.ide._dbt_file else '',
                                style=self.ide._completion_style())

    def compiled_counterpart(self) -> None:
        ide = self.ide
        if ide.function_mode or ide._modal_open() or not ide.session.dbt_enabled:
            return
        ide._sync_dbt_compile_view()
        snapshot = ide._compiled_dbt
        if not snapshot or snapshot.stale or not ide.query_one('#dbt-compiled-pane', Vertical).display:
            ide._set_status('No current compiled SQL for this draft.')
            return
        editor, compiled = ide.editor, ide.query_one('#dbt-compiled-sql', TextArea)
        reverse = ide.focused is compiled
        origin, destination = (compiled, editor) if reverse else (editor, compiled)
        source, sql = editor.text, compiled.text
        if file_revision(source) != snapshot.revision or sql != snapshot.result.compiled_sql:
            ide._set_status('Open the saved authored SQL and its current compile result.')
            return
        offset = _doc(origin).get_index_from_location(origin.cursor_location)
        page, workspace = ide._document_identity, ide._workspace_key

        async def jump():
            if (not await ide._check_dbt_compile_view() or ide._compiled_dbt is not snapshot
                    or page != ide._document_identity or workspace != ide._workspace_key or not ide.session.dbt_enabled
                    or editor.text != source or compiled.text != sql
                    or _doc(origin).get_index_from_location(origin.cursor_location) != offset):
                return
            mapped = counterpart(source, sql, offset, from_compiled=reverse)
            if mapped is None:
                ide._set_status('No proven source/compiled correspondence at this location.')
                return
            destination.move_cursor(_doc(destination).get_location_from_index(mapped))
            destination.focus()

        ide.run_worker(jump(), group='dbt-counterpart', exclusive=True, exit_on_error=False)

    def references(self) -> None:
        ide, site, index = self.ide, self._site(), self._index
        if site is not None and site.home and site.path and site != self._published:
            self._defer_navigation(site, self.references)
            return
        if site is None or index is None or not site.path or site != self._published:
            ide._set_status('Open a dbt project and wait for analysis before finding references')
            return
        views = ide._active_page().get('dbt_views', {})
        if site.linked and site.text == views.get('sql') and views.get('sql') != views.get('jinja'):
            ide._set_status('Switch back to the dbt draft before finding references')
            return
        editor = ide.editor
        offset = _doc(editor).get_index_from_location(editor.cursor_location)
        schema, analysis = ide.session.schema, self._feedback.analysis

        def current() -> bool:
            return (not ide._modal_open() and self._site() == site and index is self._index
                    and _doc(editor).get_index_from_location(editor.cursor_location) == offset)

        def jump(location: DbtReference | None) -> None:
            if location is None or ide._workspace_key != site.workspace or ide._dbt_home != site.home:
                return
            ide.open_dbt_file(site.home, location.path)
            if not ide._dbt_file or ide._dbt_file['path'] != location.path:
                return
            if file_revision(editor.text) != location.revision:
                ide._set_status('This file differs from the indexed draft. Refresh and find references again.')
                return
            editor.move_cursor((location.row, location.column))

        async def search() -> None:
            from .dbt import DbtReferencesScreen
            try:
                results = await asyncio.to_thread(find_references, index, site.path, site.text, offset, analysis, schema)
            except (DbtError, RecursionError) as exc:
                if current():
                    ide._set_status(str(exc) or 'Reference search exceeded the analysis limit')
            else:
                if current():
                    ide.push_screen(DbtReferencesScreen(results), jump)

        ide.run_worker(search(), group='dbt-references', exclusive=True, exit_on_error=False)

    def inspect(self) -> None:
        ide = self.ide
        if ide._modal_open():
            return
        editor = ide.active_sql_editor()
        editor.focus()
        if not self.current:
            ide._set_status("Wait for offline analysis to finish")
            return
        if editor.show_feedback_at_caret():
            return
        if (problem := editor.diagnostic_at_caret()) is not None:
            ide.notify(problem.message, title=f'{problem.source} {problem.severity}', timeout=12, markup=False)
            return
        if not editor.selection.is_empty:
            ide._set_status('No field or relation at the selection')
            return
        offset = _doc(editor).get_index_from_location(editor.cursor_location)
        detail = editor.dbt_detail(offset, at_caret=True)
        if detail:
            ide.notify(detail, title="Schema & diagnostics", timeout=12)
        else:
            ide._set_status("No schema information at the caret")

    def expand_star(self) -> None:
        if (not self.ide.session.dbt_enabled or self.ide.function_mode or self.ide._modal_open()
                or not self.current):
            return
        editor = self.ide.editor
        offset = _doc(editor).get_index_from_location(editor.cursor_location)
        stars = self._feedback.analysis.stars
        star = next((span for span in stars if span.start <= offset <= span.end), None)
        if star is None or not star.replacement:
            self.ide._set_status("No fully known SELECT * expansion at the caret")
            return
        views = self.ide._active_page().get('dbt_views', {})
        if self.ide._dbt_file and editor.text == views.get('sql') and views.get('sql') != views.get('jinja'):
            self.ide._set_status("Switch back to dbt before expanding the projection")
            return
        editor.history.checkpoint()
        doc = _doc(editor)
        editor.replace(star.replacement, doc.get_location_from_index(star.start),
                       doc.get_location_from_index(star.end),
                       maintain_selection_offset=False)
        editor.history.checkpoint()
        editor.focus()


def _diagnostic_label(ide: DataPugApp, problem: Diagnostic) -> Text:
    row, col = ide.active_sql_editor().dbt_diagnostic_location(problem.start)
    if problem.line_only:
        last, _ = ide.active_sql_editor().dbt_diagnostic_location(max(problem.start, problem.end - 1))
        location = f"line {row + 1}" if last == row else f"lines {row + 1}–{last + 1}"
    else:
        location = f"{row + 1}:{col + 1}"
    prefix = f"{location} {problem.source} {problem.severity}"
    return Text.assemble((prefix, 'bold'), f"  {problem.message}")


class DbtProblems(ProblemsPanel):
    """Publish the offline worker's exact site to both Problems views."""

    def show(self, site: _Site, feedback: _Feedback) -> None:
        self.publish(site, feedback.analysis, feedback.index_notes)
