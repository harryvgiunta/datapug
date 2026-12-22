"""Live, offline native SQL editor feedback (diagnostics, hover, alias navigation, inspect)."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual.widgets import TextArea
from textual.widgets.text_area import Document

from datapug.diagnostics import Diagnostic, IndexNote, Insight
from datapug.sql_analysis import SqlAnalysis, analyze_native_sql
from .problems import ProblemsPanel

if TYPE_CHECKING:
    from datapug.sql import SchemaContext
    from .query_editor import QueryTextArea
    from .app import DataPugApp


_DELAY = 0.32


def _doc(editor: TextArea) -> Document:
    assert isinstance(editor.document, Document)
    return editor.document


@dataclass(frozen=True)
class _Site:
    workspace: str
    page: str
    home: str
    target: Any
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
    analysis: SqlAnalysis
    graph: Any = None
    trace_limited: bool = False
    index_notes: tuple[IndexNote, ...] = ()
    source_scan: Any = None


class SqlAuthoring:
    """Debounce SQL edits and publish native diagnostics/hover/navigation to the active editor."""

    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self._epoch = 0
        self._index: Any = None
        self._index_key: tuple | None = None
        self._index_drafts: dict[str, str] = {}
        self._overlay_gen = 0
        self._requested: _Site | None = None
        self._published: _Site | None = None
        self._pending_navigation: tuple[_Site, int, Callable[[], None]] | None = None
        self._feedback = _Feedback(SqlAnalysis())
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
        path = 'query.sql' if editor.file_format == 'sql' else ''
        page = ide.function_editor._draft_identity if function else ide._document_identity
        return _Site(
            ide._workspace_key, page, '', None, path, editor.text if path else '',
            editor.dialect, schema_id, False, False, self._epoch, True, id(editor),
            editor._syntax_revision, source_id, id(source), '',
        )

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
        self.invalidate()

    def opened(self, home: str, path: str, text: str) -> None:
        return

    def request(self) -> None:
        site = self._site()
        previous = self._requested
        if site == previous:
            return
        self._requested = site
        if self._pending_navigation is not None and self._pending_navigation[0] != site:
            self._pending_navigation = None
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if self._editor is not None:
            self._editor.set_dbt_feedback()
        self._editor = self.ide.active_sql_editor() if site else None
        if self._editor is not None:
            self._editor.set_dbt_feedback(navigate=self._navigate_hover)
        for problems in self.ide.query(ProblemsPanel):
            problems.clear("Checking this draft offline…" if site and site.path else "Open a SQL file to check it.")
        if site is None:
            self._published = None
            self._feedback = _Feedback(SqlAnalysis())
            return

        def launch_if_pending() -> None:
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
        key = (site.workspace, site.home, site.dialect, site.target, site.epoch, site.source_identity)
        schema = self._schema(site.source_id)
        self._running = True
        self.ide.run_worker(self._work(site, key, {}, schema),
                            group="dbt-authoring", exit_on_error=False)

    async def _work(self, site: _Site, key: tuple, drafts: dict[str, str], schema: SchemaContext) -> None:
        def build() -> _Feedback:
            analysis = analyze_native_sql(site.text, site.dialect, schema) if site.path else SqlAnalysis()
            return _Feedback(analysis)

        try:
            feedback = await asyncio.to_thread(build)
            current = self._site()
            if site != current or site != self._requested:
                return
            self._feedback = feedback
            self._published = site
            editor = self.ide.active_sql_editor()
            editor.set_dbt_feedback(
                feedback.analysis.diagnostics,
                feedback.analysis.hovers,
                can_open=self._can_open,
                navigate=self._navigate_hover,
            )
            self.ide._refresh_alias_origin()
            for problems in self.ide.query(ProblemsPanel):
                problems.publish(site, feedback.analysis, feedback.index_notes)
            if not self.ide.function_mode and self.ide.palette.is_open:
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
        site = self._site()
        if site is None or not site.path or self.ide._modal_open():
            return True
        editor = self.ide.active_sql_editor()
        if self._published != site:
            self._defer_navigation(
                site, lambda: self.ide.action_dbt_definition(offset, prefer_alias_definition=prefer_alias_definition))
            return True
        insight = editor.relation_insight(offset)
        if prefer_alias_definition and insight is not None and insight.alias_definition is not None:
            a_start, a_end = insight.alias_definition
            if 0 <= a_start < a_end <= len(site.text):
                at_declaration = (insight.start, insight.end) == (a_start, a_end)
                if not at_declaration:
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
        self.ide._set_status('No local definition at this location.')
        return True

    def _can_open(self, insight: Insight) -> bool:
        site = self._published
        if site is None or insight.column_reference_start is not None:
            return False
        if insight.definition is not None:
            start, end = insight.definition
            return 0 <= start < end <= len(site.text)
        return bool(insight.catalog_name and site.source_id == self.ide.session.active_id
                    and insight.catalog_name in self.ide.session.source.datasets)

    def _navigate_hover(self, insight: Insight) -> None:
        ide, site = self.ide, self._published
        if (site is None or not self.current or ide._modal_open() or not self._can_open(insight)
                or insight not in self._feedback.analysis.hovers):
            return
        if insight.definition is not None:
            ide.active_sql_editor().reveal_relation_definition(insight.definition)
            return
        if not insight.resource_key:
            if not ide.reveal_catalog_relation(insight.catalog_name):
                ide._set_status('This relation is not available in the current catalog.')

    def jump_to_diagnostic(self, problem: Diagnostic) -> None:
        if self.current:
            editor = self.ide.active_sql_editor()
            editor.move_cursor(editor.dbt_diagnostic_location(problem.start))
            if self.ide.function_mode:
                editor.focus()
            else:
                self.ide.focus_raw_editor()

    def complete(self, document: str, offset: int, manual: bool) -> Any:
        return None

    def compiled_counterpart(self) -> None:
        self.ide._set_status('Compiled SQL counterpart requires the datapug-dbt extension.')

    def references(self) -> None:
        self.ide._set_status('Project reference search requires the datapug-dbt extension.')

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
        if self.ide.function_mode or self.ide._modal_open() or not self.current:
            return
        editor = self.ide.editor
        offset = _doc(editor).get_index_from_location(editor.cursor_location)
        stars = self._feedback.analysis.stars
        star = next((span for span in stars if span.start <= offset <= span.end), None)
        if star is None or not star.replacement:
            self.ide._set_status("No fully known SELECT * expansion at the caret")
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
