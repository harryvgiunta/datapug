"""Cached native SQL suggestions and cancellable, explicitly accepted AI edits."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, cast

from rich.cells import cell_len
from rich.text import Text

from textual import events, on
from textual.actions import SkipAction
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.widget import Widget
from textual.widgets import OptionList, Static, TextArea
from textual.widgets.option_list import Option

from datapug.ai.client import AIConfig
from datapug.completion.engine import complete, distinct_choices, distinct_field
from datapug.completion.context import analyze, command_span
from datapug.completion.models import Completion, CompletionStyle, Field, Signature
from datapug.engine import DataSource
from datapug.extensions import dbt_extension_installed
from datapug.keybindings import DEFAULT_COMPLETION_KEYS, key_identity, key_label
from datapug.sql import SchemaContext, has_query_jinja
from .query_editor import QueryTextArea
from .session import Session

if TYPE_CHECKING:
    from .app import DataPugApp

ACTIONS: tuple[tuple[str, str, str], ...] = (
    ("Run", "ctrl+enter · execute selected SQL/Jinja or the document, never build a model", "run"),
    ("Run statement at caret", "execute just this native SQL statement", "run-statement"),
    ("Explain query", "inspect a PostgreSQL plan without running the query", "explain"),
    ("Import actual plan", "inspect local PostgreSQL plan JSON", "import-plan"),
    ("Copy plan", "copy the original plan JSON", "copy-plan"),
    ("Pin plan", "keep the current estimate for comparison", "pin-plan"),
    ("Compare plan", "compare estimates on this source", "compare-plan"),
    ("Refresh PostgreSQL schema", "refresh one named schema", "refresh-pg-schema"),
    ("PostgreSQL workload", "review workload and index evidence", "pg-workload"),
    ("Problems", "review current SQL or explicitly checked files", "problems"),
    ("SQL preview", "ctrl+k · render and expand without executing", "compile"),
    ("Data source…", "ctrl+o · PostgreSQL, Cloudflare D1 or local Parquet", "add-source"),
    ("Functions…", "open the SQL function library", "fn"),
    ("dbt", "switch this draft between native SQL and dbt Jinja", "dbt"),
    ("dbt new file", "create and open a project file", "dbt-new-file"),
    ("dbt new model", "create and open a SQL model", "dbt-new-model"),
    ("dbt delete file", "permanently delete a local project file", "dbt-delete-file"),
    ("dbt move model", "move a model to another project folder", "dbt-move-model"),
    ("dbt run model", "run the open model on the workspace target", "dbt-run"),
    ("dbt run with deps", "run the open model and its upstream dependencies", "dbt-run-with-deps"),
    ("dbt build model", "build and test the open model on the workspace target", "dbt-build"),
    ("dbt test model", "run tests selected by the open model", "dbt-test"),
    ("dbt run full refresh", "reviewed --full-refresh run on the open model", "dbt-run-full-refresh"),
    ("dbt build full refresh", "reviewed --full-refresh build on the open model", "dbt-build-full-refresh"),
    ("dbt seed", "run standalone dbt seed on the workspace target", "dbt-seed"),
    ("dbt snapshot", "run standalone dbt snapshot on the workspace target", "dbt-snapshot"),
    ("dbt source freshness", "check source freshness and surface freshness badges", "dbt-source-freshness"),
    ("dbt run-operation", "invoke a dbt macro with optional --args", "dbt-run-operation"),
    ("dbt exposures", "browse, filter, validate, edit and build upstream for exposures", "dbt-exposures"),
    ("dbt new exposure", "create a dbt exposure with exact dependency picker", "dbt-new-exposure"),
    ("dbt compile", "compile the saved model and open side-by-side SQL", "dbt-compile"),
    ("dbt compile project", "compile the project and refresh the workspace target's manifest", "dbt-compile-project"),
    ("dbt preview model", "preview rows on the workspace dbt target", "dbt-preview"),
    ("dbt preview CTE", "preview the top-level CTE at the caret on the dbt target", "dbt-preview-cte"),
    ("dbt run selection", "preview, copy and run an ad hoc or named selector with optional state", "dbt-selection"),
    ("dbt deps", "review and install the project's declared packages", "dbt-deps"),
    ("dbt project variables", "edit the owning project variables file", "dbt-vars"),
    ("dbt target", "switch dbt only, open a linked SQL workspace or choose a target for one run", "dbt-target"),
    ("dbt project SQL tools", "check team rules or review formatter changes", "dbt-project-tools"),
    ("dbt model impact", "compare a model with a chosen manifest", "dbt-impact"),
    ("dbt model tests", "review all tests configured for the open dbt model", "dbt-model-tests"),
    ("dbt create unit test", "author given and expect fixtures", "dbt-create-unit-test"),
    ("dbt run unit test", "review the unit test at the YAML caret", "dbt-run-unit-test"),
    ("dbt compiled counterpart", "navigate matched authored and compiled SQL", "dbt-compiled-counterpart"),
    ("dbt report", "open dbt run history in the right sidebar", "dbt-report"),
    ("dbt results", "open this workspace's Runs tab", "dbt-results"),
    ("dbt debug", "check the project profile, runtime, and target connection", "dbt-debug"),
    ("dbt lineage", "follow upstream and downstream models and columns", "dbt-lineage"),
    ("dbt problems", "review this file's live diagnostics", "dbt-problems"),
    ("dbt references", "find usages of the dbt resource or column at the caret", "dbt-references"),
    ("dbt search & replace", "search and reviewed replace across project files", "dbt-search"),
    ("dbt rename column", "preview an output-column rename", "dbt-rename-column"),
    ("Query to function", "create a function draft from this document", "query-to-fn"),
    ("Export results", "save the full result, selection or buffer as CSV, Parquet or Excel", "export-results"),
    ("Close all tabs", "close all open tabs and keep drafts in Pages", "close-all-tabs"),
    ("AI", "chat and review an AI-proposed replacement", "ai"),
    ("Terminal command…", "alt+x · run a workspace or terminal command in Runs / shell", "run-command"),
    ("Workspace insights", "review local recurring runs and opt-in settings", "dreams"),
    ("History", "show/hide the history pane", "history"),
    ("Pages", "show/hide the query pages pane", "toggle_pages"),
    ("Queries", "show/hide the query pages pane", "toggle_pages"),
    ("Results", "show/hide the results pane", "toggle-results"),
    ("SQL", "show/hide the SQL pane", "toggle-sql"),
    ("Schema", "show/hide the schema pane", "toggle-schema"),
    ("Settings", "every setting, full screen", "settings"),
    ("Setup guide", "open the optional workspace setup walkthrough", "setup"),
)

_DBT_ACTIONS = frozenset(name for _, _, name in ACTIONS if name == "dbt" or name.startswith("dbt-"))
_PG_ACTIONS = frozenset({"explain", "import-plan", "copy-plan", "pin-plan", "compare-plan", "refresh-pg-schema", "pg-workload"})


@dataclass(frozen=True)
class Entry:
    label: str
    insert: str = ""
    detail: str = ""
    action: str = ""
    cursor_back: int = 0
    replace_document: bool = False
    kind: str = "keyword"
    documentation: str = ""
    start: int | None = None
    end: int | None = None
    table: str | None = None
    tab_stops: tuple[int, ...] = ()

    @property
    def identity(self) -> tuple:
        return self.label, self.insert, self.action, self.kind, self.replace_document, self.table


@dataclass(frozen=True)
class View:
    """All spans are absolute document offsets, including per-entry overrides."""
    start: int
    token: str
    entries: list[Entry] = field(default_factory=list)
    phase: Literal["command", "argument", "distinct", "ai"] = "argument"
    end: int | None = None
    signature: Signature | None = None
    hint: str = ""
    value_field: Field | None = None
    source_key: str | None = None  # Captured source identity for an AI proposal's usage count.

    @property
    def labels(self) -> list[str]:
        return [entry.label for entry in self.entries]


def prompt(label: str, detail: str = "") -> Content:
    return Content.assemble(label, ("  " + detail, "dim")) if detail else Content(label)


def _offset(document: str, location: tuple[int, int]) -> int:
    row, column = location
    return sum(len(line) + 1 for line in document.split("\n")[:row]) + column


def _location(document: str, offset: int) -> tuple[int, int]:
    offset = max(0, min(offset, len(document)))
    return document.count("\n", 0, offset), offset - document.rfind("\n", 0, offset) - 1


def _completion_entries(result: Completion) -> list[Entry]:
    return [Entry(item.label, item.insert, item.detail, cursor_back=item.cursor_back,
                  kind=item.kind, documentation=item.documentation,
                  start=item.start, end=item.end, table=item.table, tab_stops=item.tab_stops) for item in result.items]


def view_for(session: Session, doc: str, line: str, column: int, *,
             parameters: Iterable[str] = (), row: int = 0,
             query_history: bool = True, manual: bool = False, commands_only: bool = False,
             style: CompletionStyle | None = None) -> View | None:
    offset = _offset(doc, (row, column))
    source = session.source
    action = command_span(doc, offset, dialect=source.dialect)
    if action is not None:
        start, end, token = action
        needle = token.casefold()
        entries = [Entry(label, detail=detail, action=name, kind="action")
                   for label, detail, name in ACTIONS
                   if ((session.dbt_enabled and dbt_extension_installed()) or name not in _DBT_ACTIONS)
                   and (name not in _PG_ACTIONS or (source.dialect == "postgres" and query_history))
                   and (needle in label.casefold() or needle in name.casefold())]
        def rank(entry: Entry) -> int:
            name, label = entry.action.casefold(), entry.label.casefold().removesuffix("…")
            if needle in (name, label):
                return 0
            return 1 if name.startswith(needle) or label.startswith(needle) else 2
        entries.sort(key=rank)
        return View(start, token, entries, "command", end) if entries else None
    if commands_only:
        return None
    result = complete(doc, offset, session.schema, dialect=source.dialect,
                      parameters=tuple(parameters), usage=session.completion_usage(),
                      values=lambda table, column: session.cached_values(source, table, column),
                      manual=manual, auto_from=session.completion_auto_from,
                      auto_cte_from=session.completion_auto_from and session.completion_auto_cte_from,
                      qualify_columns=session.completion_qualify_columns, style=style)
    context = result.context
    value_field = None if context.blocked else context.value_field
    entries = _completion_entries(result)
    if (inspect := distinct_field(context, source.dialect)) is not None and session.source_connected():
        # Preserve the top cached suggestion while keeping inspection in reach
        # even when this column has many samples or none match the typed prefix.
        entries.insert(min(1, len(entries)), Entry(f"Select distinct {inspect.column}…",
                       detail=inspect.table or "", kind="inspect"))
    if query_history and not context.blocked and (context.token or not doc.strip()):
        seen: set[str] = set()
        for item in session.history:
            if (item.doc not in seen
                    and item.doc.casefold().startswith(doc.casefold()) and item.doc != doc):
                seen.add(item.doc)
                entries.append(Entry(item.doc.replace("\n", " ")[:96], item.doc,
                                     "query history", replace_document=True, kind="history"))
                if len(seen) == 10:
                    break
    hint = result.hint
    if (manual and query_history and not session.dbt_enabled and not context.blocked and not context.literal
            and context.clause in {'join', 'after_join', 'on', 'after_on', 'using'}
            and not any(i.kind in {'table', 'cte', 'column', 'join'} for i in result.items)
            and has_query_jinja(doc[context.statement_start:context.statement_end], dialect=source.dialect)):
        hint = 'dbt is disabled for this source. Enable dbt and open the project to complete model joins.'
    if not entries and result.signature is None and not hint and value_field is None:
        return None
    return View(context.start, context.token, entries, end=context.end,
                signature=result.signature,
                hint="\n".join(filter(None, (hint, session.schema_cache_info()))),
                value_field=value_field)


class CompletionDetails(VerticalScroll):
    """A passive, scrollable preview which never steals the editor's focus."""

    can_focus = False

    def __init__(self, **kwargs) -> None:
        self._content = Content("")
        self._body = Static(self._content, markup=False)
        super().__init__(self._body, **kwargs)

    @property
    def content(self) -> Content:
        return self._content

    def update(self, content: Content) -> None:
        self._content = content
        self._body.update(content)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        event.stop()


@dataclass(frozen=True, slots=True)
class _CompletionTarget:
    # Keep both objects alive, but compare by identity rather than catalog contents.
    source: DataSource = field(compare=False, repr=False)
    schema: SchemaContext = field(compare=False, repr=False)
    source_identity: int
    schema_identity: int
    parameters: tuple[str, ...]
    provider: AIConfig = field(repr=False)
    page: str | None
    function_draft: str | None
    function_mode: bool
    intellisense: bool
    ai_completion: bool
    allow_schema: bool
    dbt_project: str | None
    dbt_file: str
    document_load: int
    dismissal: int
    provider_revision: int
    value_epoch: int = 0


@dataclass(frozen=True, slots=True)
class _CompletionSnapshot:
    target: _CompletionTarget
    document: str
    caret: tuple[int, int]
    user_edit: int
    selection: int


class CommandPalette(OptionList):
    """An unfocusable list with a bounded, plain-text documentation/preview surface."""
    can_focus = False

    class ActionPerformed(Message):
        def __init__(self, action: str) -> None:
            self.action = action
            super().__init__()

    class ValuesRequested(Message):
        def __init__(self, palette: CommandPalette, source: DataSource, table: str, column: str,
                     snapshot: _CompletionSnapshot, *, browse: bool = False) -> None:
            super().__init__()
            self.palette = palette
            self.source = source
            self.table = table
            self.column = column
            self.snapshot = snapshot
            self.browse = browse

    class HistoryPreviewChanged(Message):
        def __init__(self, palette: CommandPalette, document: str | None) -> None:
            super().__init__()
            self.palette = palette
            self.document = document

    def __init__(self, session: Session, *, source_id: str | None = None,
                 workspace_actions: bool = True,
                 parameters: Callable[[], Iterable[str]] | None = None,
                 local_completion: Callable[[str, int, bool], Completion] | None = None,
                 template_completion: Callable[[str, int, bool], Completion | None] | None = None,
                 completion_style: Callable[[], CompletionStyle] | None = None,
                 repo_style_note: Callable[[], str] | None = None,
                 **kwargs) -> None:
        super().__init__(**kwargs)
        self.add_class("editor-palette")
        self.session = session
        self.source_id = source_id
        self.workspace_actions = workspace_actions
        self.parameters = parameters
        # A supplied completion provider is editor-local: no workspace actions,
        # history, schema/value requests, or AI. Its editor dialect is already pinned.
        self.local_completion = local_completion
        self.template_completion = template_completion
        self.completion_style = completion_style
        self.repo_style_note = repo_style_note
        self.editor = None
        self.details: CompletionDetails | None = None
        self._view: View | None = None
        self._preferred_width = 40
        # Editor-local, not document-local: only the toggle shortcut changes it.
        self._sql_muted = False
        self._preview_document: str | None = None
        self._sync_pending = False
        self._sync_scheduled = False
        self._placement_scheduled = False
        self._detail_layout: tuple[str, int] | None = None
        self._detail_lines = 0
        self._generation = 0
        self._ai_task: asyncio.Task | None = None
        self._ai_snapshot: _CompletionSnapshot | None = None
        self._distinct_snapshot: _CompletionSnapshot | None = None
        self._ai_status = ""
        self._last_document = ""
        self._edit_serial = 0
        self._restored_edit: tuple[int, int] | None = None
        self._accepting = False
        self._close_generation = 0

    @property
    def is_open(self) -> bool:
        return self.has_class("open")

    @property
    def suggestions_visible(self) -> bool:
        return self.is_open and self.styles.visibility == "visible"

    @property
    def view(self) -> View | None:
        return self._view

    def attach(self, editor) -> None:
        self.editor = editor
        self._last_document = editor.text
        self._edit_serial = getattr(editor, "user_edit_serial", 0)
        if self.local_completion is not None:
            return
        with self.session.target_source(self.source_id):
            editor.dialect = self.session.source.dialect
        self.set_interval(0.1, self._guard_popups)

    def on_unmount(self) -> None:
        self.cancel_ai()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1 and event.shift and not event.ctrl and not event.meta:
            event.prevent_default()
            event.stop()
            return
        if self.editor is not None:
            self.editor.focus()
        event.stop()

    def _parameters(self) -> tuple[str, ...]:
        return tuple(self.parameters()) if self.parameters is not None else ()

    def _snapshot(self) -> _CompletionSnapshot:
        editor = self.editor
        assert editor is not None
        with self.session.target_source(self.source_id):
            source = self.session.source
            schema = self.session.schema
            dbt_project = (self.session.dbt_project_dir if self.workspace_actions and self.session.dbt_enabled
                           and not getattr(self.app, "function_mode", False) else None)
            target = _CompletionTarget(
                source=source, schema=schema, source_identity=id(source), schema_identity=id(schema),
                parameters=self._parameters(), provider=self.session.ai_config,
                page=getattr(self.app, "_document_identity", None),
                function_draft=getattr(getattr(self.app, "function_editor", None), "_draft_identity", None),
                function_mode=getattr(self.app, "function_mode", False),
                intellisense=self.session.intellisense, ai_completion=self.session.ai_completion,
                allow_schema=self.session.ai_allow_schema_refreshes,
                dbt_project=dbt_project, dbt_file=getattr(self.app, "_dbt_query_path", "") if dbt_project else "",
                document_load=getattr(editor, "document_load_serial", 0), dismissal=self._close_generation,
                provider_revision=self.session.ai_provider_revision, value_epoch=self.session.value_cache_epoch,
            )
        return _CompletionSnapshot(target, editor.text, editor.cursor_location,
                                   getattr(editor, "user_edit_serial", 0),
                                   getattr(editor, "selection_revision", 0))

    def raw_dbt_yaml(self) -> bool:
        """Only the linked project's raw editor may ask for description doc() names."""
        return bool(getattr(self.editor, "file_format", "sql") == "yaml"
                    and self.workspace_actions and self.local_completion is None and self.template_completion is not None
                    and self.session.dbt_enabled and self.editor is getattr(self.app, "editor", None)
                    and not getattr(self.app, "function_mode", False) and not getattr(self.app, "_yaml_form_page", None)
                    and (link := getattr(self.app, "_dbt_file", None))
                    and link["project_dir"] == self.session.dbt_project_dir)

    def _eligible(self, *, ai: bool = False, allow_commands: bool = False) -> bool:
        editor = self.editor
        sql = getattr(editor, "file_format", "sql") == "sql"
        return bool(editor is not None and editor.is_mounted and editor.is_on_screen
                    and self.app.focused is editor and not editor.read_only
                    and (sql or not ai and self.raw_dbt_yaml())
                    and editor.selection.start == editor.selection.end
                    and (self.session.intellisense or allow_commands and sql and self.local_completion is None)
                    and (not sql or not self._sql_muted or allow_commands)
                    and (not ai or (self.local_completion is None
                                    and not getattr(editor, "dbt_template", False)))
                    and not getattr(self.app, "_closing", False))

    def cancel_ai(self) -> None:
        self._generation += 1
        task, self._ai_task = self._ai_task, None
        if task is not None and not task.done():
            task.cancel()
        self._ai_snapshot = None
        self._ai_status = ""
        if self._view is not None and self._view.phase == "ai":
            self._hide()

    def dismiss_ai(self) -> bool:
        """Dismiss a pending or reviewable AI suggestion without muting SQL suggestions."""
        if self._ai_snapshot is None:
            return False
        self.close()
        return True

    def _guard_popups(self) -> None:
        if self._ai_snapshot is not None and (
                not self._eligible(ai=True) or self._snapshot() != self._ai_snapshot):
            self.close()
        if self._distinct_snapshot is not None and not self.values_current(self._distinct_snapshot):
            self.close()

    def page_restored(self, editor: QueryTextArea) -> None:
        """A page switch is navigation, not a request to complete its saved text."""
        editor.cancel_snippet()
        self.close()
        self._restored_edit = (editor.document_load_serial, editor.user_edit_serial)

    def document_changed(self) -> None:
        self._guard_popups()
        editor = self.editor
        if editor is None:
            return
        if editor.text == self._last_document:
            return
        self._last_document = editor.text
        serial = getattr(editor, "user_edit_serial", 0)
        typed = (serial != self._edit_serial
                 and serial > getattr(editor, "programmatic_edit_serial", 0))
        self._edit_serial = serial
        self.cancel_ai()
        self.queue_sync()
        if typed and not self._accepting and self.session.ai_completion and self._eligible(ai=True):
            self.request_ai(automatic=True)

    def caret_changed(self) -> None:
        self._guard_popups()
        if self.is_open or self._sync_pending:
            self.queue_sync()

    def queue_sync(self) -> None:
        self._sync_pending = True
        if not self._sync_scheduled:
            self._sync_scheduled = True
            # Acceptance flushes this queue before applying the highlighted edit.
            self.set_timer(0.025, self._flush_queued_sync)

    def _flush_queued_sync(self) -> None:
        self._sync_scheduled = False
        self.flush_sync()

    def flush_sync(self) -> None:
        if self._sync_pending:
            self.sync()

    def sync(self, *, manual: bool = False) -> None:
        self._sync_pending = False
        self._guard_popups()
        editor = self.editor
        if editor is None:
            return
        if not self._eligible(allow_commands=True):
            self.close()
            return
        if self._view is not None and self._view.phase in {"ai", "distinct"}:
            return
        if self._restored_edit is not None:
            if not manual and self._restored_edit == (editor.document_load_serial, editor.user_edit_serial):
                return
            self._restored_edit = None
        row, column = editor.cursor_location
        result: Completion | None = None
        sql = getattr(editor, "file_format", "sql") == "sql"
        muted = sql and (self._sql_muted or not self.session.intellisense)
        if self.local_completion is not None:
            if muted:
                self._hide()
                return
            result = self.local_completion(editor.text, _offset(editor.text, (row, column)), manual)
        elif self.template_completion is not None and not muted:
            result = self.template_completion(editor.text, _offset(editor.text, (row, column)), manual)
        if result is not None:
            context = result.context
            if result.items or result.signature or result.hint:
                self._show(View(context.start, context.token, _completion_entries(result),
                                end=context.end, signature=result.signature, hint=result.hint))
            else:
                self._hide()
            return
        if not sql:
            # No indexed description offer: no SQL, commands, history or value lookup in YAML.
            self._hide()
            return
        line = editor.document[row]
        with self.session.target_source(self.source_id):
            editor.dialect = self.session.source.dialect
            style = self.completion_style() if self.completion_style is not None else None
            view = view_for(self.session, editor.text, line, column, parameters=self._parameters(),
                            row=row, query_history=self.workspace_actions, manual=manual,
                            commands_only=muted or getattr(editor, "dbt_template", False),
                            style=style)
            if (manual and view is not None and view.phase == "argument" and view.value_field is not None
                    and not self.session.busy and self.session.value_cache_enabled):
                value_field = view.value_field
                source = self.session.source
                if (value_field.table and value_field.column and self.session.source_connected()
                        and self.session.cached_values(source, value_field.table, value_field.column) is None):
                    self.post_message(self.ValuesRequested(self, source, value_field.table,
                                                           value_field.column, self._snapshot()))
        if view is not None and not self.workspace_actions:
            view = replace(view, entries=[entry for entry in view.entries
                                          if not entry.action or entry.action in {"ai", "fn"}])
        if view is None:
            self._hide()
            self._render_details()
        else:
            self._show(view)

    def accept_table(self, table: str) -> bool:
        """Accept a registered explorer table by identity, never display spelling."""
        editor = self.editor
        if (editor is None or self.local_completion is not None or editor.read_only
                or getattr(editor, "file_format", "sql") != "sql"
                or getattr(editor, "dbt_template", False)
                or self._sql_muted or not self.session.intellisense
                or editor.selection.start != editor.selection.end):
            return False
        row, column = editor.cursor_location
        with self.session.target_source(self.source_id):
            style = self.completion_style() if self.completion_style is not None else None
            view = view_for(self.session, editor.text, editor.document[row], column,
                            parameters=self._parameters(), row=row, query_history=False,
                            style=style)
        if view is None:
            return False
        choices = [index for index, entry in enumerate(view.entries)
                   if entry.table == table and entry.kind == "table"]
        if not choices:
            return False
        self.cancel_ai()
        self.screen.set_focus(editor)
        editor.scroll_cursor_visible()
        self._show(view)
        return self._accept(choices[0])

    def values_current(self, snapshot: _CompletionSnapshot) -> bool:
        """Guard asynchronous cached-value publication without initiating a read."""
        source = snapshot.target.source
        return (self.local_completion is None and self.session.sources.get(source.id) is source
                and self.session.source_connected(source.id) and self._eligible() and self._snapshot() == snapshot)

    def _inspect_values(self, view: View) -> bool:
        field = view.value_field
        if field is None or not field.table or not field.column:
            return False
        self.close()
        snapshot = self._snapshot()
        if not self.values_current(snapshot):
            return False
        self._distinct_snapshot = snapshot
        self._show(replace(view, phase="distinct", entries=[], hint="Loading distinct values…"))
        self.post_message(self.ValuesRequested(self, snapshot.target.source, field.table, field.column,
                                               snapshot, browse=True))
        return True

    def show_distinct(self, request: ValuesRequested, result: tuple[list[object], bool] | None) -> None:
        """Explicit browsing is ephemeral and belongs to one exact literal edit."""
        snapshot, view = request.snapshot, self._view
        if snapshot != self._distinct_snapshot or view is None or not self.values_current(snapshot):
            return
        if result is None:
            self._show(replace(view, entries=[Entry("Retry distinct lookup", kind="inspect")],
                               hint="Could not load distinct values"))
            return
        context = analyze(snapshot.document, _offset(snapshot.document, snapshot.caret), snapshot.target.schema,
                          dialect=request.source.dialect, parameters=snapshot.target.parameters)
        choices = distinct_choices(context, *result, request.source.dialect)
        self._show(replace(view, entries=_completion_entries(choices), hint=choices.hint))

    def values_ready(self, snapshot: _CompletionSnapshot, source: DataSource, table: str, column: str) -> bool:
        """Publish an explicit read even if typing continued, never after retarget/dismissal."""
        if self.local_completion is not None or not self._eligible():
            return False
        current = self._snapshot()
        # Explicit reads may follow real typing and caret moves, but not a new target or document load.
        if (current.target.source is not source or current.target != snapshot.target
                or current.document != snapshot.document and current.user_edit <= snapshot.user_edit):
            return False
        context = analyze(current.document, _offset(current.document, current.caret), current.target.schema,
                          dialect=source.dialect, parameters=current.target.parameters)
        field = context.value_field
        if context.blocked or field is None or (field.table, field.column) != (table, column):
            return False
        self.sync()
        return True

    def manual_local(self) -> None:
        self.cancel_ai()
        self.sync(manual=True)

    def request_ai(self, *, automatic: bool = False) -> None:
        self.cancel_ai()
        editor = self.editor
        if editor is None or not self._eligible(ai=True) or (automatic and not self.session.ai_completion):
            return
        document = editor.text
        if len(document.strip()) < 3:
            return
        row, column = editor.cursor_location
        if command_span(document, _offset(document, (row, column)), dialect=editor.dialect) is not None:
            return
        if automatic and not any(character.isspace() for character in document.strip()):
            return
        self._ai_snapshot = self._snapshot()
        generation = self._generation
        self._ai_task = asyncio.create_task(self._generate_ai(generation, automatic))

    async def _generate_ai(self, generation: int, automatic: bool) -> None:
        from datapug.ai import sql_completion
        snapshot = self._ai_snapshot
        try:
            if automatic:
                await asyncio.sleep(0.75)
            if snapshot is None or not self._ai_current(generation, snapshot):
                return
            editor = self.editor
            if editor is None:
                return
            with self.session.target_source(self.source_id):
                source = self.session.source
                source_key = self.session.source_key()
                document = editor.text
                cursor = _offset(document, editor.cursor_location)
                context = analyze(document, cursor, self.session.schema, dialect=source.dialect,
                                  parameters=self._parameters())
                if context.blocked:
                    return
                request = sql_completion.CompletionRequest(
                    document=document, cursor=cursor, start=context.start, end=context.end,
                    dialect=source.dialect, server_version=source.server_version,
                    schema=self.session.schema, parameters=self._parameters(),
                    allow_schema=self.session.ai_allow_schema_refreshes,
                    metadata_cache_info=self.session.schema_cache_info(), dbt_enabled=bool(snapshot.target.dbt_project),
                    dbt_file=bool(snapshot.target.dbt_file),
                    repo_style_note=self.repo_style_note() if (self.repo_style_note and snapshot.target.dbt_project) else "")
                config = self.session.ai_config
            keys = self.session.completion_keys
            toggle = key_label(keys["completion_toggle"])
            accept = key_label(keys["completion_accept"])
            self._ai_status = f"AI · requesting suggestions… · {toggle} dismisses"
            self._render_details()
            suggestions = await sql_completion.complete_sql(
                config, request, on_usage=self.session.ai_usage_recorder(source_key, "inline"))
            if not self._ai_current(generation, snapshot):
                return
            self._ai_status = (
                f"AI · review only · {accept} accepts · {toggle} dismisses"
                if suggestions else "AI · no suggestions"
            )
            if suggestions:
                entries = [Entry(f"AI suggestion {index + 1}", item.insert, item.detail,
                                 cursor_back=item.cursor_back, kind="AI",
                                 documentation=item.insert)
                           for index, item in enumerate(suggestions)]
                self._show(View(request.start, document[request.start:cursor], entries,
                                "ai", request.end, hint=self.session.schema_cache_info(self.source_id),
                                source_key=source_key))
            self._render_details()
        except asyncio.CancelledError:
            pass
        except sql_completion.InvalidDbtCompletion as exc:
            if self._ai_current(generation, snapshot):
                self._ai_status = str(exc)
                self._render_details()
        except Exception:
            if self._ai_current(generation, snapshot):
                # Provider exception text may contain URLs, credentials or response bodies.
                self._ai_status = "AI completion unavailable · check provider settings and retry"
                self._render_details()
        finally:
            if generation == self._generation:
                self._ai_task = None

    def _ai_current(self, generation: int, snapshot: _CompletionSnapshot | None) -> bool:
        return (generation == self._generation and snapshot is not None
                and self._eligible(ai=True) and self._snapshot() == snapshot)

    def _show(self, view: View) -> None:
        identity = None
        if (self._view is not None
                and (self._view.start, self._view.token, self._view.phase) == (view.start, view.token, view.phase)
                and self.highlighted is not None and self.highlighted < len(self._view.entries)):
            identity = self._view.entries[self.highlighted].identity
        previous = self._view
        self._view = view
        if previous is None or previous.entries != view.entries:
            self.clear_options()
            prompts = [prompt(entry.label.replace("\n", " "), f"{entry.kind} · {entry.detail}")
                       for entry in view.entries]
            self._preferred_width = min(86, max(40, max((item.cell_length for item in prompts), default=40) + 5))
            self.add_options(Option(item, id=f"opt-{index}") for index, item in enumerate(prompts))
        self.highlighted = next((i for i, entry in enumerate(view.entries)
                                 if entry.identity == identity), 0) if view.entries else None
        if view.entries:
            self.add_class("open")
        else:
            self.remove_class("open")
        self.reposition()
        self.queue_reposition()

    def queue_reposition(self) -> None:
        if not self._placement_scheduled:
            self._placement_scheduled = True
            self.call_after_refresh(self._flush_reposition)

    def _flush_reposition(self) -> None:
        self._placement_scheduled = False
        self.reposition()

    def _detail_content(self) -> Content:
        parts: list = []
        view = self._view
        if self._ai_status:
            parts.append((self._ai_status + "\n", "bold"))
        if view is not None:
            if view.signature is not None:
                signature = view.signature
                parts.append((signature.label + "(", "bold"))
                for index, parameter in enumerate(signature.parameters):
                    if index:
                        parts.append(signature.separator)
                    parts.append((parameter, "bold reverse" if index == signature.active_parameter else "dim"))
                parts.append(")" + (" → " + signature.return_type if signature.return_type else "") + "\n")
                if signature.documentation:
                    parts.append(signature.documentation[:500] + "\n")
            if self.highlighted is not None and self.highlighted < len(view.entries):
                entry = view.entries[self.highlighted]
                parts.append(f"{entry.kind} · {entry.detail}\n")
                if entry.documentation:
                    parts.append(entry.documentation[:2048] + "\n")
            if view.hint:
                parts.append(view.hint)
        return Content.assemble(*parts)

    def _render_details(self) -> None:
        if self.details is not None:
            content = self._detail_content()
            if content != self.details.content:
                self.details.update(content)
            self.styles.visibility = "visible" if self._place(content) else "hidden"

    def _place(self, detail: Content) -> bool:
        pane, editor = self.parent, self.editor
        if editor is None or not isinstance(pane, Widget):
            return False
        visible = editor.content_region.intersection(pane.content_region).intersection(self.screen.region)
        caret = editor.cursor_screen_offset
        if caret not in visible or visible.width < 8:
            if self.details is not None:
                self.details.display = False
            return False
        below, above = visible.bottom - caret.y - 1, caret.y - visible.y
        below_caret = below >= min(self.option_count, 8) + 5 or below >= above
        available = below if below_caret else above
        detail_width = min(86, max((cell_len(line) for line in detail.plain.splitlines()), default=0) + 6)
        width = min(max(self._preferred_width, detail_width), visible.width)
        layout = (detail.plain, width)
        if layout != self._detail_layout:
            self._detail_layout = layout
            self._detail_lines = len(Text(detail.plain).wrap(self.app.console, max(1, width - 6)))
        detail_lines = self._detail_lines
        detail_height = min(8, max(3, detail_lines + 2), max(0, available - 3)) if detail.plain.strip() else 0
        height = min(min(self.option_count, 10) + 2, available - detail_height) if self.option_count and self.is_open else 0
        if height < 3:
            height = 0
            detail_height = min(8, available) if detail.plain.strip() else 0
        left = max(visible.x, min(caret.x, visible.right - width))
        top = caret.y + 1 if below_caret else caret.y - height - detail_height
        self.styles.offset = (left - pane.content_region.x, top - pane.content_region.y)
        self.styles.width = width
        self.styles.height = max(1, height)
        if self.details is not None:
            self.details.display = detail_height >= 2
            self.details.styles.offset = (left - pane.content_region.x, top + height - pane.content_region.y)
            self.details.styles.width = width
            self.details.styles.height = max(1, detail_height)
            self.details.border_subtitle = "Alt+Up/Down scroll" if detail_lines > max(0, detail_height - 2) else ""
        return height >= 3

    def reposition(self) -> None:
        self._render_details()
        self._publish_history_preview()

    def _hide(self) -> None:
        self._sync_pending = False
        self._view = None
        self.remove_class("open")
        if self.details is not None:
            self.details.display = False
        self._publish_history_preview()

    def close(self) -> None:
        self._sync_pending = False
        self._close_generation += 1
        if self._distinct_snapshot is not None:
            self.clear_options()  # Drop transient inspected values even with caching disabled.
        self._distinct_snapshot = None
        self.cancel_ai()
        self._hide()

    @on(OptionList.OptionHighlighted)
    def _highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list is self:
            self._render_details()
            self._publish_history_preview()

    def _publish_history_preview(self) -> None:
        document = None
        if (self.suggestions_visible and self._view is not None
                and self.highlighted is not None and self.highlighted < len(self._view.entries)):
            entry = self._view.entries[self.highlighted]
            if entry.replace_document:
                document = entry.insert
        if document == self._preview_document:
            return
        self._preview_document = document
        self.post_message(self.HistoryPreviewChanged(self, document).set_sender(self))

    def escape(self) -> None:
        self._sql_muted = not self._sql_muted
        if self._sql_muted or (self._view is not None and self._view.phase == "command"):
            self.close()
        else:
            self._restored_edit = None
            self.sync()  # Restore local offers without requesting AI or values.

    def move(self, delta: int) -> None:
        if self.option_count:
            self.highlighted = (self.highlighted + delta) % self.option_count if self.highlighted is not None else 0
            self.scroll_to_highlight()

    def _visible_highlight(self) -> Entry | None:
        view, index = self._view, self.highlighted
        if self.suggestions_visible and view is not None and index is not None and 0 <= index < len(view.entries):
            return view.entries[index]
        return None

    def accept_highlighted(self) -> bool:
        self._guard_popups()
        # A refresh can change the first candidate even between painting and Enter.
        shown = self._visible_highlight()
        if shown is None:
            return False
        if self._sync_pending or (self._view is not None and self._view.phase != "ai"):
            self.sync()
        if self._visible_highlight() != shown:
            return False
        return self._accept(self.highlighted) if self.highlighted is not None else False

    def accept(self, index: int) -> bool:
        self._guard_popups()
        shown = self._view.entries[index] if self._view is not None and 0 <= index < len(self._view.entries) else None
        if self._sync_pending or (self._view is not None and self._view.phase != "ai"):
            self.sync()
        if shown is None or self._view is None:
            return False
        index = next((i for i, entry in enumerate(self._view.entries) if entry == shown), -1)
        return self._accept(index)

    def _accept(self, index: int) -> bool:
        view, editor = self._view, self.editor
        if (view is None or editor is None or not self._eligible(allow_commands=view.phase == "command")
                or not 0 <= index < len(view.entries)):
            return False
        if view.phase == "ai" and (self.styles.visibility != "visible" or self.details is None or not self.details.display):
            return False
        entry = view.entries[index]
        if entry.kind == "inspect":
            return self._inspect_values(view)
        document = editor.text
        start = view.start if entry.start is None else entry.start
        end = view.end if entry.end is None else entry.end
        end = _offset(document, editor.cursor_location) if end is None else end
        if view.phase == "command":
            caret = view.start + 1 + len(view.token)
            if end > caret:
                # A command pasted before an identifier must not take that identifier
                # with it. Consume a word suffix only if it matches the chosen command.
                word = document[start + 1:end].casefold()
                if word not in entry.action.casefold() and word not in entry.label.casefold():
                    end = caret
        if entry.replace_document:
            start, end = 0, len(document)
        insert = "" if entry.action else entry.insert
        if not 0 <= start <= end <= len(document):
            return False
        if not entry.action and document[start:end] == insert:
            if view.phase == "distinct":
                editor.cursor_location = _location(document, end)
                self.close()
                return True
            landing = start + len(insert) - entry.cursor_back
            if view.phase == "argument" and landing != _offset(document, editor.cursor_location):
                self.cancel_ai()
                editor.cursor_location = _location(document, landing)
                self.sync()
                return True
            return False
        self.cancel_ai()
        self._accepting = True
        try:
            # Separate the replacement from adjacent typing; one undo restores the original.
            editor.history.checkpoint()
            editor.replace(insert, _location(document, start), _location(document, end),
                           maintain_selection_offset=False)
            if entry.tab_stops:
                editor.start_snippet(start, len(insert), entry.tab_stops)
            else:
                editor.cursor_location = _location(editor.text, start + len(insert) - entry.cursor_back)
            editor.history.checkpoint()
            self._last_document = editor.text
            self._edit_serial = getattr(editor, "user_edit_serial", 0)
        finally:
            self._accepting = False
        if entry.action:
            self.close()
            self.post_message(self.ActionPerformed(entry.action))
        elif view.phase == "distinct":
            self.close()
        elif view.phase == "ai":
            self.close()
            if view.source_key is not None:
                self.session.record_ai_accept(view.source_key, "inline")
        else:
            self.sync()
        return True


class EditorPane(Vertical):
    """Scope Intellisense-open keys to the pane so remaps never clobber TextArea bindings."""
    BINDINGS = [
        *(
            Binding(DEFAULT_COMPLETION_KEYS[action], action, description, show=False, priority=True, id=action)
            for action, description in (
                ("completion_toggle", "Toggle IntelliSense"),
                ("completion_previous", "Previous suggestion"),
                ("completion_next", "Next suggestion"),
                ("completion_accept", "Accept suggestion"),
            )
        ),
        Binding("alt+up", "scroll_details(-3)", "Scroll completion details up",
                show=False, priority=True, id="scroll_details_up"),
        Binding("alt+down", "scroll_details(3)", "Scroll completion details down",
                show=False, priority=True, id="scroll_details_down"),
    ]

    @property
    def editor(self) -> TextArea:
        return self.query_one(TextArea)

    @property
    def palette(self) -> CommandPalette:
        return self.query_one(CommandPalette)

    async def on_mount(self) -> None:
        self.palette.attach(self.editor)
        details = CompletionDetails(classes="completion-details")
        details.display = False
        await self.mount(details)
        self.palette.details = details
        self.watch(self.editor, "scroll_x", self._queue_palette_placement, init=False)
        self.watch(self.editor, "scroll_y", self._queue_palette_placement, init=False)

    def _queue_palette_placement(self) -> None:
        if isinstance(self.editor, QueryTextArea):
            self.editor.dismiss_feedback_hover()
        self.palette.queue_reposition()

    def on_resize(self) -> None:
        self.call_after_refresh(self._resize_palette)

    def _resize_palette(self) -> None:
        if isinstance(self.editor, QueryTextArea):
            self.editor.dismiss_feedback_hover()
        if self.app.focused is self.editor:
            self.editor.scroll_cursor_visible()
        self.palette.reposition()

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        if event.widget is self.editor:
            self.palette.close()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1 and event.widget is self.editor and self.palette.is_open:
            self.palette.close()

    @on(TextArea.Changed)
    def _editor_changed(self) -> None:
        self.palette.document_changed()

    @on(TextArea.SelectionChanged)
    def _editor_caret_moved(self) -> None:
        if isinstance(self.editor, QueryTextArea):
            self.editor.check_snippet_selection()
        self.palette.caret_changed()

    @on(QueryTextArea.FoldsChanged)
    def _editor_folds_changed(self) -> None:
        self._queue_palette_placement()

    @on(OptionList.OptionSelected)
    def _palette_clicked(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        # AI publication never edits the document; only keyboard acceptance does.
        if self.palette.view is None or self.palette.view.phase != "ai":
            self.palette.accept(event.option_index)
        self.editor.focus()

    def _move_suggestion(self, delta: int) -> None:
        palette = self.palette
        if not palette.suggestions_visible:
            raise SkipAction()
        palette.flush_sync()
        if not palette.suggestions_visible or not palette.option_count:
            raise SkipAction()
        palette.move(delta)

    def action_completion_previous(self) -> None:
        self._move_suggestion(-1)

    def action_completion_next(self) -> None:
        self._move_suggestion(1)

    def action_completion_accept(self) -> None:
        editor = self.editor
        palette = self.palette
        if (isinstance(editor, QueryTextArea)
                and editor.owns_snippet_key(palette.session.completion_keys["completion_accept"])):
            raise SkipAction()
        if not palette.accept_highlighted():
            raise SkipAction()

    def action_completion_toggle(self) -> None:
        if self.palette.raw_dbt_yaml():
            self.palette.close()
            return
        if (self.palette.session.completion_keys["completion_toggle"] == "escape"
                and isinstance(self.editor, QueryTextArea) and self.editor.dismiss_feedback_hover()):
            return
        if self.palette.local_completion is not None and self.palette.session.completion_keys["completion_toggle"] == "escape":
            if not self.palette.is_open:
                raise SkipAction()  # Allow the modal to close when no suggestions are open.
            self.palette.close()
            return
        ide = cast("DataPugApp", self.app)
        if (self.palette.session.completion_keys["completion_toggle"] == "escape"
                and self.editor is ide.editor and ide.lineage.graph_edit and not self.palette.is_open):
            raise SkipAction()  # Let the floating editor close after its inner completion popup.
        self.palette.escape()

    def action_complete_local(self) -> None:
        self.palette.manual_local()

    def action_complete_ai(self) -> None:
        self.palette.request_ai()

    def action_indent_or_advance(self) -> None:
        cast("DataPugApp", self.app).action_indent_sql()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # The raw YAML editor accepts only local description completion actions.
        if self.is_mounted and self.app.focused is not self.editor:
            return False
        if (action == "completion_toggle" and self.palette.session.completion_keys[action] == "escape"
                and isinstance(self.editor, QueryTextArea) and self.editor.leave_proposal and not self.palette.is_open):
            return False  # The visible proposal owns Esc, not the IntelliSense preference.
        if getattr(self.editor, "file_format", "sql") != "sql":
            if action not in DEFAULT_COMPLETION_KEYS or not self.palette.raw_dbt_yaml():
                return False
            if action == "completion_toggle" and not self.palette.is_open:
                return False
        # Textual remaps custom shortcuts after filtering ancestor bindings.
        if (action in DEFAULT_COMPLETION_KEYS and isinstance(self.editor, QueryTextArea)
                and self.editor.owns_snippet_key(self.palette.session.completion_keys[action])):
            return False
        if action == "scroll_details":
            return self._scrollable_details() is not None
        return super().check_action(action, parameters)

    def _scrollable_details(self) -> VerticalScroll | None:
        details = self.palette.details
        if details is not None and details.display and details.max_scroll_y > 0:
            return details
        editor = self.editor
        return editor.scrollable_feedback if isinstance(editor, QueryTextArea) else None

    def action_scroll_details(self, lines: int) -> None:
        if (details := self._scrollable_details()) is not None:
            details.scroll_relative(y=lines, animate=False)


class CompletionTextArea(QueryTextArea):
    # Intellisense-closed editor shortcuts live here, separated from EditorPane's
    # Intellisense-open bindings so remapping completion_accept to e.g. Right Arrow
    # or Tab never overwrites TextArea navigation or indentation bindings.
    BINDINGS = [
        Binding("tab", "indent_or_advance", "Indent SQL", show=False, id="indent_sql"),
        Binding("shift+tab", "dedent_sql", "Dedent SQL lines", show=False, id="dedent_sql"),
        Binding("ctrl+space", "complete_local", "SQL completion", show=False, priority=True, id="complete_local"),
        Binding("ctrl+shift+space,f4", "complete_ai", "AI completion", show=False, priority=True, id="complete_ai"),
    ]

    def _pane(self) -> EditorPane | None:
        return self.parent if isinstance(self.parent, EditorPane) else None

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # Cancel queued completions before the new caret can reopen them over a selection.
        if event.button == 1 and (pane := self._pane()) is not None:
            pane.palette.close()

    def check_consume_key(self, key: str, character: str | None = None) -> bool:
        if (key == "tab" and self.tab_behavior == "indent"
                and (pane := self._pane()) is not None and pane.palette.suggestions_visible):
            return False
        return super().check_consume_key(key, character)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        pane = self._pane()
        if action in {"indent_or_advance", "dedent_sql", "complete_local", "complete_ai"}:
            if pane is None or self.app.focused is not self:
                return False
            if self.file_format != "sql":
                return action == "complete_local" and pane.palette.raw_dbt_yaml()
            if action == "complete_ai" and pane.palette.local_completion is not None:
                return False
            if action == "indent_or_advance":
                if self.owns_snippet_key("tab"):
                    return False
                if isinstance(pane, FormEditorPane):
                    return True
                return bool(self.app.check_action("indent_sql", (False,)))
            if action == "dedent_sql":
                if self.owns_snippet_key("shift+tab") or isinstance(pane, FormEditorPane):
                    return False
                return bool(self.app.check_action("indent_sql", (True,)))
            return True
        return super().check_action(action, parameters)

    def action_indent_or_advance(self) -> None:
        if pane := self._pane():
            pane.action_indent_or_advance()

    def action_dedent_sql(self) -> None:
        cast("DataPugApp", self.app).action_indent_sql(True)

    def action_complete_local(self) -> None:
        if pane := self._pane():
            pane.action_complete_local()

    def action_complete_ai(self) -> None:
        if pane := self._pane():
            pane.action_complete_ai()


class FormEditorPane(EditorPane):
    """In a form's SQL field, Tab accepts a suggestion or advances focus."""

    def action_indent_or_advance(self) -> None:
        self.action_complete_or_advance()

    def action_complete_or_advance(self) -> None:
        # Don't retry a Tab acceptance against a highlight changed by its refresh.
        if key_identity(self.palette.session.completion_keys["completion_accept"]) != "tab" and self.palette.accept_highlighted():
            return
        self.palette.close()
        self.screen.focus_next()
