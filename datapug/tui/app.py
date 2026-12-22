"""DataPug's native SQL workspace, explorer, results and assistant.

SQL expansion belongs to datapug.sql; the selected native engine owns grammar.
"""

from __future__ import annotations

import asyncio
import json
import os
from time import monotonic
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from copy import deepcopy
from dataclasses import dataclass, replace
from enum import Enum
from threading import Event
from pathlib import Path
from typing import Any, Literal, TypeVar, cast
from uuid import uuid4

from rich.text import Text
from textual import constants, events, on
from textual.actions import SkipAction
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical
from textual.css.query import NoMatches
from textual.content import Content
from textual.driver import Driver
from textual.errors import NoWidget
from textual.geometry import Offset
from textual.screen import ModalScreen, Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import (
    Button,
    DataTable,
    Input,
    OptionList,
    Select,
    Static,
    Tab,
    TabbedContent,
    TabPane,
    Tabs,
    TextArea,
    Tree,
)
from textual.widgets._select import SelectCurrent
from textual.widgets.option_list import Option
from textual.widgets.text_area import Document

from datapug.ai.host_tools import FunctionDraftUpdate
from datapug.command_runner import (
    CommandMode,
    CommandResult,
    CommandRunnerError,
    CommandSpec,
    FingerprintDiff,
    duckdb_handoff_guard,
    refresh_command_spec_trust,
    run_command_interactive,
    run_command_streaming,
)
from datapug.completion.engine import function_insertion
from datapug.completion.models import CompletionStyle
from datapug.cte_selection import SelectedCte, selected_cte_query
from datapug.engine import POSTGRES_VERSION, DataSource, postgres_definition
from datapug.extensions import dbt_extension_installed, get_dbt_extension, get_registry, require_dbt_extension
from datapug.formatting import FormattingProfile
from datapug.fs import ProjectError as DbtError, ProjectFile as DbtFile, file_revision, is_ai_candidate_path, open_project_files
from datapug.repo_formatting import REPO_FORMAT_CONFIG_NAMES, TOOL_LABELS as PROJECT_TOOLS, RepoFormatConfig
from datapug.diff_state import DiffMode
from datapug.shadow_git import FileDiff
from datapug.sql import ColumnDef, SqlError, format_parameters, has_query_jinja, line_column, relation_parts, statement_at
from datapug.themes import CUSTOM_THEMES

from .add_source import AddSourceModal
from .command_runner import CommandLaunch, CommandRunnerScreen, TaskTrustScreen
from .catalog import (CatalogDefinitionScreen, DefinitionLink, add_catalog_groups, definition_leaf,
                      expand_catalog_group)
from .connection import ConnectionProgress, build_saved_source, release_source, saved_source_label
from .destinations import ProtectionScreen, SetupSourceScreen
from .dialogs import FloatingHeader
from .dreams import DreamInbox
from .diff_view import DiffController, LineageDiffPopup, UnifiedDiffBar
from .editing import (CursorPosition, DraftTextArea, ScreenShiftSelect, adjust_sql_indent,
                      shift_select_input, shift_select_text_area)
from .editor_tools import FindBar, format_editor
from .git_status import GitStatusButton, GitStatusScreen
from .inline_git import InlineGit
from .ai import AIChats, AIPanel, AITarget, ConversationTabs, DeleteOptionList
from .review_controls import ApplyFileButton
from .change_review import ChangeReview
from .palette import CommandPalette, CompletionDetails, CompletionTextArea, EditorPane
from .problems import ProblemsDock, ProblemsPanel
from .query_activity import ActivityOutput, OrbitMark, QueryStatus
from .query_runner import QueryCompleted, QueryFailed, QueryNotStarted, QueryResult, QueryRunner
from .query_editor import QueryTextArea, RelationHover
from .query_toolbar import (DBT_TARGET_BINDING, MODEL_COMMANDS, MODEL_MODES, PROJECT_MODES, QueryActions, QueryToolbar,
                            RunActions, RunSplitButton, WorkspaceSelectOverlay, execution_destinations, shortcut)
from .page_details import CopyPageScreen, CurrentPageTab, DocumentView, FileTabPath, GitDiffToggle, PageDetails, PinnedPageTabs, page_title
from .results import PlanTree, ResultsTable
from .session import ConnectionEditError, DbtProjectConfig, ExplainQueryError, RunOutcome, Session, project_bookmark
from .settings import AIProviderScreen, CompletionKeyScreen, DefaultRowsScreen, SettingsScreen, binding_tooltip
from .setup_guide import ExampleProject, GuidePageName, SetupGuide
from .sql_authoring import SqlAuthoring
from .fn import FnEditor, FnExplorer
from .layout import PaneSplitter, WorkspaceLayout
from .splash import PugSplash


_DBT_MISSING_HINT = "This feature requires the official datapug-dbt extension (install datapug-dbt)."


def _dbt_sym(name: str) -> Any:
    override = globals().get(name)
    if override is not None:
        return override
    ext = get_dbt_extension()
    if ext is None:
        raise RuntimeError(_DBT_MISSING_HINT)
    return getattr(ext.app_symbols(), name)


def __getattr__(name: str) -> Any:
    ext = get_dbt_extension()
    if ext is not None:
        syms = ext.app_symbols()
        if hasattr(syms, name):
            return getattr(syms, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _NullModelBadges:
    enabled: bool = False
    files: dict[str, Any] = {}

    def signature(self) -> tuple:
        return ()

    def for_dataset(self, name: str) -> Any:
        del name
        return None


class _NullLineageWorkspace:
    is_open: bool = False
    visible: bool = False
    editor_visible: bool = False
    graph_edit: bool = False
    graph_edit_key: str = ""
    graph: Any = None
    requested_focus: str = ""

    def sync(self) -> None:
        return

    def close(self) -> None:
        return

    def close_diff_popup(self) -> None:
        return

    def close_graph_editor(self) -> None:
        return

    def close_show(self) -> None:
        return

    def deactivate(self) -> None:
        return

    def show_sql(self) -> None:
        return

    def reposition_overlays(self) -> None:
        return

    def set_model_badges(self, badges: Any) -> None:
        del badges

    def set_impact_report(self, report: Any) -> None:
        del report

    def open_graph(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    def open_column_trace(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    def focus_schema_target(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    def dirty_paths(self, home: str = "") -> frozenset[str]:
        del home
        return frozenset()

    def accept_shown_file(self, patch: Any) -> bool:
        del patch
        return False


class _CoreCommandRuns:
    """Lightweight command-runner controller used when datapug-dbt's RunsPanel is not installed."""

    available: bool = False
    records: tuple = ()

    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self._task: asyncio.Task | None = None
        self._cancelling = False

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def can_cancel(self) -> bool:
        return self.busy and not self._cancelling

    def sync(self) -> None:
        return

    def invalidate(self, project: str = "") -> None:
        del project

    def target_changed(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs

    def cancel(self) -> None:
        if self.busy and not self._cancelling:
            self._cancelling = True
            if self._task is not None:
                self._task.cancel()

    async def close(self) -> None:
        task = self._task
        if task is not None:
            self.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def start_command(
        self,
        spec: CommandSpec,
        *,
        trusted: bool = False,
        on_reconcile: Callable[[FingerprintDiff], None] | None = None,
        rerun: Callable[[], None] | None = None,
    ) -> str | None:
        del rerun
        app = self.ide
        if self.busy:
            app._set_status("A command is already running.")
            return None
        self._cancelling = False
        app._set_status(f"Running {spec.display_label}…")
        output_lines: list[str] = []

        def on_output(line: str) -> None:
            if len(output_lines) >= 200:
                output_lines.pop(0)
            output_lines.append(line)

        async def execute() -> None:
            changes: FingerprintDiff | None = None

            def capture_changes(diff: FingerprintDiff) -> None:
                nonlocal changes
                changes = diff

            try:
                if self._cancelling:
                    raise asyncio.CancelledError
                result = await run_command_streaming(
                    spec,
                    on_output=on_output,
                    on_changes=capture_changes,
                    project_root=spec.cwd,
                    repo_root=app._enclosing_git_root(str(spec.cwd)),
                    trusted=trusted,
                )
                changes = result.changes
                if not app._closing:
                    tail = output_lines[-1] if output_lines else f"exit {result.exit_code}"
                    app._set_status(f"{spec.display_label} · {result.status} ({tail})")
            except asyncio.CancelledError:
                if not app._closing:
                    app._set_status(f"{spec.display_label} · cancelled")
            except (CommandRunnerError, DbtError, OSError, ValueError) as exc:
                if isinstance(exc, CommandRunnerError) and exc.changes is not None:
                    changes = exc.changes
                if not app._closing:
                    app._set_status(f"{spec.display_label} · failed: {exc}")
            finally:
                self._task = None
                self._cancelling = False
                if not app._closing:
                    app._sync_run_enabled()
                    if changes is not None and changes.changed and on_reconcile is not None:
                        on_reconcile(changes)

        self._task = asyncio.create_task(execute())
        app._sync_run_enabled()
        return uuid4().hex

    def record_command_result(
        self,
        spec: CommandSpec,
        result: CommandResult,
        *,
        rerun: Callable[[], None] | None = None,
    ) -> str:
        del rerun
        self.ide._set_status(f"{spec.display_label} · {result.status} (exit {result.exit_code})")
        return uuid4().hex


_EMPTY_RESULTS = "No query results · Run SQL to see rows"
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    reloaded_pages: tuple[str, ...] = ()
    missing_pages: tuple[str, ...] = ()
    conflicting_dirty_pages: tuple[str, ...] = ()
    repo_changed: bool = False
    git_head_changed: bool = False
    ai_reviews_flagged: int = 0


@dataclass(frozen=True, slots=True)
class _RunningQuery:
    workspace: str
    source: DataSource
    page: str
    started: float


@dataclass(frozen=True, slots=True)
class _QueryInput:
    sql: str
    dbt_path: str
    start: int
    end: int
    cte: SelectedCte | None = None

    @property
    def render_cte_name(self) -> str | None:
        return self.cte.name if self.cte and self.cte.needs_render else None


@dataclass
class _CompiledDbt:
    workspace: str
    file: str
    revision: str
    settings: Any
    runtime_path: str
    run: Any
    result: Any
    invalidated: bool = False
    draft_dirty: bool = False

    @property
    def stale(self) -> bool:
        return self.invalidated or self.draft_dirty



@dataclass(frozen=True)
class _DbtDraftText:
    authored: str
    authored_dirty: bool
    edited_preview: bool = False

    @property
    def dirty(self) -> bool:
        return self.authored_dirty or self.edited_preview

    @classmethod
    def from_page(cls, link: dict, document: str, views: dict) -> _DbtDraftText:
        revision = link["revision"]
        if file_revision(document) == revision:
            return cls(document, False)
        if views.get("project_dir") != link["project_dir"] or views["sql"] == views["jinja"]:
            return cls(document, True)
        # Older Pages kept only the pair. Native SQL can itself be the original.
        authored = views.get("authored")
        if authored is None:
            authored = views["sql"] if file_revision(views["sql"]) == revision else views["jinja"]
        if document in (views["sql"], views["jinja"]):
            return cls(authored, file_revision(authored) != revision)
        if has_query_jinja(authored, dbt_file=True) and not has_query_jinja(document, dbt_file=True):
            return cls(authored, file_revision(authored) != revision, edited_preview=True)
        return cls(document, True)


class IdeScreen(Screen):
    """Keep Tab inside the workspace query; forms and dialogs retain field navigation."""

    BINDINGS = [
        Binding("tab", "noop", "Tab", show=False),
        Binding("shift+tab", "previous_field", "Shift Tab", show=False),
        Binding("ctrl+c,super+c", "screen.copy_text", "Copy selected text", show=False),
        Binding("escape", "dismiss_transient", "Dismiss popup", show=False, priority=True),
    ]

    @property
    def _ide(self) -> DataPugApp:
        return cast("DataPugApp", self.app)

    def on_screen_resume(self) -> None:
        # Setup and project settings can enable a workspace beneath a modal.
        if self._ide._review_check_pending:
            self._ide.call_after_refresh(self._ide._check_workspace_review)

    def action_noop(self) -> None:
        """The function form has fields; the query workspace never walks panes."""
        if self._in_header() or self._ide.function_mode:
            self.focus_next()
        elif self.focused is self._ide.editor and self._ide.editor.file_format == "yaml":
            raise SkipAction()

    def action_previous_field(self) -> None:
        if self._in_header() or self._ide.function_mode:
            self.focus_previous()

    def _in_header(self) -> bool:
        return (self.app.query_one(QueryToolbar).has_focus_within or self.app.query_one("#document-header").has_focus_within
                or self.app.query_one(AssistantSlot).has_focus_within
                or (self.focused is not None and any(isinstance(parent, ProblemsDock) for parent in self.focused.ancestors)))

    def _forward_event(self, event: events.Event) -> None:
        if self._ide._intercept_screen_mouse(self, event):
            event._set_forwarded()
            return
        super()._forward_event(event)

    def action_dismiss_transient(self) -> None:
        lineage = self._ide.lineage
        if lineage.visible:
            # Floating windows own Escape even before their deferred focus lands,
            # or after a mouse click puts focus back on the graph underneath.
            if lineage.diff_popup.display:
                lineage.close_diff_popup()
                return
            if lineage.code_popup.display:
                lineage.close_show()
                return
        editor = self.focused
        if isinstance(editor, QueryTextArea) and editor.dismiss_feedback_hover():
            return
        if (editor is None or not isinstance(pane := editor.parent, EditorPane) or editor is not pane.editor
                or self._ide.session.completion_keys["completion_toggle"] == "escape"
                or not pane.palette.dismiss_ai()):
            raise SkipAction()




class EditorSlot(Vertical):
    BINDINGS = [Binding("alt+w", "app.close_dbt_file", "Close file", show=False, id="close_dbt_file")]

    def on_resize(self) -> None:
        ide = cast("DataPugApp", self.app)
        if getattr(ide, "_workspace_ready", False) and ide.lineage.visible:
            self.call_after_refresh(ide.lineage.reposition_overlays)


class OutputControls(Horizontal):
    """Splitter header bar that exposes a visible drag grip whenever space permits."""

    copy_label = "Copy"

    def on_mount(self) -> None:
        self.sync_grip()

    def on_resize(self) -> None:
        self.sync_grip()

    def sync_grip(self) -> None:
        if not self.is_mounted:
            return
        title = self.query_one(ActivityOutput)
        grip = self.query_one("#output-splitter-grip")
        actions = self.query_one("#results-actions")
        total_w = self.size.width
        # GUARD: Keep a wide, obvious drag grip (#output-splitter-grip) on #editor-splitter
        # at every workbench width so query results are never stuck or crushed to 0-3 cells.
        wide = total_w >= 104
        close = self.query_one("#output-close", Button)
        close.label = "Hide output" if wide else "Hide"
        copy = self.query_one("#results-copy", Button)
        copy.label = self.copy_label if total_w >= 58 else "Copy"
        pin = self.query_one("#results-pin", Button)
        pin.label = "Unpin" if pin.has_class("pinned") else "Keep snapshot" if wide else "Keep"
        close_tab = self.query_one("#results-close", Button)
        close_tab.label = "Close tab" if wide else "Tab ×"

        def _measure_buttons() -> int:
            close_w = Content.from_text(close.label).cell_length + 1
            close.styles.width = close_w
            used = close_w
            if actions.display:
                for button in actions.query(Button):
                    if button.display:
                        bw = Content.from_text(button.label).cell_length
                        button.styles.width = bw
                        used += bw + 1
            return used

        buttons = _measure_buttons()
        # GUARD: On ultra-narrow workbenches (e.g. both sidebars open), shorten close/tab buttons
        # before ever letting them crowd out #output-splitter-grip.
        if total_w > 0 and total_w - buttons < 4:
            close.label = "×"
            close_tab.label = "×"
            copy.label = "Copy"
            if not pin.has_class("pinned"):
                pin.label = "Pin"
            buttons = _measure_buttons()
        available = max(0, total_w - buttons)
        grip.display = available > 0
        min_grip = 8 if available >= 16 else 4
        title_budget = max(0, available - min_grip - 1)  # reserve grip + right margin
        title.display = title_budget >= 6
        title.styles.width = "auto" if title._started is not None else Content(str(title.content)).cell_length + 2
        title.styles.max_width = title_budget


class OutputSlot(Vertical):
    """Resizable results pane; keeps rows visible when tight.

    GUARD: Keyboard resize bindings live globally on DataPugApp so users can resize
    query results from anywhere in the workspace, not only when OutputSlot has focus.
    """

    def on_resize(self, event: events.Resize) -> None:
        if event.size.height:
            self.set_class(event.size.height <= 6, "tight-output")

    def on_show(self) -> None:
        if self.size.height:
            self.set_class(self.size.height <= 6, "tight-output")


class ExplorerSlot(Vertical):
    BINDINGS = [Binding("escape", "app.dismiss_explorer", "Hide explorer", show=False, priority=True, id="explorer_dismiss")]


class ExplorerTabs(TabbedContent):
    BINDINGS = [
        Binding("up", "page_search", "Search pages", show=False, priority=True),
        Binding("down", "page_list", "Select page", show=False, priority=True),
    ]

    def on_mount(self) -> None:
        self.query_one(Tabs).mount(Button(
            Content("[x]"), id="explorer-close", classes="pane-close", compact=True,
            tooltip=binding_tooltip(ExplorerSlot.BINDINGS, "app.dismiss_explorer", context="Explorer focused"),
        ))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {"page_search", "page_list"}:
            if self.active != "tab-pages":
                return False
            focused = self.screen.focused
            if isinstance(focused, Tabs):
                return True  # The user just clicked the Pages tab itself.
            if action == "page_search":
                listing = self.query_one("#pages-list", OptionList)
                return focused is listing and listing.highlighted in (0, None)
            return focused is self.query_one("#page-search", Input)
        return super().check_action(action, parameters)

    def action_page_search(self) -> None:
        self.query_one("#page-search", Input).focus()

    def action_page_list(self) -> None:
        self.query_one("#pages-list", OptionList).focus()


class AssistantSlot(Vertical):
    # None means explicitly closed without changing the saved Conversations preference.
    view: str | None = "conversations"
    BINDINGS = [Binding("escape", "close", "Hide sidebar", show=False, id="assistant_close")]
    REVIEW_MODES = {"ai-edits": DiffMode.AI_REVIEW, "git": DiffMode.GIT_DIFF}

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__(id="assistant-slot")
        self.review = ChangeReview(ide)
        self.conversations = Tab("Conversations", id="sidebar-conversations")
        self.runs_tab = Tab("Runs", id="sidebar-runs")
        self.ai_edits = Tab("AI Edits (0)", id="sidebar-ai-edits")
        self.git = Tab("Git (—)", id="sidebar-git")
        self.ai_edits.tooltip = "Proposals from open conversations and files awaiting AI review"
        self.git.tooltip = "Staged, unstaged and untracked files, plus project drafts"
        self.ai_edits.display = self.git.display = False
        self.runs_tab.display = dbt_extension_installed()
        self.tabs = Tabs(self.conversations, self.runs_tab, self.ai_edits, self.git,
                         id="sidebar-tabs")

    @property
    def auxiliary(self) -> bool:
        return self.view not in (None, "conversations")

    def sync_reviews(self, badges: Any) -> None:
        if not self.is_mounted:
            return
        if not badges.enabled and self.tabs.active.removeprefix("sidebar-") in self.REVIEW_MODES:
            fallback = "runs" if dbt_extension_installed() else "conversations"
            # Don't reopen a closed sidebar or start a chat when leaving a project.
            if self.view is not None:
                self.select_view(fallback)
            else:
                self.tabs.active = f"sidebar-{fallback}"
        self.ai_edits.display = self.git.display = badges.enabled
        self.review.sync(badges)
        self._label_tabs()

    def on_resize(self) -> None:
        self._label_tabs()

    def _label_tabs(self) -> None:
        # Keep the counts reachable when the splitter narrows the strip.
        ai, git = self.review.counts
        width = self.tabs.size.width or 39
        extra = len(ai) + len(git) - 2
        compact = self.ai_edits.display and width < 39 + extra
        tight = width < 31 + extra
        gap = "" if width < 25 + extra else " "
        for tab, label in (
            (self.conversations, "Chats" if compact else "Conversations"),
            (self.ai_edits, f"{'AI' if tight else 'AI Edits'}{gap}({ai})"),
            (self.git, f"Git{gap}({git})"),
        ):
            if tab.label_text != label:
                tab.label = label

    def select_view(self, view: str | None) -> None:
        self.view = view
        self.query_one(ConversationTabs).display = view == "conversations"
        for panel in self.query("#runs-panel"):
            panel.display = view == "runs"
        self.review.select_mode(self.REVIEW_MODES.get(view or ""))
        if view != "conversations":
            # A hidden conversation may still receive replies, but isn't foreground authority.
            self.query_one(AIPanel).display = False
        if view is not None:
            self.tabs.active = f"sidebar-{view}"

    def action_close(self) -> None:
        cast("DataPugApp", self.app)._close_assistant()


def column_label(column: ColumnDef) -> Text:
    """A column row in the schema explorer: the name, then its dtype."""
    return Text.assemble(column.name, "  ", (column.type, "dim"))


def dataset_label(name: str, rows: int | None) -> Text:
    """Remote schemas need not scan whole tables just to populate the explorer."""
    detail = "row count not loaded" if rows is None else f"{rows} rows"
    return Text.assemble((name, "bold"), "  ", (detail, "dim"))


class _SourceAction(Enum):
    RECONNECT = "reconnect-source"
    ADD = "add-source"
    EDIT = "edit-source"
    CLONE = "clone-source"
    LINK_PROJECT = "project-postgres"
    PROTECTION = "execution-protection"
    EXAMPLE = "example-project"
    REMOVE_PROJECT = "remove-project"


class _BrandMenuButton(Button):
    """Keep the current pane focused on mouse click while staying Tab-reachable."""

    FOCUS_ON_CLICK = False


class _WorkspaceSourceSelect(Select[str | _SourceAction]):
    def compose(self) -> ComposeResult:
        yield SelectCurrent(self.prompt)
        yield WorkspaceSelectOverlay(type_to_search=self._type_to_search).data_bind(compact=Select.compact)


class HistoryPreview(Static):
    """A bounded query reading surface, never an editor or a focus target."""

    can_focus = False

    def __init__(self, **kwargs) -> None:
        super().__init__("", markup=False, **kwargs)
        self.document: str | None = None
        self._rendered: tuple[str, int, int] | None = None
        self.border_title = "History · preview"

    def show_document(self, document: str, width: int, height: int) -> None:
        key = (document, width, height)
        if key == self._rendered:
            return
        self._rendered = key
        rows = max(1, height - 2)
        columns = max(1, width - 4)
        excerpt = document[:columns * rows]
        lines = Text(excerpt).wrap(self.app.console, columns, overflow="fold")
        self.update(Text("\n").join(lines[:rows]))
        clipped = len(excerpt) < len(document) or len(lines) > rows
        self.border_subtitle = "… more below" if clipped else "Read only"

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # Like the palette, do not let a click focus a scrollable ancestor.
        cast("DataPugApp", self.app)._focus_editor()
        event.stop()
        event.prevent_default()


class DataPugApp(App):
    """The native SQL IDE: query documents, live metadata and buffered rows."""

    CSS_PATH = "app.tcss"
    TITLE = "DataPug"
    SUB_TITLE = "native SQL IDE"

    # Result tabs, explorer and conversation panel stay mounted across modes.
    TAB_PANES: dict[str, str] = {
        "results": "tab-results",
        "sql": "tab-sql",
        "history": "tab-history",
    }
    PANES: dict[str, str] = {
        **TAB_PANES, "schema": "#schema-pane", "ai": "#workspace-ai",
    }
    PANE_TITLES: dict[str, str] = {
        "results": "Results pane",
        "sql": "SQL pane",
        "history": "History pane",
        "schema": "Schema pane",
        "ai": "AI conversations (right)",
    }
    # Autosave after typing pauses; one timer absorbs the whole key-repeat burst.
    _WORKSPACE_SAVE_INTERVAL = 0.2
    # Idle pause before running a trusted fast repo formatter CLI (sqlfmt / non-dbt sqlfluff).
    _REPO_FORMAT_IDLE_DELAY = 1.5

    # Priority bindings so they win over the focused editor's own keys — the
    # editor claims ctrl+k for "delete to line end" and the app needs it.
    BINDINGS = [
        Binding("ctrl+q", "back_or_quit", "Back / Quit", show=False, id="app_back_or_quit"),
        Binding("alt+m", "datapug_menu", "DataPug menu", priority=True, show=False, id="app_datapug_menu"),
        Binding("ctrl+j", "conversations", "Conversations", priority=True, id="app_conversations"),
        Binding("alt+1", "workspace_drawer", "Toggle Explorer", priority=True, show=False, id="app_workspace_drawer"),
        Binding("alt+2", "workspace_surface", "Switch editor/output", priority=True, show=False, id="app_workspace_surface"),
        Binding("alt+3", "runs", "Runs", priority=True, show=False, id="app_runs"),
        Binding("ctrl+enter", "run_or_chat", "Run SQL / send chat", priority=True, id="editor_run_or_chat"),
        Binding("f5", "run_default", "Run", priority=True, show=False, id="editor_run_default"),
        Binding("shift+enter", "preview_test_query", "Preview test query", priority=True, show=False, id="editor_preview_test_query"),
        Binding("ctrl+shift+enter", "run_selected", "Run selected toolbar action", priority=True, id="editor_run_selected"),
        Binding("alt+r", "run_choices", "Run choices", priority=True, show=False, id="editor_run_choices"),
        DBT_TARGET_BINDING,
        Binding("shift+f5", "run(True)", "Read-only page", priority=True, id="editor_run_readonly"),
        Binding("ctrl+shift+f5", "run(False)", "Run native SQL", priority=True, id="editor_run_native"),
        Binding("f8", "cancel_operation", "Cancel query or connection", priority=True, show=False, id="editor_cancel_operation"),
        Binding("f10", "query_actions", "Query actions", show=False, id="app_query_actions"),
        Binding("shift+f8", "go_to_run_error", "Go to query error", show=False, id="editor_go_to_run_error"),
        Binding("ctrl+f", "find_sql", "Find / Replace", priority=True, show=False, id="editor_find_sql"),
        Binding("ctrl+s", "save_file", "Save / Format file", priority=True, show=False, id="editor_save_file"),
        Binding("ctrl+shift+f", "format_sql", "Format SQL", priority=True, show=False, id="editor_format_sql"),
        Binding("f7", "query_sections", "Collapse or expand all SQL sections", priority=True, show=False, id="editor_query_sections"),
        Binding("ctrl+k", "compile", "SQL preview", priority=True, id="editor_compile"),
        Binding("ctrl+w", "close_result_tab", "Close result tab", show=False, id="app_close_result_tab"),
        Binding("escape", "close_output", "Hide results window", show=False, id="app_close_output"),
        # GUARD: Keep results resize bindings global so users can resize query results
        # from anywhere (editor, explorer, AI sidebar, results, tabs), never stuck.
        Binding("alt+up", "resize_results(-1)", "Taller results window", show=False, id="results_grow_window"),
        Binding("alt+down", "resize_results(1)", "Shorter results window", show=False, id="results_shrink_window"),
        Binding("alt+shift+up", "resize_results(-5)", "Taller results window (5 rows)", priority=True, show=False, id="results_grow_window_fast"),
        Binding("alt+shift+down", "resize_results(5)", "Shorter results window (5 rows)", priority=True, show=False, id="results_shrink_window_fast"),
        Binding("f6", "compile", "SQL preview", priority=True, show=False, id="editor_compile_f6"),
        Binding("ctrl+r", "preview_function", "Preview function", show=False, id="editor_preview_function"),
        Binding("ctrl+d", "delete_function", "Delete function", priority=True, show=False, id="editor_delete_function"),
        Binding("ctrl+o", "add_source", "Data source", priority=True, id="app_add_source"),
        Binding("ctrl+n", "new_query", "New query", priority=True, id="app_new_query"),
        Binding("ctrl+pageup", "cycle_pinned(-1)", "Previous open tab", show=False, id="app_prev_tab"),
        Binding("ctrl+pagedown", "cycle_pinned(1)", "Next open tab", show=False, id="app_next_tab"),
        Binding("alt+shift+w", "close_all_tabs", "Close all tabs", show=False, id="app_close_all_tabs"),
        Binding("alt+y", "toggle_yaml_form", "Switch YAML RAW / UI", show=False, id="editor_toggle_yaml_form"),
        Binding("alt+g", "git_status", "Git status", show=False, id="editor_git_status"),
        Binding("alt+shift+g", "inline_git_diff", "Toggle inline Git diff", show=False, id="editor_inline_git_diff"),
        Binding("alt+l", "lineage_graph", "Toggle Lineage Graph", show=False, id="app_lineage_graph"),
        Binding("alt+x", "run_terminal_command", "Run command", priority=True, show=False, id="app_run_command"),
        # The way back into Settings when the Intellisense switch has the
        # palette shut — `\settings` itself needs the popup.
        Binding("f12", "dbt_definition", "Open relation definition", show=False, id="editor_dbt_definition"),
        Binding("alt+f12", "dbt_compiled_counterpart", "Go to source / compiled counterpart", priority=True, show=False, id="editor_dbt_compiled_counterpart"),
        Binding("shift+f12", "dbt_references", "Find dbt references", show=False, id="editor_dbt_references"),
        Binding("f2", "dbt_rename", "Rename dbt model", show=False, id="editor_dbt_rename"),
        Binding("shift+f2", "dbt_rename_column", "Rename dbt output column", show=False, id="editor_dbt_rename_column"),
        Binding("f9", "dbt_inspect", "Inspect SQL at caret", show=False, id="editor_dbt_inspect"),
        Binding("shift+f9", "dbt_expand_star", "Expand dbt SELECT *", show=False, id="editor_dbt_expand_star"),
        Binding("ctrl+comma", "settings", "Settings", priority=True, id="app_settings"),
    ]

    def __init__(self, session: Session | None = None, *, show_opening: bool = False,
                 start_setup: bool = False, startup_updates: bool = False, **kwargs) -> None:
        ext = get_dbt_extension()
        if "css_path" not in kwargs:
            ext_css = get_registry().css_paths()
            if ext_css:
                kwargs["css_path"] = [Path(__file__).with_name("app.tcss"), *ext_css]
        super().__init__(**kwargs)
        self._dbt_ext = ext
        self.session = session if session is not None else Session()
        self._welcome_on_startup = not start_setup and show_opening and self.session.offer_setup_guide
        self._guide_on_startup = start_setup or self._welcome_on_startup
        self._startup_updates = startup_updates and not self._guide_on_startup
        self._update_ticket: str | None = None
        self._update_check_task: asyncio.Task[None] | None = None
        self._opening = PugSplash() if show_opening and self.session.entry_screen else None
        self.set_keymap(self.session.keymap)
        for theme in CUSTOM_THEMES:
            self.register_theme(theme)
        self.theme = self.session.theme
        self.ai_chats = AIChats(self, self.session, page_current=self._chat_page_current)
        self._document_identity = self.session.workspace["document_id"]
        self._open_pages = self.session.open_page_ids()
        self._workspace_key = self.session.source_key()
        document = self.session.workspace.get("document")
        self._initial_document = document or ""
        self._dbt_file: dict[str, str] | None = None
        self._yaml_form_page: str | None = None
        # A loaded page or conversion preview is not itself an edit to a project file.
        self._dbt_autosave_text = ""
        self._dbt_load_baseline: tuple[str, str] | None = None
        self.dbt_authoring: Any = _dbt_sym("DbtAuthoring")(self) if self._dbt_ext is not None else SqlAuthoring(self)
        self.lineage: Any = _dbt_sym("LineageWorkspace")(self) if self._dbt_ext is not None else _NullLineageWorkspace()
        self.diff_controller = DiffController(self)
        self.model_badges: Any = _dbt_sym("WorkspaceModelBadges").empty() if self._dbt_ext is not None else _NullModelBadges()
        self._badge_sig: tuple = ()
        self.workspace_layout = WorkspaceLayout(self)
        self.dreams = DreamInbox(self)
        self.git_badge = GitStatusButton(binding_tooltip(self.BINDINGS, "git_status"))
        self._sidebar = AssistantSlot(self)
        self.inline_git: InlineGit | None = None
        self._compiled_dbt: _CompiledDbt | None = None
        self.runs: Any = _dbt_sym("WorkspaceRuns")(self) if self._dbt_ext is not None else _CoreCommandRuns(self)
        self._destination_target: Any | None = None
        self._destination_resolved = False
        self._reconcile_timer = None
        self._repo_format_timer: Timer | None = None
        self._repo_format_seq = 0
        self._repo_format_scan_busy = False
        self._repo_format_scan_pending: tuple[str, bool] | None = None
        self._declined_formatter_fps: set[str] = set()
        self._last_cli_formatted: tuple[str, str, str] | None = None
        self._pending_reconcile: dict[str, Any] | None = None
        self._project_link_available = False
        self._destination_request = 0
        self._project_catalog_note = ""
        self._workspace_editor: TextArea | None = None
        self._workspace_timer = None
        self._workspace_edited = 0.0
        self._workspace_write_pending = False
        self._workspace_writer_running = False
        self._workspace_status: Static | None = None
        self._workspace_ready = False
        self._workspace_snapshot: dict = {}
        self._autosave_error = ""
        self._query_runner = QueryRunner(self.session)
        self._running_query: _RunningQuery | None = None
        self._dbt_query_task: asyncio.Task[Any] | None = None
        self._closing = False
        self.function_mode = False
        self._function_started = bool(self.session.workspace.get("function_draft"))
        self._page_rows: tuple = ()
        self._last_explorer_tab = "tab-schema"
        self._value_reads: dict[tuple[int, str, str, int], asyncio.Task] = {}
        self._function_pick: tuple | None = None
        self._connection_progress: ConnectionProgress | None = None
        self._connection_generation = 0
        self._connection_target: str | None = None
        self._after_connect: Callable[[DataSource | None], None] | None = None
        self._startup_connection_started = False
        self._review_check_pending = False
        self._data_tabs: dict[str, dict] = {}
        self._data_tab_seq = 0
        self._command_history: dict[str, list[str]] = {}
        self._screen_shift_select = ScreenShiftSelect()
        self._results_closed = not any(self.session.pane_visibility[name] for name in self.TAB_PANES)
        self._main_outcome: RunOutcome | None = None
        self._plan_tree: PlanTree | None = None
        self._workspace_outputs: dict[str, tuple[RunOutcome | None, str, bool]] = {}

    def get_driver_class(self) -> type[Driver]:
        if os.name == "nt" and constants.DRIVER is None:
            from .windows import DataPugWindowsDriver

            return DataPugWindowsDriver
        if os.name == "posix" and constants.DRIVER is None:
            from .ghostty import DataPugPosixDriver, GhosttyDriver  # POSIX-only (termios).

            if (
                os.environ.get("TERM_PROGRAM", "").casefold() == "ghostty"
                or os.environ.get("TERM") == "xterm-ghostty"
                or os.environ.get("GHOSTTY_RESOURCES_DIR")  # Retained by multiplexers.
            ):
                return GhosttyDriver
            return DataPugPosixDriver
        return super().get_driver_class()

    def get_default_screen(self) -> Screen:
        """The IDE runs on `IdeScreen`, whose tab does not walk the panes."""
        return IdeScreen(id="_default")

    def _attach_screen_shift_mouse(self, screen: Screen) -> None:
        if isinstance(screen, IdeScreen) or getattr(screen, "_datapug_shift_mouse", False):
            return
        original = screen._forward_event

        def forward(event: events.Event) -> None:
            if self._intercept_screen_mouse(screen, event):
                event._set_forwarded()
                return
            original(event)

        setattr(screen, "_datapug_shift_mouse", True)
        setattr(screen, "_forward_event", forward)

    def _intercept_screen_mouse(self, screen: Screen, event: events.Event) -> bool:
        if event.is_forwarded:
            return False
        if isinstance(event, events.MouseDown) and event.button == 1 and not self.mouse_captured:
            if event.shift and not event.ctrl and not event.meta:
                return self._handle_shift_mouse_down(event)
            if not event.shift and not event.ctrl and not event.meta:
                self._screen_shift_select.record_plain_down(screen, event)
            return False
        if (isinstance(event, events.Click) and event.button == 1 and event.chain >= 2
                and event.shift and not event.ctrl and not event.meta):
            # Suppress Textual's Widget._on_click chain>=2 text_select_all() on rapid Shift+Clicks.
            try:
                widget, _ = screen.get_widget_at(*event.screen_offset)
            except NoWidget:
                return False
            if isinstance(widget, (TextArea, Input)) or (widget.allow_select and not widget.has_class("-textual-system")):
                return True
        return False

    def _record_shift_pointer(self, event: events.MouseDown) -> None:
        if not self.app_focus:
            self.app_focus = True
        self.mouse_position = Offset(event.x, event.y)
        self.mouse_position_high_resolution = (event.screen_x, event.screen_y)
        # Prevent MouseUp from synthesizing a Click(chain=2) that triggers Widget._on_click text_select_all().
        self._mouse_down_widget = None

    def _dismiss_overlay_for_shift_click(self, widget: Widget, event: events.MouseDown) -> DraftTextArea | None:
        for node in (widget, *widget.ancestors):
            if isinstance(node, CommandPalette):
                editor = node.editor
                node.close()
                if isinstance(editor, DraftTextArea) and editor.region.contains_point(event.screen_offset):
                    return editor
                return None
            if isinstance(node, CompletionDetails):
                pane = node.parent
                if isinstance(pane, EditorPane):
                    pane.palette.close()
                    editor = pane.editor
                    if isinstance(editor, DraftTextArea) and editor.region.contains_point(event.screen_offset):
                        return editor
                return None
            if isinstance(node, RelationHover):
                editor = node.editor
                editor.dismiss_feedback_hover()
                if editor.region.contains_point(event.screen_offset):
                    return editor
                return None
        return None

    def _handle_shift_mouse_down(self, event: events.MouseDown) -> bool:
        try:
            widget, region = self.screen.get_widget_at(*event.screen_offset)
        except NoWidget:
            self._screen_shift_select.clear(self.screen)
            return False
        if (editor := self._dismiss_overlay_for_shift_click(widget, event)) is not None:
            self._screen_shift_select.clear(self.screen)
            self.screen.clear_selection()
            self.screen.set_focus(editor, scroll_visible=False)
            shift_select_text_area(editor, event, editor.region)
            self._record_shift_pointer(event)
            return True
        if isinstance(widget, Input):
            if not shift_select_input(widget, event, region):
                return False
            self._screen_shift_select.clear(self.screen)
            self.screen.clear_selection()
            self._record_shift_pointer(event)
            return True
        if isinstance(widget, (TextArea, ResultsTable)):
            self._screen_shift_select.clear(self.screen)
            return False
        if self._screen_shift_select.extend_shift_down(self.screen, event):
            self._record_shift_pointer(event)
            return True
        return False

    async def on_event(self, event: events.Event) -> None:
        if (self._opening is not None and self._workspace_ready and not event.is_forwarded
                and isinstance(event, (events.Key, events.Paste, events.MouseDown))):
            if self._guide_on_startup and isinstance(event, events.Key) and event.key == "ctrl+q":
                self.exit()
                return
            self._dismiss_opening()
            # Never pass a dismissal through to a setup control. Returning users
            # can still type or paste directly into their restored draft.
            if isinstance(event, events.MouseDown):
                self.screen.suppress_click()
                return
            if self._guide_on_startup:
                return
            if isinstance(event, events.Key) and not event.is_printable and event.key not in {"ctrl+q", "ctrl+o"}:
                return
        if isinstance(event, events.AppBlur) or (
            isinstance(event, events.MouseDown) and not event.is_forwarded
        ):
            # A release outside the terminal or after hiding a drag target may
            # never reach its widget. A new press must hit-test independently.
            if (captured := self.mouse_captured) is not None:
                if isinstance(captured, TextArea):
                    captured._end_mouse_selection()
                elif isinstance(captured, Input):
                    captured._end_selecting()
                captured.release_mouse()
            if isinstance(event, events.AppBlur):
                self.screen.suppress_click()
                if self._workspace_ready and not self._closing:
                    self.active_sql_editor().dismiss_feedback_hover()
            elif event.button == 1:
                # GUARD: A terminal can deliver an entire splitter drag in one read. Capture
                # before Textual queues MouseDown on the title/grip, or MouseMove/MouseUp will
                # route to the editor or results grid and leave query results stuck.
                target = self.screen.get_focusable_widget_at(*event.screen_offset)
                # WezTerm reserves Shift for terminal selection by default. Route
                # Option/Alt alone through the same press logic, only over text.
                if event.meta and not event.shift and not event.ctrl and isinstance(target, (DraftTextArea, Input)):
                    event.shift, event.meta = True, False
                if isinstance(target, PaneSplitter) and target.can_drag:
                    self._screen_shift_select.clear(self.screen)
                    target.capture_mouse()
                elif event.shift and not event.ctrl and not event.meta:
                    if self._handle_shift_mouse_down(event):
                        return
                elif not event.shift and not event.ctrl and not event.meta:
                    self._screen_shift_select.record_plain_down(self.screen, event)
        await super().on_event(event)

    # -- layout -------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Horizontal(id="document-header"):
            brand_tip = binding_tooltip(self.BINDINGS, "datapug_menu")
            mark = Static(">_", id="brand-mark")
            mark.tooltip = brand_tip
            yield mark
            with Vertical(id="brand-tools"):
                brand = _BrandMenuButton("DataPug ▾", id="workspace-brand", name="DataPug menu",
                                         compact=True, tooltip=brand_tip)
                brand.active_effect_duration = 0
                yield brand
                yield Button("◧", id="show-explorer", name="Toggle Explorer", classes="pane-opener",
                             compact=True, tooltip="toggle Explorer")
            with Horizontal(id="page-pin-bar"):
                with PinnedPageTabs(id="pinned-pages"):
                    with CurrentPageTab(id="active-page-tab", classes="document-tab"):
                        yield OrbitMark("▤", id="file-mark")
                        yield Static("Untitled query", id="page-title", markup=False)
                        with Horizontal(id="dbt-file-bar"):
                            yield FileTabPath("", id="dbt-file-path", markup=False)
                            yield Static("", id="dbt-file-state", markup=False)
                        yield Button("×", id="dbt-close-file", compact=True,
                                     tooltip=binding_tooltip(EditorSlot.BINDINGS, "app.close_dbt_file",
                                                             context="Editor focused") + " · Keep draft in Pages")
                with Horizontal(id="lineage-tab", classes="document-tab"):
                    yield Button("Lineage", id="lineage-tab-open", compact=True,
                                 tooltip=binding_tooltip(self.BINDINGS, "lineage_graph"))
                    yield Button("×", id="lineage-tab-close", compact=True, tooltip="Close Lineage tab")
                yield Button("+ Query", id="tab-new", name="New Query Page", compact=True,
                             tooltip=binding_tooltip(self.BINDINGS, "new_query", description="New Query Page"))
                # GUARD: Never hide #header-command — the command runner must stay one click away.
                yield Button(">_ Command", id="header-command", name="Run command", compact=True,
                             tooltip=binding_tooltip(self.BINDINGS, "run_terminal_command"))
                with Horizontal(id="workspace-links"):
                    for key, name, action in (("lineage", "Lineage", "lineage_graph"), ("runs", "Runs", "runs"),
                                              ("ai", "AI", "conversations")):
                        yield Button(name, id=f"nav-{key}", compact=True, tooltip=binding_tooltip(self.BINDINGS, action))
                    yield Button("Git", id="nav-git", compact=True, tooltip="Review changes and staged files")
            yield Static("Function editor", id="function-heading")
            yield Button("◨", id="show-sidebar", name="Open right sidebar", classes="pane-opener",
                         compact=True, tooltip="Open right sidebar")
        with Horizontal(id="body"):
            with ExplorerSlot(id="explorer-slot"):
                initial_tab = self.session.workspace["explorer_tab"]
                if initial_tab == "agents" or (initial_tab == "dbt" and not self.session.dbt_enabled):
                    initial_tab = "schema"
                with ExplorerTabs(initial="tab-" + initial_tab, id="explorer-tabs"):
                    with TabPane("Schema", id="tab-schema"):
                        with Vertical(id="schema-pane"):
                            yield Button("Refresh schema", id="refresh-schema", compact=True,
                                         tooltip="Reload catalog metadata from the active source or SQLite dbt project")
                            yield Button("Base: HEAD", id="schema-diff-baseline", compact=True,
                                         tooltip="Active dbt diff baseline or branch compare — click to set baseline (e.g. main) or compare refs")
                            yield Tree(Text("datasets"), id="schema-tree")
                    with TabPane("Pages", id="tab-pages"):
                        with Horizontal(id="page-actions"):
                            yield Input(placeholder="Search pages…", id="page-search", compact=True)
                            yield Button("⋯", id="page-more", compact=True, tooltip="Page actions")
                        yield DeleteOptionList(id="pages-list", markup=False)
                        yield Static("Enter open · Delete remove", id="pages-hint", markup=False)
                    with TabPane("Functions", id="tab-functions"):
                        yield FnExplorer(id="fn-list-pane")
                    if self._dbt_ext is not None:
                        with TabPane("dbt", id="tab-dbt"):
                            yield _dbt_sym("DbtExplorer")(self, id="dbt-explorer")
                if self._dbt_ext is None:
                    yield ProblemsPanel(self, id="problems-panel")
            yield PaneSplitter("#explorer-slot", "width", "explorer", min_size=16,
                               min_remaining=30, id="explorer-splitter")
            with Vertical(id="work-bench"):
                with EditorSlot(id="editor-slot"):
                    with Horizontal(id="dbt-compile-split"):
                        editor_window_cls = _dbt_sym("LineageEditorWindow") if self._dbt_ext is not None else Vertical
                        with editor_window_cls(id="editor-window"):
                            with FloatingHeader("#editor-window", id="lineage-editor-header",
                                                classes="lineage-floating-header"):
                                yield Static("", id="lineage-editor-title", classes="lineage-floating-title", markup=False)
                                yield Button("Pop out", id="lineage-editor-popout", compact=True,
                                             tooltip="Open this file in the full editor")
                                yield Button(Content("[x]"), id="lineage-editor-close", classes="pane-close", compact=True,
                                             tooltip="Close in-graph query editor")
                            with QueryToolbar(id="query-toolbar"):
                                with Horizontal(id="run-tools"):
                                    yield RunSplitButton(binding_tooltip(self.BINDINGS, "run_choices"))
                                with Horizontal(id="query-tools"):
                                    with Horizontal(id="document-tools"):
                                        yield DocumentView()
                                        yield GitDiffToggle(
                                            on_tooltip=binding_tooltip(self.BINDINGS, "inline_git_diff",
                                                                       description="Show inline Git diff"),
                                            off_tooltip=binding_tooltip(self.BINDINGS, "inline_git_diff",
                                                                        description="Hide inline Git diff"),
                                        )
                                    with Horizontal(id="editor-actions"):
                                        # GUARD: Never hide #toolbar-new-query in the query console —
                                        # scratch query pages must always remain one click away.
                                        yield Button("New query", id="toolbar-new-query", name="New Query Page", compact=True,
                                                     tooltip=binding_tooltip(self.BINDINGS, "new_query", description="New Query Page"))
                                        yield Button("Find", id="open-find", name="Find / Replace", compact=True,
                                                     tooltip=binding_tooltip(self.BINDINGS, "find_sql"))
                                        yield Button("Format", id="format-query", name="Format", compact=True,
                                                     tooltip=binding_tooltip(self.BINDINGS, "format_sql") + " · Selection or whole draft")
                                        actions = Button("Actions", id="query-actions", name="Actions", compact=True,
                                                         tooltip=binding_tooltip(self.BINDINGS, "query_actions"))
                                        actions.active_effect_duration = 0
                                        yield actions
                            with Vertical(id="query-header"):
                                yield PageDetails(self, id="page-details")
                                if self._dbt_ext is not None:
                                    yield _dbt_sym("FirstQueryHint")()
                            yield FindBar(id="sql-find")
                            with Horizontal(id="editor-body"):
                                with EditorPane(id="editor-pane"):
                                    yield UnifiedDiffBar(id="diff-review-bar")
                                    yield CompletionTextArea(self._initial_document, dialect=self.session.source.dialect,
                                                             formatting_profile=self._editor_formatting_profile,
                                                             show_line_numbers=True, id="editor")
                                    yield CommandPalette(self.session, id="palette", markup=False,
                                                         template_completion=self.dbt_authoring.complete,
                                                         completion_style=self._completion_style,
                                                         repo_style_note=self._repo_style_note)
                                if self._dbt_ext is not None:
                                    yield _dbt_sym("YamlForm")(self._apply_yaml_form, load_tests=self._yaml_tests, id="yaml-form")
                                    with Vertical(id="dbt-compiled-pane"):
                                        yield Static("", id="dbt-compiled-status", markup=False)
                                        yield DraftTextArea("", read_only=True, soft_wrap=True, id="dbt-compiled-sql")
                                        with HorizontalScroll(id="dbt-compiled-actions"):
                                            yield Button("Preview Model", id="dbt-preview-model", compact=True)
                                            yield Button("Preview CTE", id="dbt-preview-cte", compact=True,
                                                         tooltip="Preview the top-level CTE at the source editor's caret")
                                            yield Button("Close", id="dbt-close-compiled", compact=True)
                            yield FnEditor(self, id="function-editor")
                        if self._dbt_ext is not None:
                            yield _dbt_sym("LineageCanvas")(id="lineage-canvas")
                            yield _dbt_sym("LineageCodePopup")(id="lineage-code-popup")
                            yield LineageDiffPopup(id="lineage-diff-popup")
                    yield Static("No files open", id="editor-empty", markup=False)
                with Horizontal(id="editor-context"):
                    yield Button("Statement", id="run-statement", compact=True,
                                 tooltip="Run only the SQL statement at the caret")
                    yield Button("Cancel", id="query-cancel", compact=True, variant="warning")
                    yield Button("Jump to error", id="query-jump", compact=True, variant="warning")
                    yield Button("Focus", id="compact-focus", compact=True, tooltip="Toggle editor-only view")
                    yield Button("", id="compact-surface", compact=True)
                    yield Button("", id="compact-explorer", compact=True)
                    yield Button("", id="compact-runs", compact=True)
                    yield Static("", id="alias-origin", markup=False)
                    yield CursorPosition("", id="cursor-position", markup=False)
                with PaneSplitter("#editor-slot", "height", "editor", min_size=6,
                                  min_remaining=5,
                                  can_reveal_pane=self.workspace_layout.can_split_output,
                                  reveal_pane=self.workspace_layout.reveal_editor_for_resize,
                                  hide_pane=self.workspace_layout.restore_maximized_output,
                                  id="editor-splitter"):
                    with OutputControls(id="output-controls", classes="pane-controls"):
                        yield ActivityOutput("Output", classes="pane-title", markup=False)
                        grip = Static("", id="output-splitter-grip", classes="splitter-grip")
                        grip.tooltip = "Drag up or down to resize results"
                        yield grip
                        with Horizontal(id="results-actions"):
                            yield Button("Copy", id="results-copy", compact=True,
                                         tooltip=binding_tooltip(ResultsTable.BINDINGS, "copy_selection", context="Results table focused"))
                            yield Button("Pin", id="results-pin", compact=True,
                                         tooltip="Keep this result across runs")
                            yield Button("Export…", id="results-export", compact=True,
                                         tooltip="Export results to CSV, Parquet or Excel")
                            yield Button("Tab ×", id="results-close", compact=True,
                                         tooltip=binding_tooltip(self.BINDINGS, "close_result_tab", context="Results focused"))
                        yield Button("Hide", id="output-close", classes="pane-close",
                                     compact=True, tooltip=binding_tooltip(self.BINDINGS, "close_output", context="Results focused")
                                     + " · reopen with \\results, \\sql or \\history")
                with OutputSlot(id="output-slot"):
                    with TabbedContent(id="result-tabs"):
                        with TabPane("Results 1", id="tab-results", classes="awaiting-result"):
                            yield Static("", id="results-error", markup=False)
                            yield ResultsTable(id="results-table", session=self.session, zebra_stripes=True, cursor_type="cell")
                            yield Static(_EMPTY_RESULTS, id="results-status", markup=False)
                        with TabPane("SQL", id="tab-sql"):
                            yield DraftTextArea("", read_only=True, soft_wrap=False, id="sql-text")
                        with TabPane("History", id="tab-history"):
                            yield DataTable(id="history-table", zebra_stripes=True, cursor_type="row")
                        with TabPane("Problems", id="tab-problems"):
                            yield ProblemsDock(self)
                    with Horizontal(id="result-pager"):
                        yield Button("← Previous", compact=True, id="result-prev",
                                     tooltip=binding_tooltip(ResultsTable.BINDINGS, "app.result_page(-1)", context="Result focused"))
                        yield Static("", id="result-page-number", markup=False)
                        yield Button("Next →", compact=True, id="result-next",
                                     tooltip=binding_tooltip(ResultsTable.BINDINGS, "app.result_page(1)", context="Result focused"))
                    with Vertical(id="function-output"):
                        yield Static("Function preview · Run preview saves the definition", classes="pane-title")
                        yield DataTable(id="fn-grid", zebra_stripes=True, cursor_type="cell")
                yield HistoryPreview(id="history-preview")
            yield PaneSplitter("#assistant-slot", "width", "ai", reverse=True,
                               min_size=28, min_remaining=30, id="ai-splitter")
            with self._sidebar:
                with Horizontal(id="assistant-controls", classes="pane-controls"):
                    yield self._sidebar.tabs
                    yield Button(Content("[x]"), id="assistant-close", classes="pane-close",
                                 compact=True, tooltip="Hide sidebar · " + binding_tooltip(self.BINDINGS, "runs")
                                 + " · " + binding_tooltip(self.BINDINGS, "conversations"))
                yield self._sidebar.review
                yield ConversationTabs(id="conversation-tabs")
                yield AIPanel(
                    self.session, self._ai_target,
                    self._return_from_ai, reveal=self._reveal_ai_chat, id="workspace-ai",
                )
                if self._dbt_ext is not None:
                    yield _dbt_sym("RunsPanel")(self, id="runs-panel")
        yield Static("", id="run-key-hint", markup=False)
        yield Static("", id="compact-dbt-target", markup=False)
        yield Static("", id="native-destination", markup=False)
        with Horizontal(id="footer"):
            yield QueryStatus("", id="status", markup=False)
            yield self.git_badge
            with Horizontal(id="query-targets"):
                yield Static("", id="source-version", markup=False)
                yield _WorkspaceSourceSelect(
                    self._source_options(), allow_blank=False, compact=True,
                    value=self.session.active_id, id="source-select", tooltip="Switch source workspace",
                )
        if self._opening is not None:
            yield self._opening

    def on_mount(self) -> None:
        self.screen_change_signal.subscribe(self, self._attach_screen_shift_mouse, immediate=True)
        self.inline_git = InlineGit(self.editor, target=self._inline_git_target,
                                    draft=lambda: self._page_document(self.editor.text), status=self._set_status)
        self.query_one("#schema-tree", Tree).auto_expand = False
        for splitter in self.query(PaneSplitter):
            splitter.set_preferred_size(self.session.pane_sizes[splitter.setting_key])
        self._sync_layout()
        for name, visible in self.session.pane_visibility.items():
            if self.pane_visible(name) != visible:
                self.set_pane(name, visible)
        self._refresh_header()
        self._refresh_tree()
        self.query_one("#history-table", DataTable).add_columns(
            "time", "source", "dialect", "rows", "ms", "document"
        )
        self._refresh_history()
        self._workspace_editor = self.editor
        self._workspace_status = self.query_one("#status", Static)
        page = next((item for item in self.session.workspace["pages"] if item["id"] == self._document_identity), None)
        if page is not None and "dbt_file" in page:
            self._load_page_text(page)
        self._sync_dbt_availability()
        self.editor.move_cursor(tuple(self.session.workspace.get("cursor", [0, 0])))
        self._workspace_ready = True
        self._refresh_cursor_position()
        self.dbt_authoring.request()
        self.ai_panel.target_changed()
        self._set_status("Ready")
        if self.session.memory_error:
            self._set_status(self.session.memory_error)
            self.notify(self.session.memory_error, title="Saved data could not be loaded", severity="error", timeout=15)
        if self.session.credential_warning:
            self._set_status(self.session.credential_warning)
            self.notify(self.session.credential_warning, title="Credential storage", severity="warning", timeout=15)
        if self.session.metadata_cache_warning:
            self.notify(self.session.metadata_cache_warning, title="Metadata cache", severity="warning", timeout=15)
        self._focus_editor()
        self._queue_workspace_save()
        self._flush_workspace()
        self._refresh_pages()
        if self._opening is not None:
            self.call_after_refresh(self.set_timer, PugSplash.DURATION, self._dismiss_opening)
        elif self._guide_on_startup:
            self._restore_startup_view()
        else:
            self.call_after_refresh(self._restore_startup_view)
        self.set_interval(1, self._check_dbt_compile_view)
        if self._startup_updates and self.session.update_mode != "off":
            self._update_check_task = asyncio.create_task(self._probe_startup_update())

    async def _probe_startup_update(self) -> None:
        from datapug.update_check import available_update

        ticket = await available_update()
        mode = self.session.update_mode
        if not ticket or mode == "off" or self._closing or self.return_code is not None:
            return
        self._update_ticket = ticket
        message = ("The update is scheduled for when you quit." if mode == "auto"
                   else "Close DataPug and run `datapug upgrade` to install it.")
        self.notify(message, title="DataPug update available", timeout=12)

    def update_on_exit(self) -> str | None:
        if (self._update_ticket and self.return_code == 0 and not self._autosave_error
                and not self.session.workspace_error and self.session.auto_update_authorized()):
            return self._update_ticket
        return None

    def _dismiss_opening(self) -> None:
        if self._opening is not None:
            self._opening.remove()
            self._opening = None
            self._restore_startup_view()

    def _restore_startup_view(self) -> None:
        """Restore the selected local draft, then reconnect only its saved target."""
        if self._closing or self._startup_connection_started:
            return
        self._startup_connection_started = True
        if self.session.workspace.get("active_view") == "function":
            self._open_fn(reveal_list=False)
        if self._guide_on_startup:
            self.action_setup_guide(welcome=self._welcome_on_startup)
            return  # Explicit setup must not reconnect a saved target behind the guide.
        # The opening consumes its dismissal gesture. Never put an actionable
        # review dialog over it, or start reconnect inside that dialog.
        if self._review_check_pending:
            self.call_after_refresh(self._check_workspace_review)
        source_id = self.session.active_id
        if self.session.source_connected(source_id) or self.session.saved_source_profile(source_id) is None:
            return

        def connected(source: DataSource | None) -> None:
            self._source_added(source, activate=False)
            if source is not None:
                self._set_status(f"{source.id} connected · nothing executed")

        self.reconnect_source(source_id, connected, prompt_for_credentials=False)

    async def on_unmount(self) -> None:
        self._closing = True
        if self._update_check_task is not None:
            self._update_check_task.cancel()
            await asyncio.gather(self._update_check_task, return_exceptions=True)
        self._running_query = None
        self._query_runner.close()
        if (task := self._dbt_query_task) is not None:
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.runs.close()
        for palette in self.query(CommandPalette):
            palette.close()
        self._cancel_connection()
        self.session.clear_value_cache()
        await self.ai_chats.shutdown_async()
        self.diff_controller.cleanup()
        self._flush_workspace()

    def exit(self, *args, **kwargs) -> None:
        """Flush live widget values even if their change messages are still queued."""
        if self._workspace_ready and not self._finish_yaml_edit():
            return
        for palette in self.query(CommandPalette):
            palette.close()
        self._cancel_connection()
        self.session.clear_value_cache()
        if self._workspace_ready:
            self.function_editor.flush_draft()
        self._flush_workspace()
        self.ai_chats.shutdown()
        self.diff_controller.cleanup()
        super().exit(*args, **kwargs)

    def save_workspace(self, **changes) -> bool:
        """Report autosave failures without discarding the in-memory document."""
        try:
            self.session.save_workspace(**changes)
        except ValueError as exc:
            self._report_workspace_save(str(exc))
            return False
        self._report_workspace_save("")
        if self._workspace_ready and not self._closing:
            self._refresh_pages()
        return True

    def _report_workspace_save(self, message: str) -> None:
        if message and not self._closing and self._workspace_status is not None and self._workspace_status.is_mounted:
            self._workspace_status.update(message)
            if message != self._autosave_error:
                self.notify(message, title="Workspace could not be saved", severity="error", timeout=15)
        elif not message and not self._closing and (notice := self.session.take_workspace_notice()):
            if self._dbt_file:
                workspace = self.session.workspace
                current = self._active_page()
                recovered = next((page for page in workspace["pages"] if page["id"] == workspace["document_id"]), {})
                if (current and current.get("dbt_file", {}).get("path") != self._dbt_file["path"]
                        and recovered.get("id") != self._document_identity
                        and recovered.get("source") == self._workspace_key and "dbt_file" not in recovered):
                    # The durable move or deletion won. Keep typing in the unlinked recovery.
                    if self._document_identity in self._open_pages:
                        self._open_pages.remove(self._document_identity)
                    self._document_identity = recovered["id"]
                    self._remember_open_page(recovered["id"])
                    self._dbt_file = self._dbt_load_baseline = None
                    self._capture_workspace()
                    self._sync_dbt_controls()
                    self.ai_panel.target_changed()
            self.notify(notice, title="Concurrent workspace edits", severity="warning", timeout=15)
        self._autosave_error = message

    def _capture_workspace(self) -> None:
        if self._workspace_editor is not None:
            self._workspace_snapshot = {
                "document": self._page_document(self._workspace_editor.text) if self._document_identity else None,
                "document_id": self._document_identity,
                "open_pages": self._open_pages,
                "cursor": list(self._workspace_editor.cursor_location),
                "source": self._workspace_key,
                "dialect": self.session.dialect,
                "dbt_file": self._dbt_file,
            }

    def _queue_workspace_save(self) -> None:
        """Save after an idle interval, using one timer across a burst of edits."""
        if not self._workspace_ready or self._closing or not self.is_running:
            return
        self._workspace_edited = monotonic()
        if self._workspace_timer is None:
            self._workspace_timer = self.set_timer(
                self._WORKSPACE_SAVE_INTERVAL, self._save_idle_workspace)

    def _save_idle_workspace(self) -> None:
        self._workspace_timer = None
        if self._closing or not self.is_mounted:
            return
        remaining = self._WORKSPACE_SAVE_INTERVAL - (monotonic() - self._workspace_edited)
        if remaining > 0:
            self._workspace_timer = self.set_timer(max(0.01, remaining), self._save_idle_workspace)
        else:
            self._flush_workspace(background=True)

    def _flush_workspace(self, *, background: bool = False) -> None:
        if self._workspace_timer is not None:
            self._workspace_timer.stop()
            self._workspace_timer = None
        self._capture_workspace()
        command_palette_open = False
        if background:
            try:
                palette = self.palette
                command_palette_open = bool(
                    palette.view and palette.view.phase == "command" and palette.suggestions_visible
                )
            except NoMatches:
                return  # Exit already flushed the workspace before widgets unmounted.
        if (self.session.dbt_enabled and self._dbt_file
                and self._workspace_snapshot["document"] != self._dbt_autosave_text
                # A command is transient editor input. Keep the workspace draft,
                # but don't publish a half-entered command to the project file.
                and not command_palette_open):
            self._save_active_dbt_file(self._workspace_snapshot["document"])
            self._capture_workspace()
        if self._workspace_snapshot:
            page_details = None
            try:
                details = self.query_one("#page-details", PageDetails)
                if details.page_id == self._document_identity:
                    page_details = details.values()
            except NoMatches:
                pass  # Exit already flushed the fields before widgets unmounted.
            # The automatic startup scratch is a close destination only once used.
            if self._document_identity and (self._workspace_snapshot["document"]
                                            or page_details and any(page_details.values())):
                self._remember_open_page(self._document_identity)
            if not background:
                self.save_workspace(page_details=page_details, **self._workspace_snapshot)
                return
            self.session.stage_workspace(page_details=page_details, **self._workspace_snapshot)
            self._refresh_pages()
            self._workspace_write_pending = True
            if not self._workspace_writer_running:
                self._workspace_writer_running = True
                self.run_worker(self._write_idle_workspace, group="workspace-autosave", exit_on_error=False)

    async def _write_idle_workspace(self) -> None:
        try:
            while self._workspace_write_pending and not self._closing:
                self._workspace_write_pending = False
                pages = self.session.workspace["pages"]
                try:
                    await asyncio.to_thread(self.session.flush_workspace)
                except ValueError:
                    pass  # The session retains both the draft and the save error.
                self._report_workspace_save(self.session.workspace_error)
                if not self._closing and self.session.workspace["pages"] is not pages:
                    self._refresh_pages()  # A concurrent save may have contributed another draft.
        finally:
            self._workspace_writer_running = False

    def _prepare_workspace_switch(self) -> None:
        """Capture outgoing widgets before their source or stable identities change."""
        self._cancel_repo_format_timer()
        self.dreams.revoke()
        for palette in self.query(CommandPalette):
            palette.close()
        self._workspace_outputs[self._workspace_key] = (
            self._main_outcome, self.query_one("#sql-text", TextArea).text, self.pane_visible("results"))
        self.function_editor.flush_draft()
        self.ai_panel._flush_chat()
        self._flush_workspace()

    def _load_source_workspace(self, page: dict | None = None) -> None:
        """Restore this source's last page and function draft without executing."""
        leaving_graph = self.lineage.visible and self.query_one("#editor-slot").has_focus_within
        self.query_one(FindBar).close(restore_focus=False)
        if self._workspace_key != self.session.source_key():
            self._remove_plan_tab()
        self._workspace_key = self.session.source_key()
        if self._running_query is not None:
            self._refresh_query_feedback()
        self._open_pages = self.session.open_page_ids()
        with self.prevent(Select.Changed):
            self.query_one("#source-select", Select).set_options(self._source_options())
        state = self.session.workspace["source_workspaces"].get(self._workspace_key, {})
        if page is not None:
            self._remember_open_page(page["id"])
        else:
            pages = {item["id"]: item for item in self.session.workspace["pages"] if item["source"] == self._workspace_key}
            page = pages.get(state.get("document_id"))
            if page is None and self._open_pages:
                page = pages.get(self._open_pages[-1])
        if page is None and "open_pages" not in state:
            page = {"id": str(uuid4()), "document": "", "cursor": [0, 0],
                    "dialect": self.session.dialect}
        self._load_page_text(page)
        draft = state.get("function_draft")
        self._function_started = draft is not None
        self.function_editor.restore_workspace(draft)
        self.function_mode = state.get("active_view") == "function"
        self.palette.close()
        self._sync_source_select()
        self._refresh_header()
        self._refresh_tree()
        self._sync_dbt_availability()
        self._refresh_history()
        outcome, sql, result_visible = self._workspace_outputs.pop(
            self._workspace_key, (None, "", self.session.pane_visibility["results"]))
        self._render_results(outcome)
        if self.pane_visible("results") != result_visible:
            self.set_pane("results", result_visible)
        self._set_sql(sql)
        self._sync_data_tabs()
        self._sync_layout()
        if leaving_graph and not self.lineage.visible and not self._modal_open():
            self._focus_editor()
        self.ai_panel.target_changed()
        self._capture_workspace()
        self.save_workspace(function_draft=draft,
                            active_view="function" if self.function_mode else "workspace",
                            **self._workspace_snapshot)

    def _refresh_pages(self) -> None:
        # Textual stops the app before pruning widgets, but draft timers and
        # unmount handlers can still save while only part of the header exists.
        if not self.is_running or not self._workspace_ready:
            return
        listing = self.query_one("#pages-list", OptionList)
        self.query_one("#page-details", PageDetails).sync()
        search = self.query_one("#page-search", Input).value.casefold().strip()
        pages = [page for page in self.session.workspace["pages"] if page["source"] == self._workspace_key]
        query = self._workspace_query
        self.workspace_layout.sync_tab_alignment()
        self.query_one(PinnedPageTabs).sync(pages, self._document_identity,
                                            open_pages=self._open_pages,
                                            running=(query.page, query.started) if query else None)
        split = self.query_one(RunSplitButton)
        started = query.started if query and query.page == self._document_identity else None
        split.sql.set_activity(started if split.sql.display else None)
        split.main.set_activity(started if not split.sql.display else None)
        active = next((page for page in pages if page["id"] == self._document_identity), {})
        tab = self.query_one("#active-page-tab")
        heading = self.query_one("#page-title", Static)
        heading.display = tab.display and self._dbt_file is None
        if heading.display:
            label = Content(" ".join(page_title(active).split()) if active else "Untitled query")
            heading.update(label)
            heading.tooltip = label
        if search:
            pages = [page for page in pages if any(search in text.casefold() for text in (
                page["title"], page.get("description", ""), page["document"], page.get("dbt_file", {}).get("path", "")))]
        rows = tuple(
            (page["id"], page_title(page), page["source"],
             page["dbt_file"]["path"] if page.get("dbt_file") else "")
            for page in pages
        )
        # Keep each page in one row, without wrapping the next page off screen.
        # A hidden tab has no layout of its own: build with a floor and rebuild
        # for real when the tab activates (`_explorer_tab_changed`).
        width = max(8, listing.content_size.width - listing.styles.gutter.width
                    - listing.styles.scrollbar_size_vertical)
        state = (width, self._document_identity, rows)
        if state == self._page_rows:
            return
        active_changed = not self._page_rows or self._page_rows[1] != self._document_identity
        self._page_rows = state
        highlighted = listing.highlighted
        highlighted_id = (listing.get_option_at_index(highlighted).id
                          if highlighted is not None and listing.option_count else None)
        listing.clear_options()
        names = [Path(page_title(page)).name if page.get("dbt_file") else page_title(page) for page in pages]
        counts = Counter(names)
        for page, name in zip(pages, names):
            link = page.get("dbt_file")
            if link and counts[name] > 1:
                name += f" · {Path(link['path']).parent}"
            marker = "• " if page["id"] == self._document_identity else "  "
            row = Text(marker + " ".join(name.split()))
            row.truncate(width, overflow="ellipsis")
            listing.add_option(Option(row, id=page["id"]))
        if active_changed and any(page["id"] == self._document_identity for page in pages):
            listing.highlighted = listing.get_option_index(self._document_identity)
        elif highlighted_id is not None and any(page["id"] == highlighted_id for page in pages):
            listing.highlighted = listing.get_option_index(highlighted_id)
        elif pages:
            listing.highlighted = min(highlighted or 0, len(pages) - 1)
        self.query_one("#pages-hint", Static).update(
            "No matching pages" if not pages and search else
            "Enter open · Delete remove")

    @on(Input.Changed, "#page-search")
    def _search_pages(self) -> None:
        if self._workspace_ready:
            self._refresh_pages()

    @on(Button.Pressed, ".pinned-page")
    def _open_pinned_page(self, event: Button.Pressed) -> None:
        if event.button.name is not None:
            self.open_page(event.button.name)

    @on(Button.Pressed, ".pinned-page-close")
    def _close_pinned_page(self, event: Button.Pressed) -> None:
        page_id = event.button.name
        if page_id and page_id != self._document_identity and not self.function_mode and not self._modal_open():
            self._dismiss_document_tab(page_id)

    def action_cycle_pinned(self, direction: int) -> None:
        open_set = set(self._open_pages)
        if self._document_identity:
            open_set.add(self._document_identity)
        query = self._workspace_query
        if query is not None:
            open_set.add(query.page)
        ids = [page["id"] for page in self.session.workspace["pages"]
               if page["source"] == self._workspace_key and page["id"] in open_set]
        if ids:
            current = ids.index(self._document_identity) if self._document_identity in ids else (-1 if direction > 0 else 0)
            self.open_page(ids[(current + direction) % len(ids)])

    def _document_page_ai(self) -> None:
        self.query_one("#page-details", PageDetails).generate_background()

    def _toggle_page_details(self) -> None:
        if self.session.dbt_enabled and self._dbt_file:
            self._open_dbt_properties()
            return
        details = self.query_one("#page-details", PageDetails)
        details.display = not details.display
        if details.display:
            details.query_one("#page-name", Input).focus()
        else:
            self._focus_editor()

    def action_copy_page_to_ws(self) -> None:
        if self._modal_open() or self.function_mode or self.editor.file_format != "sql" or self.editor.read_only:
            return
        targets = self.session.page_copy_targets()
        if not targets:
            self._set_status("No other configured workspace. Add a data source to copy this page.")
            return
        origin = (self._workspace_key, self._document_identity)
        draft = {**self.query_one(PageDetails).values(), "document": self.editor.text,
                 "cursor": list(self.editor.cursor_location)}
        if self._dbt_file and not draft["title"]:
            draft["title"] = self._dbt_file["path"]

        def copy_to(key: str | None) -> None:
            if key is None:
                return
            target = self.session.page_copy_targets().get(key)
            if target is None or origin != (self._workspace_key, self._document_identity):
                self._set_status("The page or destination changed. Choose Copy Page To WS again.")
                return
            label, dialect = target
            # A copy is an independent query draft, never a link back to a dbt file or its compiled views.
            page = {**draft, "id": str(uuid4()), "source": key, "dialect": dialect}
            if self.save_workspace(pages=[*self.session.workspace["pages"], page]):
                self._set_status(f"Copied page to {label} · open Pages in that workspace")

        self.push_screen(CopyPageScreen([(label, key) for key, (label, _) in targets.items()]), copy_to)

    @on(Button.Pressed, "#tab-new, #toolbar-new-query")
    def action_new_query(self) -> None:
        """Open a blank query without discarding query, function or chat drafts."""
        if self._modal_open() or self._navigation_busy("New query page") or not self._finish_yaml_edit():
            return
        if self.function_mode:
            self.action_workspace()
        self.ai_panel._flush_chat()
        self._flush_workspace()
        self._load_document("")

    @on(Button.Pressed, "#page-more")
    def _page_menu(self, event: Button.Pressed) -> None:
        listing = self.query_one("#pages-list", OptionList)
        selected = listing.highlighted_option
        current = self._document_identity
        workspace = self._workspace_key
        options = [Option("Duplicate current query", id="duplicate",
                          disabled=not current or self.editor.file_format != "sql" or self.function_mode),
                   Option("Copy current query to workspace…", id="copy",
                          disabled=not current or self.editor.file_format != "sql" or self.editor.read_only or self.function_mode),
                   Option("Remove highlighted page", id="remove", disabled=selected is None)]
        if current and not self._dbt_file and not self.function_mode:
            options.insert(2, Option("Document current query with AI", id="document",
                                     disabled=self.query_one("#page-details-generate").disabled))

        def choose(action: str | None) -> None:
            if current != self._document_identity or workspace != self._workspace_key:
                return
            if action == "duplicate":
                self._duplicate_page()
            elif action == "copy":
                self.action_copy_page_to_ws()
            elif action == "document" and not self._dbt_file and not self.query_one("#page-details-generate").disabled:
                self._document_page_ai()
            elif action == "remove" and selected and selected.id and listing.highlighted_option is selected:
                self.delete_page(selected.id)
                listing.focus()

        self.push_screen(QueryActions(options, event.button, title="Pages"), choose)

    def _duplicate_page(self) -> None:
        if not self._document_identity or self.editor.file_format != "sql":
            return
        if self._navigation_busy("Duplicate query page"):
            return
        self._flush_workspace()
        self._load_document(self.editor.text)

    @on(OptionList.OptionSelected, "#pages-list")
    def _page_selected(self, event: OptionList.OptionSelected) -> None:
        self.open_page(str(event.option_id or ""))

    @on(DeleteOptionList.DeleteRequested, "#pages-list")
    def _delete_page_requested(self, event: DeleteOptionList.DeleteRequested) -> None:
        event.stop()
        self.delete_page(event.option_id)

    def delete_page(self, page_id: str) -> None:
        pages = self.session.workspace["pages"]
        index = next((index for index, page in enumerate(pages)
                      if page["id"] == page_id and page["source"] == self._workspace_key), None)
        if index is None:
            return
        active = page_id == self._document_identity
        query = self._workspace_query
        if (active or (query and query.page == page_id)) and self._navigation_busy("Delete query page"):
            return
        if active and not self._finish_yaml_edit():
            return
        self._flush_workspace()
        pages = self.session.workspace["pages"]
        remaining = [page for page in pages if page["id"] != page_id]
        for panel in self.ai_chats.panels():
            panel._flush_chat()
        self._close_page_tab(page_id)
        if not self._document_identity and self.lineage.graph_edit:
            self.lineage.graph_edit = False
            self.lineage.graph_edit_key = ""
        self._capture_workspace()
        saved = self.save_workspace(
            pages=remaining,
            **self._workspace_snapshot,
        )
        self._refresh_pages()
        if saved:
            self._set_status("Page removed from Pages · no project files deleted")
        else:
            self._set_status("Query page removed from this session, but deletion was not saved. " + self._autosave_error)

    def open_page(self, page_id: str) -> None:
        if not page_id or self._closing or self._workspace_key != self.session.source_key():
            return
        # Native SQL captures its input before dispatch. Browsing existing pages on
        # that connection doesn't release its lane or retarget the submitted SQL.
        browsing = self._workspace_query is not None and self._query_runner.running
        if not browsing and self._navigation_busy("Open query page"):
            return
        if page_id == self._document_identity:
            if self.function_mode:
                self.action_workspace()
            else:
                self._focus_editor(full=True)
            return
        page = next((item for item in self.session.workspace["pages"]
                     if item["id"] == page_id and item["source"] == self._workspace_key), None)
        if page is None or not self._finish_yaml_edit():
            return
        self._flush_workspace()
        self._restore_page(page)
        if self.function_mode:
            self.action_workspace()
        else:
            self._focus_editor()
        self._flush_workspace()
        if not self._autosave_error and not browsing:
            if self._dbt_file and not self.session.dbt_enabled:
                self._set_status("Saved file draft · read-only while dbt is disabled")
            else:
                self._set_status("dbt file restored from Pages" if self._dbt_file else "Query page restored · nothing executed")

    def _remember_open_page(self, page_id: str) -> None:
        if self._open_pages and self._open_pages[-1] == page_id:
            return
        if page_id in self._open_pages:
            self._open_pages.remove(page_id)
        self._open_pages.append(page_id)

    def _close_page_tab(self, page_id: str) -> None:
        if page_id in self._open_pages:
            self._open_pages.remove(page_id)
        if page_id != self._document_identity:
            return
        while self._open_pages:
            previous = next((page for page in self.session.workspace["pages"]
                             if page["id"] == self._open_pages[-1] and page["source"] == self._workspace_key), None)
            if previous is not None:
                self._restore_page(previous)
                return
            self._open_pages.pop()  # Another writer removed this page.
        self._restore_page(None)

    def _restore_page(self, page: dict | None, *, keep_lineage: bool = False) -> None:
        """Swap the stable draft and its offline target without running or connecting."""
        self._cancel_repo_format_timer()
        if not keep_lineage:
            self.lineage.deactivate()  # _load_page_text synchronizes the frame with the new target.
        self.query_one(FindBar).close(restore_focus=False)
        for palette in self.query(CommandPalette):
            palette.close()
        if page is not None and page["source"] != self._workspace_key:
            self._cancel_connection()
            self._prepare_workspace_switch()
            self.session.restore_source(page["source"])
            self._load_source_workspace(page)
            return
        if page is not None:
            self._remember_open_page(page["id"])
        self._load_page_text(page)
        self.ai_panel.target_changed()
        if self._dbt_file and self.session.dbt_enabled and self._dbt_file["project_dir"] == self.session.dbt_project_dir:
            self._refresh_repo_formatting(file_path=self._dbt_file["path"])
        else:
            self._sync_repo_formatting_ui()

    def _page_document(self, displayed: str) -> str:
        # TextArea chooses one newline convention. Preserve the exact loaded file
        # when the editor is still at (or has undone back to) that representation.
        baseline = self._dbt_load_baseline
        return baseline[1] if self._dbt_file and baseline and displayed == baseline[0] else displayed

    def _remember_dbt_load(self, document: str) -> None:
        displayed = self.editor.text
        self._dbt_load_baseline = (displayed, document) if displayed != document else None
        self._dbt_autosave_text = document

    def _load_page_text(self, page: dict | None) -> None:
        self._document_identity = page["id"] if page is not None else ""
        self._dbt_file = dict(page["dbt_file"]) if page is not None and "dbt_file" in page else None
        document = page["document"] if page is not None else ""
        if self.session.dbt_enabled and self._dbt_file and self._dbt_file["revision"] == file_revision(document):
            try:
                actual = self._read_dbt_page(self._dbt_file)
            except (DbtError, OSError):
                pass  # Keep the saved draft when the actual file disappeared or is unavailable.
            else:
                document = actual.text
                self._dbt_file["revision"] = actual.revision
                self.dbt_authoring.opened(self._dbt_file["project_dir"], self._dbt_file["path"], document)
        self.editor.load_text(document)
        self._remember_dbt_load(document)
        if page is not None:
            self.editor.move_cursor(tuple(page["cursor"]))
        self._sync_document_frame()
        self._sync_dbt_controls()
        self.palette.page_restored(self.editor)

    @on(TabbedContent.TabActivated, "#explorer-tabs")
    def _explorer_tab_changed(self, event: TabbedContent.TabActivated) -> None:
        if self._closing or not self.screen_stack:
            return
        pane_id = event.pane.id
        if pane_id is None:
            return
        if pane_id == "tab-dbt" and not self.session.dbt_enabled:
            self.query_one(ExplorerTabs).active = "tab-schema"
            return
        if pane_id != "tab-functions":
            self._last_explorer_tab = pane_id
        if self._workspace_ready:
            self.save_workspace(explorer_tab=pane_id.removeprefix("tab-"))
            if pane_id == "tab-pages":
                # Labels built while the tab was hidden used the floor width.
                self.call_after_refresh(self._refresh_pages)
            elif pane_id == "tab-dbt" and self._dbt_ext is not None:
                self._dbt_query_one("DbtExplorer").refresh_project()
            self.dbt_authoring.request()

    def action_toggle_pages(self) -> None:
        """Reveal Pages from another tab; toggle the explorer if already selected."""
        if self._modal_open():
            return
        if self.function_mode:
            self.action_workspace()
        self.palette.close()
        tabs = self.query_one("#explorer-tabs", TabbedContent)
        visible = not (self.pane_visible("schema") and tabs.active == "tab-pages")
        if not self.update_settings(panes={"schema": visible}):
            return
        self.set_pane("schema", visible)
        tabs.active = "tab-pages"
        if visible:
            self.call_after_refresh(self.query_one("#pages-list", OptionList).focus)
        self.save_workspace(explorer_tab="pages")

    # -- widgets ------------------------------------------------------------

    @property
    def editor(self) -> QueryTextArea:
        """The document editor."""
        return self.query_one("#editor", QueryTextArea)

    @property
    def palette(self) -> CommandPalette:
        """The `\\` overlay."""
        return self.query_one("#palette", CommandPalette)

    @property
    def ai_panel(self) -> AIPanel:
        return self.query_one("#workspace-ai", AIPanel)

    def _dbt_query_one(self, name: str) -> Any:
        return self.query_one(_dbt_sym(name))

    @property
    def runs_panel(self) -> Any:
        return self.query_one("#runs-panel", _dbt_sym("RunsPanel"))

    @property
    def function_editor(self) -> FnEditor:
        return self.query_one("#function-editor", FnEditor)

    def active_sql_editor(self) -> QueryTextArea:
        return self.function_editor.query_one("#fn-body", QueryTextArea) if self.function_mode else self.editor

    def _focus_editor(self, *, full: bool = False) -> None:
        # Explicit document navigation also leaves split and floating editors.
        # Returning focus within a graph editor (e.g. after Find) must not.
        if self.lineage.visible and (full or not self.lineage.editor_visible):
            self.lineage.show_sql()
        self.workspace_layout.show_editor()
        if not self.function_mode and not self._document_identity:
            self.query_one("#tab-new", Button).focus()
        elif self._yaml_form_page is not None and not self.function_mode:
            self.query_one("#yaml-sheet").focus()
        else:
            self.active_sql_editor().focus()

    def action_find_sql(self) -> None:
        if isinstance(self.focused, ResultsTable):
            self.focused.action_find_buffer()
            return
        self._open_find(from_toolbar=False)

    @on(Button.Pressed, "#open-find")
    def _find_query_clicked(self) -> None:
        self._open_find(from_toolbar=True)

    def _open_find(self, *, from_toolbar: bool) -> None:
        editor = self.active_sql_editor()
        if editor.parent is not None:
            editor.parent.query_one(CommandPalette).close()
        trigger = (
            (lambda q, r, rx, cs: self.action_project_search(initial_query=q, initial_replacement=r,
                                                             regex=rx, case_sensitive=cs))
            if self.session.dbt_enabled and self._dbt_home and not self.function_mode
            else None
        )
        self.query_one(FindBar).open(editor, from_toolbar=from_toolbar, on_project_search=trigger)

    def action_project_search(
        self,
        *,
        initial_query: str = "",
        initial_replacement: str = "",
        regex: bool = False,
        case_sensitive: bool = True,
    ) -> None:
        """Open Project-Wide Search & Reviewed Cross-File Replace."""
        if not self.session.dbt_enabled or not self._dbt_home or self.function_mode or self._modal_open():
            if not self.session.dbt_enabled or not self._dbt_home:
                self._set_status("Open a dbt project to search across files.")
            return
        if not self._finish_yaml_edit():
            return
        home, workspace, source = self._dbt_home, self._workspace_key, self.session.source

        def done(result) -> None:
            if (not isinstance(result, tuple) or not result or self.session.source is not source
                    or workspace != self._workspace_key or home != self._dbt_home):
                return
            if result[0] == "open" and len(result) == 3:
                _, path, row = result
                self.open_dbt_file(home, path, row=row)

        self.push_screen(
            _dbt_sym("ProjectSearchScreen")(
                self,
                home,
                initial_query=initial_query,
                initial_replacement=initial_replacement,
                regex=regex,
                case_sensitive=case_sensitive,
            ),
            done,
        )

    def _is_dbt_formatting_context(self) -> bool:
        if not self.session.dbt_enabled or self.function_mode:
            return False
        home = self.session.dbt_project_dir
        if not home:
            return False
        if self._dbt_file and self._dbt_file["project_dir"] == home:
            return True
        return self._workspace_key.startswith("dbt:")

    def _active_dbt_sql_path(self) -> tuple[str, str] | None:
        if not self.session.dbt_enabled or self.function_mode:
            return None
        home = self.session.dbt_project_dir
        link = self._dbt_file
        if (not home or not link or link["project_dir"] != home
                or self.editor.file_format != "sql" or self.editor.read_only
                or getattr(self.editor, "diff_lock_reason", "")
                or self._dbt_preview_key() is not None):
            return None
        return home, link["path"]

    def _active_repo_format_config(self) -> RepoFormatConfig | None:
        if not self._is_dbt_formatting_context():
            return None
        path = self._dbt_file["path"] if (self._dbt_file and self._dbt_file["project_dir"] == self.session.dbt_project_dir) else ""
        return self.session.cached_repo_formatting(file_path=path)

    def _cli_autosave_active(self) -> bool:
        if self._active_dbt_sql_path() is None or not self.session.repo_format_on_autosave:
            return False
        cfg = self._active_repo_format_config()
        return (cfg is not None and cfg.idle_autosave_eligible
                and self.session.is_formatter_trusted(cfg.trust_fingerprint))

    def _editor_formatting_profile(self, dialect: str) -> FormattingProfile:
        dbt_ctx = self._is_dbt_formatting_context()
        path = self._dbt_file["path"] if (dbt_ctx and self._dbt_file) else ""
        profile = self.session.effective_formatting_profile(dialect, dbt_context=dbt_ctx, file_path=path)
        if self._cli_autosave_active() and profile.format_as_you_type:
            # Avoid built-in format-as-you-type clashing with trusted idle CLI formatting.
            return replace(profile, format_as_you_type=False)
        return profile

    def _completion_style(self) -> CompletionStyle:
        dbt_ctx = self._is_dbt_formatting_context()
        path = self._dbt_file["path"] if (dbt_ctx and self._dbt_file) else ""
        return self.session.completion_style(self.editor.dialect, dbt_context=dbt_ctx, file_path=path)

    def _repo_style_note(self) -> str:
        if not self._is_dbt_formatting_context():
            return ""
        path = self._dbt_file["path"] if self._dbt_file else ""
        return self.session.repo_style_note(file_path=path)

    def _sync_repo_formatting_ui(self) -> None:
        if not self.is_mounted or self._closing:
            return
        base_tip = binding_tooltip(self.BINDINGS, "format_sql")
        cfg = self._active_repo_format_config()
        if cfg is not None and cfg.is_repo_managed:
            if cfg.executable is not None and self.session.is_formatter_trusted(cfg.trust_fingerprint):
                extra = f"{cfg.summary} · CLI active"
            elif cfg.executable is not None:
                extra = f"{cfg.summary} · click or Ctrl+S to trust CLI"
            else:
                extra = f"DataPug matching {cfg.summary}"
            tip = f"{base_tip} · {extra}"
        else:
            tip = f"{base_tip} · Selection or whole draft"
        try:
            self.query_one("#format-query", Button).tooltip = tip
        except NoMatches:
            pass

    def _cancel_repo_format_timer(self) -> None:
        self._repo_format_seq += 1
        if self._repo_format_timer is not None:
            self._repo_format_timer.stop()
            self._repo_format_timer = None

    def _refresh_repo_formatting(self, *, file_path: str = "", announce: bool = False) -> None:
        if not self.is_mounted or self._closing:
            return
        if not self.session.dbt_enabled or not self.session.dbt_project_dir:
            self._repo_format_scan_pending = None
            self._cancel_repo_format_timer()
            self._sync_repo_formatting_ui()
            return
        prev = self._repo_format_scan_pending
        merged_path = file_path or (prev[0] if prev is not None else "")
        merged_announce = announce or (prev[1] if prev is not None else False)
        self._repo_format_scan_pending = (merged_path, merged_announce)
        if not self._repo_format_scan_busy:
            self._repo_format_scan_busy = True
            self.run_worker(self._repo_format_scan_loop, group="repo-formatting", exit_on_error=False)

    async def _repo_format_scan_loop(self) -> None:
        try:
            while self._repo_format_scan_pending is not None and not self._closing and self.is_mounted:
                file_path, announce = self._repo_format_scan_pending
                self._repo_format_scan_pending = None
                if not self.session.dbt_enabled or not self.session.dbt_project_dir:
                    self._sync_repo_formatting_ui()
                    continue
                workspace = self._workspace_key
                home = self.session.dbt_project_dir
                target_path = file_path or (
                    self._dbt_file["path"] if self._dbt_file and self._dbt_file["project_dir"] == home else ""
                )
                repo_root = self._enclosing_git_root(home)
                cfg = await asyncio.to_thread(
                    self.session.refresh_repo_formatting,
                    home,
                    file_path=target_path,
                    repo_root=repo_root,
                    source_key=workspace,
                )
                if (self._closing or not self.is_mounted or self._workspace_key != workspace
                        or not self.session.dbt_enabled or self.session.dbt_project_dir != home):
                    continue
                self._sync_repo_formatting_ui()
                if announce and cfg is not None and cfg.is_repo_managed:
                    if cfg.executable is not None and self.session.is_formatter_trusted(cfg.trust_fingerprint):
                        suffix = "CLI active" if cfg.idle_autosave_eligible else "CLI trusted (Ctrl+Shift+F / Ctrl+S)"
                    elif cfg.executable is not None:
                        suffix = "editor style matched · Ctrl+Shift+F or Ctrl+S to trust CLI"
                    else:
                        suffix = "CLI not found · editor style matched"
                    self._set_status(f"Repo formatter: {cfg.summary} · {suffix}")
        finally:
            self._repo_format_scan_busy = False

    def _schedule_repo_autosave_format(self) -> None:
        self._cancel_repo_format_timer()
        editor = self.editor
        if (editor.draft_revision == editor.undo_revision
                or editor.user_edit_serial <= editor.programmatic_edit_serial
                or not self._cli_autosave_active()):
            return
        sig = (self._workspace_key, self._document_identity, file_revision(editor.text))
        if sig == self._last_cli_formatted:
            return
        seq = self._repo_format_seq
        self._repo_format_timer = self.set_timer(
            self._REPO_FORMAT_IDLE_DELAY,
            lambda: self._fire_repo_autosave_format(seq),
        )

    def _fire_repo_autosave_format(self, seq: int) -> None:
        if seq != self._repo_format_seq:
            return
        self._repo_format_timer = None
        if (self._closing or not self.is_mounted or self._modal_open()
                or not self.editor.selection.is_empty or self.palette.suggestions_visible):
            return
        target = self._active_dbt_sql_path()
        if target is None or not self._cli_autosave_active():
            return
        cfg = self._active_repo_format_config()
        if cfg is None or not cfg.idle_autosave_eligible:
            return
        self._run_cli_format(target[0], target[1], save_after=True, silent=True)

    @staticmethod
    def _apply_formatted_buffer(editor: TextArea, formatted: str) -> bool:
        before = editor.text
        if formatted == before:
            return False
        doc = editor.document
        assert isinstance(doc, Document)
        old_row, old_col = editor.cursor_location
        old_scroll = editor.scroll_offset
        prefix = 0
        limit = min(len(before), len(formatted))
        while prefix < limit and before[prefix] == formatted[prefix]:
            prefix += 1
        suffix = 0
        rem = limit - prefix
        while suffix < rem and before[len(before) - 1 - suffix] == formatted[len(formatted) - 1 - suffix]:
            suffix += 1
        start = doc.get_location_from_index(prefix)
        end = doc.get_location_from_index(len(before) - suffix)
        replacement = formatted[prefix:len(formatted) - suffix]
        editor.history.checkpoint()
        editor.replace(replacement, start, end, maintain_selection_offset=False)
        new_row = min(old_row, max(0, doc.line_count - 1))
        new_col = min(old_col, len(doc.get_line(new_row)))
        editor.move_cursor((new_row, new_col))
        editor.scroll_to(old_scroll.x, old_scroll.y, animate=False)
        editor.history.checkpoint()
        return True

    def _format_builtin(self, editor: QueryTextArea, *, label_override: str = "") -> bool:
        profile = self._editor_formatting_profile(editor.dialect)
        changed = format_editor(editor, editor.dialect, profile, dbt_template=editor.dbt_template, strict=True)
        if changed:
            cfg = self._active_repo_format_config()
            if label_override:
                self._set_status(label_override)
            elif cfg is not None and cfg.is_repo_managed:
                self._set_status(f"SQL formatted (matching {PROJECT_TOOLS.get(cfg.tool, cfg.tool)}) · undo to restore")
            else:
                self._set_status("SQL formatted · undo to restore")
        else:
            self._set_status("No formatting changes")
        return changed

    def _prompt_formatter_trust(self, config: RepoFormatConfig, home: str, path: str,
                                *, save_after: bool, fallback_builtin: bool) -> None:
        if self._dbt_ext is None:
            return
        RepoFormatterTrustScreen = _dbt_sym("RepoFormatterTrustScreen")

        workspace = self._workspace_key
        page = self._document_identity

        def _done(choice: str | None) -> None:
            if (self._closing or not self.is_mounted or self._workspace_key != workspace
                    or self._document_identity != page):
                return
            if choice == "workspace":
                try:
                    self.session.trust_formatter(config.trust_fingerprint, workspace)
                except ValueError as exc:
                    self._set_status(str(exc))
                    return
                self._sync_repo_formatting_ui()
                self._run_cli_format(home, path, save_after=save_after, silent=False)
            elif choice == "once":
                self._run_cli_format(home, path, save_after=save_after, silent=False,
                                     approved_once_fp=config.trust_fingerprint)
            elif choice == "builtin":
                if config.trust_fingerprint:
                    self._declined_formatter_fps.add(config.trust_fingerprint)
                if fallback_builtin:
                    try:
                        self._format_builtin(self.editor)
                    except ValueError as exc:
                        self._set_status(str(exc) or "Could not format SQL.")
                else:
                    self._set_status(f"Saved {path} · using matched built-in style")
                self.editor.focus()

        self.push_screen(RepoFormatterTrustScreen(config, allow_builtin=True), _done)

    def _run_cli_format(self, home: str, path: str, *, save_after: bool, silent: bool,
                        approved_once_fp: str = "", fallback_builtin: bool = False) -> None:
        self._cancel_repo_format_timer()
        workspace = self._workspace_key
        source = self.session.source
        page = self._document_identity
        editor = self.editor
        revision = editor.draft_revision
        captured_text = editor.text
        captured_authored = self._page_document(captured_text)
        dialect = editor.dialect
        repo_root = self._enclosing_git_root(home)

        def _still_current() -> bool:
            return (
                not self._closing
                and self.is_mounted
                and self._workspace_key == workspace
                and self.session.source is source
                and self._document_identity == page
                and not self.function_mode
                and self._dbt_file is not None
                and self._dbt_file["project_dir"] == home
                and self._dbt_file["path"] == path
                and not editor.read_only
                and not getattr(editor, "diff_lock_reason", "")
                and editor.draft_revision == revision
                and editor.text == captured_text
            )

        async def _worker() -> None:
            fresh = await asyncio.to_thread(
                self.session.refresh_repo_formatting,
                home,
                file_path=path,
                repo_root=repo_root,
                source_key=workspace,
            )
            if not _still_current():
                return
            self._sync_repo_formatting_ui()
            if fresh is None or not fresh.is_repo_managed or fresh.executable is None:
                if not silent:
                    if fallback_builtin:
                        try:
                            self._format_builtin(editor)
                        except ValueError as exc:
                            self._set_status(str(exc) or "Could not format SQL.")
                    elif save_after:
                        self._set_status(f"Saved {path}")
                return
            fp = fresh.trust_fingerprint
            trusted = self.session.is_formatter_trusted(fp, workspace) or (bool(approved_once_fp) and fp == approved_once_fp)
            if not trusted:
                if not silent:
                    self._prompt_formatter_trust(fresh, home, path, save_after=save_after, fallback_builtin=fallback_builtin)
                return
            if silent and not fresh.idle_autosave_eligible:
                return
            tool_label = PROJECT_TOOLS.get(fresh.tool, fresh.tool)
            if not silent:
                prefix = f"Saved {path} · " if save_after else ""
                self._set_status(f"{prefix}formatting with {tool_label}…")
            try:
                format_buffer_with_tool = _dbt_sym("format_buffer_with_tool")

                result = await format_buffer_with_tool(
                    home,
                    path,
                    captured_authored,
                    fresh.tool,
                    str(fresh.executable),
                    trusted=True,
                    dialect=dialect,
                    config_root=fresh.root if fresh.root != Path(home) else None,
                )
            except (DbtError, OSError, ValueError) as exc:
                if _still_current() and not silent:
                    prefix = f"Saved {path} · " if save_after else ""
                    self._set_status(f"{prefix}{exc}")
                return
            if not _still_current():
                return
            if result.changed:
                displayed_after = result.text.replace("\r\n", "\n").replace("\r", "\n")
                self._apply_formatted_buffer(editor, displayed_after)
                self._dbt_load_baseline = (editor.text, result.text) if editor.text != result.text else None
                self._last_cli_formatted = (workspace, page, file_revision(editor.text))
                if save_after:
                    if not self._save_active_dbt_file(self._page_document(editor.text)):
                        self._flush_workspace()
                        return
                    self._capture_workspace()
                if self.inline_git:
                    self.inline_git.changed()
                self.diff_controller.sync_editor()
                if silent:
                    self._set_status(f"Autosaved & formatted {path} ({tool_label}) · undo to restore")
                elif save_after:
                    self._set_status(f"Saved & formatted with {tool_label} · undo to restore")
                else:
                    self._set_status(f"Formatted with {tool_label} · undo to restore")
                return
            self._last_cli_formatted = (workspace, page, file_revision(captured_text))
            if silent:
                return
            if result.skipped_reason:
                if fallback_builtin and not save_after:
                    try:
                        self._format_builtin(editor)
                    except ValueError as exc:
                        self._set_status(str(exc) or result.skipped_reason)
                else:
                    prefix = f"Saved {path} · " if save_after else ""
                    self._set_status(f"{prefix}{result.skipped_reason}")
            elif result.note:
                prefix = f"Saved {path} · " if save_after else ""
                self._set_status(f"{prefix}{result.note}")
            else:
                self._set_status(f"Saved {path} · clean ({tool_label})" if save_after else f"No formatting changes ({tool_label})")

        self.run_worker(_worker, group="editor-format", exclusive=True, exit_on_error=False)

    def action_indent_sql(self, dedent: bool = False) -> None:
        editor = self.editor
        self.palette.close()
        adjust_sql_indent(editor, self._editor_formatting_profile(editor.dialect), dedent=dedent)

    def action_save_file(self) -> None:
        if self._modal_open() or not self._workspace_ready:
            return
        if self.function_mode:
            self.function_editor.flush_draft()
            self._set_status("Function draft saved")
            return
        if not self._finish_yaml_edit():
            return
        self._cancel_repo_format_timer()
        self.palette.close()
        # Ctrl+S is independent of the idle timer's last *attempted* text.
        saved = True
        if self._dbt_file and self.session.dbt_enabled:
            if self.editor.diff_lock_reason:
                self._set_status(self.editor.diff_lock_reason)
                return
            saved = self._save_active_dbt_file(self._page_document(self.editor.text), explicit=True)
        self._flush_workspace()
        if not saved or self._autosave_error:
            return
        target = self._active_dbt_sql_path()
        if target is None:
            if self._dbt_file and self.session.dbt_enabled:
                self._set_status(f"Saved {self._dbt_file['path']}")
            else:
                self._set_status("Workspace saved")
            return
        home, path = target
        cfg = self._active_repo_format_config()
        if cfg is None:
            # First save before initial background scan finished: let worker scan & decide.
            self._run_cli_format(home, path, save_after=True, silent=False)
            return
        if not cfg.is_repo_managed:
            self._set_status(f"Saved {path}")
            return
        if cfg.executable is None:
            self._set_status(f"Saved {path} · {PROJECT_TOOLS.get(cfg.tool, cfg.tool)} not installed (editor matched repo style)")
            return
        if self.session.is_formatter_trusted(cfg.trust_fingerprint):
            self._run_cli_format(home, path, save_after=True, silent=False)
            return
        if cfg.trust_fingerprint in self._declined_formatter_fps:
            self._set_status(f"Saved {path}")
            return
        self._prompt_formatter_trust(cfg, home, path, save_after=True, fallback_builtin=False)

    @on(Button.Pressed, "#format-query")
    def action_format_sql(self) -> None:
        editor = self.active_sql_editor()
        if editor.file_format != "sql":
            message = "Format SQL is only available for SQL files."
            self._set_status(message)
            self.notify(message, title="Format SQL", severity="warning")
            return
        lock_reason = getattr(editor, "diff_lock_reason", "")
        if editor.read_only or lock_reason:
            message = lock_reason or "Cannot format a read-only editor."
            self._set_status(message)
            self.notify(message, title="Format SQL", severity="warning")
            return
        self.query_one(FindBar).close(restore_focus=False)
        if editor.parent is not None:
            editor.parent.query_one(CommandPalette).close()
        target = self._active_dbt_sql_path() if editor is self.editor else None
        if target is not None and editor.selection.is_empty:
            home, path = target
            cfg = self._active_repo_format_config()
            if cfg is not None and cfg.is_repo_managed and cfg.executable is not None:
                if self.session.is_formatter_trusted(cfg.trust_fingerprint):
                    self._run_cli_format(home, path, save_after=False, silent=False, fallback_builtin=True)
                    editor.focus()
                    return
                if cfg.trust_fingerprint not in self._declined_formatter_fps:
                    self._prompt_formatter_trust(cfg, home, path, save_after=False, fallback_builtin=True)
                    return
        try:
            self._format_builtin(editor)
        except ValueError as exc:
            message = str(exc) or "Could not format SQL."
            self._set_status(message)
            self.notify(message, title="Format SQL", severity="warning", timeout=8)
        editor.focus()

    def _fold_all_clicked(self) -> None:
        self.action_query_sections()
        self.active_sql_editor().focus()

    def action_query_sections(self) -> None:
        self.active_sql_editor().action_toggle_folds()

    def _ai_target(self) -> AITarget:
        if self.function_mode:
            return self.function_editor._ai_target()
        has_page = bool(self._document_identity)
        home = self.session.dbt_project_dir if self.session.dbt_enabled else ""
        link = self._dbt_file if has_page else None
        editable_link = (link if link and home and link["project_dir"] == home
                         and not self.editor.read_only and self._dbt_preview_key() is None else None)
        target_file = (editable_link["project_dir"], editable_link["path"], editable_link["revision"]) if editable_link else None
        unavailable = ""
        if self._workspace_key != self.session.source_key():
            unavailable = "The workspace source changed. Wait for the workspace to finish loading."
        elif self._workspace_key.startswith("dbt:") and self.session.dbt_enabled and not self._destination_resolved:
            unavailable = "Checking the project's dbt target. Try again when it is ready."
        elif has_page and self._dbt_ext is not None and self._yaml_form_page is not None and self._dbt_query_one("YamlForm").dirty:
            unavailable = "Finish or cancel the edited YAML field before using the assistant."
        details = self.query_one(PageDetails)
        title = ""
        if has_page and not editable_link:
            title = (self.query_one("#page-name", Input).value if details.page_id == self._document_identity
                     else self._active_page().get("title", ""))
        document = "" if (unavailable or not has_page) else self._page_document(self.editor.text)
        return AITarget(
            (self.session.source_key(), self._document_identity),
            self.session.active_id, document, dbt_file=target_file,
            page_title=title,
            dbt_home="" if unavailable else home, unavailable=unavailable,
            dbt_settings=self.session.dbt_target_settings(home) if home and not unavailable else None,
        )

    def dbt_model_chat_target(self, folder: str) -> AITarget:
        if self.function_mode:
            return self.function_editor._ai_target()
        home = self.session.dbt_project_dir if self.session.dbt_enabled else ""
        key = self.session.source_key()
        unavailable = ""
        if not home or key != self._workspace_key:
            unavailable = "Open the intended dbt project before sending."
        elif key.startswith("dbt:") and not self._destination_resolved:
            unavailable = "Checking the project's dbt target. Try again when it is ready."
        return AITarget((key, home), self.session.active_id, "", dbt_home=home, model_folder=folder,
                        dbt_settings=self.session.dbt_target_settings(home) if home else None, unavailable=unavailable)

    def _chat_page_current(self, target: AITarget) -> bool:
        """A background turn may read/stage against its unchanged page, never write an editor."""
        if target.model_folder is not None:
            return not target.unavailable and target == self.dbt_model_chat_target(target.model_folder)
        if (target.parameters is not None or target.unavailable or target.source_id != self.session.active_id
                or self._workspace_key != target.identity[0] or self._workspace_key != self.session.source_key()
                or self._document_identity == target.identity[1] and not self.function_mode):
            return False  # The visible editor is always checked live, never against its last autosave.
        return target == self._background_chat_target(target.identity[1])

    def _background_chat_target(self, page_id: str) -> AITarget | None:
        """Reconstruct an inactive request target without opening or changing its page."""
        home = self.session.dbt_project_dir if self.session.dbt_enabled else ""
        page = next((p for p in self.session.workspace["pages"] if p["id"] == page_id
                     and p["source"] == self._workspace_key), None) if page_id else {}
        if page is None:
            return None
        link = page.get("dbt_file")
        return AITarget(
            (self._workspace_key, page_id), self.session.active_id, page.get("document", ""),
            dbt_file=(link["project_dir"], link["path"], link["revision"]) if link else None,
            page_title="" if link else page.get("title", ""), dbt_home=home,
            dbt_settings=self.session.dbt_target_settings(home) if home else None,
        )

    @on(ApplyFileButton.Requested)
    def _apply_inline_file(self, event: ApplyFileButton.Requested) -> None:
        event.stop()
        if isinstance(event.patch, FileDiff):
            self.lineage.accept_shown_file(event.patch)

    @on(UnifiedDiffBar.ActionRequested)
    def _unified_diff_action(self, event: UnifiedDiffBar.ActionRequested) -> None:
        event.stop()
        self.diff_controller.handle_bar_action(event.action)

    @on(QueryTextArea.LockedEditAttempted, "#editor")
    def _locked_edit_attempted(self, event: QueryTextArea.LockedEditAttempted) -> None:
        event.stop()
        self._set_status(event.reason)
        self.notify(event.reason, severity="warning", timeout=4)

    @on(Button.Pressed, "#lineage-diff-close")
    def _lineage_diff_close(self, event: Button.Pressed) -> None:
        event.stop()
        self.lineage.close_diff_popup()

    @on(Button.Pressed, "#lineage-diff-build")
    def _lineage_diff_build(self, event: Button.Pressed) -> None:
        event.stop()
        self.diff_controller.open_dbt_build_selector()

    def _autosave_dirty_dbt_files(self, home: str) -> list[str]:
        """Auto-save clean-revision dirty dbt tabs before OMP inspects/edits files on disk."""
        if not home or not self.session.dbt_enabled:
            return []
        project = _dbt_sym("DbtFiles")(home)
        saved_paths: list[str] = []
        updated_revs: dict[str, tuple[str, str]] = {}
        for page, link, draft in self._dbt_page_drafts(home):
            if not draft.dirty:
                continue
            rel = link["path"]
            if draft.edited_preview:
                raise DbtError(f"Switch {rel} back to dbt mode before sending to AI so its template is not lost.")
            disk = project.read(rel, missing=True)
            if disk.revision != link["revision"]:
                raise DbtError(
                    f"{rel} changed externally on disk while unsaved edits exist in DataPug. "
                    "Reload or resolve the conflict before sending to AI."
                )
            saved = project.save(rel, draft.authored, link["revision"])
            saved_paths.append(rel)
            updated_revs[page["id"]] = (saved.revision, saved.text)
        if not updated_revs:
            return []
        pages = list(self.session.workspace["pages"])
        for i, page in enumerate(pages):
            if page["id"] in updated_revs and (link := page.get("dbt_file")):
                rev, text = updated_revs[page["id"]]
                new_link = {**link, "revision": rev}
                pages[i] = {**page, "dbt_file": new_link, "document": text}
                if page["id"] == self._document_identity:
                    self._dbt_file = new_link
                    self._remember_dbt_load(text)
        self._capture_workspace()
        self.save_workspace(pages=pages, **self._workspace_snapshot)
        self._mark_dbt_compile_stale(home)
        self.dbt_authoring.invalidate()
        self._sync_dbt_controls()
        return saved_paths

    def _dbt_cli_hint(self, home: str, target_settings: Any | None) -> str:
        """Return a concise CLI command hint so OMP invokes the exact configured dbt executable/target."""
        if not home:
            return ""
        try:
            runtime = _dbt_sym("find_dbt_runtime")(Path(home), override=self.session.dbt_runtime_path)
            cmd = " ".join(runtime.argv)
        except Exception:
            cmd = "dbt"
        extras: list[str] = []
        if target_settings is not None:
            if target_settings.profiles_path:
                extras.append(f"--profiles-dir {target_settings.profiles_path}")
            if target_settings.override:
                extras.append(f"--target {target_settings.override}")
        return " ".join([cmd, *extras]).strip()

    def _ai_read_current_sql(self, target: AITarget) -> dict[str, Any]:
        if self.function_mode:
            name, params, body, doc = self.function_editor._fields()
            return {
                "mode": "function",
                "name": name,
                "parameters": params,
                "description": doc,
                "arguments": self.function_editor.query_one("#fn-args", Input).value,
                "sql": body,
                "dialect": self.session.dialect,
            }
        has_page = bool(self._document_identity)
        if has_page and self._document_identity == target.identity[-1]:
            return {
                "mode": "sql_page",
                "page_id": self._document_identity,
                "title": target.page_label,
                "dbt_file": self._dbt_file["path"] if self._dbt_file else "",
                "sql": self._page_document(self.editor.text),
                "dialect": self.session.dialect,
            }
        return {
            "mode": "function" if target.parameters is not None else "sql_page",
            "page_id": str(target.identity[-1]) if len(target.identity) > 1 else "",
            "title": target.page_label,
            "dbt_file": target.dbt_file[1] if target.dbt_file else "",
            "sql": target.document,
            "dialect": self.session.dialect,
        }

    def _ai_edit_current_sql(self, target: AITarget, sql: str, description: str) -> dict[str, Any]:
        del description
        if target.dbt_file:
            raise ValueError(
                f"Active tab is linked to dbt file '{target.dbt_file[1]}'. "
                "Edit workspace files directly with the native edit or write tool."
            )
        if self._dbt_ext is not None and self._yaml_form_page is not None and self._dbt_query_one("YamlForm").dirty:
            raise DbtError("Finish or cancel the edited YAML field before editing the SQL tab.")
        in_place = bool(self._document_identity) and not self.editor.read_only and not self.function_mode
        if in_place and self._dbt_file is None:
            self._replace_dbt_draft(self.editor, sql, keep_cursor=True)
            self._flush_workspace()
            self._set_status("AI updated query draft · Ctrl+Z to undo · nothing executed")
            return {
                "ok": True,
                "page_id": self._document_identity,
                "lines": len(sql.splitlines()),
                "note": "Updated current SQL tab live (Ctrl+Z to undo; SQL was not executed).",
            }
        return self._ai_create_sql_page(target.page_title or "AI query", sql, "")

    def _ai_create_sql_page(self, title: str, sql: str, description: str) -> dict[str, Any]:
        del description
        new_id = str(uuid4())
        clean_title = " ".join(title.split())[:80] or "AI query"
        pages = list(self.session.workspace["pages"])
        pages.append({
            "id": new_id,
            "title": clean_title,
            "document": sql,
            "cursor": [0, 0],
            "source": self.session.source_key(),
            "dialect": self.session.dialect,
        })
        if not self.function_mode:
            self._document_identity = new_id
            self._dbt_file = None
            self._remember_open_page(new_id)
            self.editor.load_text(sql)
            self.editor.move_cursor((0, 0))
            self._sync_document_frame()
            self._sync_dbt_controls()
            self.palette.close()
        self._capture_workspace()
        self.save_workspace(pages=pages, **self._workspace_snapshot)
        self._refresh_pages()
        self._set_status(f"AI created query tab '{clean_title}' · nothing executed")
        return {
            "ok": True,
            "page_id": new_id,
            "title": clean_title,
            "lines": len(sql.splitlines()),
            "note": "Created new SQL tab live (SQL was not executed).",
        }

    def _ai_edit_function_draft(self, update: FunctionDraftUpdate) -> dict[str, Any]:
        self.function_editor._apply_ai_draft(update)
        self.function_editor._queue_draft_save()
        if not self.function_mode:
            self._set_status(f"AI updated local function draft '{update.name}' · open Functions to review or Save")
        return {
            "ok": True,
            "name": update.name,
            "parameters": list(update.params),
            "note": "Updated local function draft live (not saved or executed).",
        }

    def refresh_functions(self) -> None:
        """Refresh consumers after a saved definition changes, not editor text."""
        self.function_editor._draw_list()
        for palette in self.query(CommandPalette):
            palette.close()
        if self._workspace_ready:
            self.dbt_authoring.request()

    @on(TextArea.Changed, "#editor")
    def _ai_document_changed(self) -> None:
        if self._workspace_ready and self.is_running and not self._closing:
            self._sync_dbt_controls(defer_diff=True)
            if self.inline_git:
                self.inline_git.changed()
            self.diff_controller.schedule_draft_refresh()
            self.ai_panel.target_changed()
            self._queue_workspace_save()
            self._schedule_repo_autosave_format()

    @on(TextArea.SelectionChanged, "#editor")
    def _document_caret_changed(self) -> None:
        if self._workspace_ready and not self._closing:
            picker = self.query_one(RunSplitButton)
            if ("dbt-build-test" in picker.modes and
                    (picker.modes[0] == "dbt-build-test") != self.editor.selection.is_empty):
                self._sync_query_toolbar()
            else:
                self._sync_statement(picker)
                if self.editor.selection.is_empty != picker.empty_selection:
                    self._sync_run_hint()
        self._queue_workspace_save()

    @on(events.DescendantFocus)
    @on(TextArea.SelectionChanged, "#editor, #fn-body, #dbt-compiled-sql, #sql-text")
    @on(TextArea.Changed, "#editor, #fn-body, #dbt-compiled-sql, #sql-text")
    def _refresh_cursor_position(self, event: object = None) -> None:
        if not self._workspace_ready or self._closing:
            return
        focused = self.focused
        preview = isinstance(focused, TextArea) and focused.id in {"dbt-compiled-sql", "sql-text"}
        readout = self.query_one(CursorPosition)
        readout.display = preview or self.function_mode or self._yaml_form_page is None
        if readout.display:
            editor = focused if isinstance(focused, TextArea) and preview else self.active_sql_editor()
            readout.show_editor(editor, edited=isinstance(event, TextArea.Changed))
        self._refresh_alias_origin()
        self._show_run_shortcut()

    def _show_run_shortcut(self) -> None:
        focused = self.focused
        hint = self.query_one("#run-key-hint", Static)
        if isinstance(focused, Button) and focused.id in {"run-query", "run-sql", "run-arrow"} and focused.tooltip:
            hint.update(Content("\n".join(str(focused.tooltip).splitlines()[:2])))
            hint.display = True
        else:
            hint.display = False

    def _refresh_alias_origin(self) -> None:
        if not self._workspace_ready or self._closing:
            return
        try:
            badge = self.query_one("#alias-origin", Static)
        except NoMatches:
            return
        focused = self.focused
        preview = isinstance(focused, TextArea) and focused.id in {"dbt-compiled-sql", "sql-text"}
        if preview or (not self.function_mode and self._yaml_form_page is not None):
            summary = ""
        else:
            summary = self.active_sql_editor().alias_origin_summary()
        badge.display = bool(summary)
        if summary and str(badge.content) != summary:
            badge.update(summary)
            badge.tooltip = Content(summary)

    def _source_options(self) -> list[tuple[Content, str | _SourceAction]]:
        actions: list[tuple[Content, str | _SourceAction]] = []
        if (not self._workspace_key.startswith("dbt:") and not self.session.source_connected()
                and (self.session.saved_source_profile(self.session.active_id) is not None
                     or self.session.source.kind == "disconnected")):
            actions.append((Content("Reconnect current source"), _SourceAction.RECONNECT))
        actions.extend([(Content("Add data source…"), _SourceAction.ADD),
                        (Content("Load example project…"), _SourceAction.EXAMPLE)])
        if self._workspace_key.startswith("dbt:"):
            actions.append((Content("Remove project from list…"), _SourceAction.REMOVE_PROJECT))
        if self._project_link_available:
            actions.append((Content("Link / open PostgreSQL…"), _SourceAction.LINK_PROJECT))
        if self.session.dialect == "postgres" or self.session.dbt_enabled:
            actions.append((Content("Execution protection…"), _SourceAction.PROTECTION))
        if self.session.connection_templates():
            actions.append((Content("Edit connection…"), _SourceAction.EDIT))
            actions.append((Content("Clone connection…"), _SourceAction.CLONE))
        return actions + [
            (Content(label), source_id)
            for label, source_id in sorted(self.session.source_options(), key=lambda option: option[0].casefold())
        ]

    def _refresh_header(self) -> None:
        running = self._query_runner.running or self._dbt_query_task is not None
        self.query_one("#refresh-schema", Button).disabled = running
        self._show_destinations()
        source = self.session.source
        self.editor.dialect = source.dialect
        self._sync_dbt_controls()
        if self._workspace_key.startswith("dbt:"):
            target = self._destination_target
            adapter = f" · {target.adapter}" if target else ""
            description = f"dbt project{adapter} · no native connection"
        else:
            label = "Cloudflare D1 · SQLite" if source.dialect == "sqlite" else (
                "PostgreSQL" if source.dialect == "postgres" else "DuckDB")
            version = source.server_version or (f"target {POSTGRES_VERSION}" if source.dialect == "postgres" else "")
            state = "" if self.session.source_connected() else " · disconnected"
            cache_info = self.session.schema_cache_info()
            description = f"{label} {version}{state}" + (f" · {cache_info}" if cache_info else "")
        version_label = self.query_one("#source-version", Static)
        version_label.update(description)
        version_label.tooltip = Content(description)

    def _sync_source_select(self) -> None:
        select = self.query_one("#source-select", Select)
        if select.value != self.session.active_id:
            with self.prevent(Select.Changed):
                select.value = self.session.active_id

    def _refresh_tree(self) -> None:
        """Rebuild the explorer from the active source (columns load on expand)."""
        tree = self.query_one("#schema-tree", Tree)
        tree.clear()
        root = tree.root
        root.expand()
        source = self.session.source
        datasets = source.datasets
        self._partition_children = {}
        for name, entry in datasets.items():
            if (parent := entry.get("partition_parent")) in datasets:
                self._partition_children.setdefault(parent, []).append(name)
            else:
                self._add_dataset_node(root, name, entry)
        add_catalog_groups(root, source)
        if not datasets and self._workspace_key.startswith("dbt:"):
            root.add_leaf(Text(self._project_catalog_note or "No native schema. Check the dbt target in Project Home.",
                               style="dim"), data={"kind": "note"})
        self._sync_schema_baseline_button()

    def _dataset_node_label(self, name: str, entry: dict, badges: Any | None = None) -> Text:
        label = dataset_label(name, entry["rows"])
        if (kind := entry.get("kind", "table")) != "table":
            label.append(Text("  " + kind, style="dim"))
        if entry.get("temp"):
            label.append(Text("  temp", style="dim italic"))
        snapshot = badges if badges is not None else self.model_badges
        if snapshot.enabled:
            ds_badges = snapshot.for_dataset(name)
            if ds_badges.any:
                label.append("  ")
                label.append_text(ds_badges.rich_text())
        return label

    def _add_dataset_node(self, parent, name: str, entry: dict) -> None:
        parent.add(self._dataset_node_label(name, entry), data={"kind": "dataset", "name": name})

    def _sync_schema_baseline_button(self) -> None:
        if not self.is_mounted or self._closing:
            return
        try:
            btn = self.query_one("#schema-diff-baseline", Button)
        except Exception:
            return
        active = bool(self.session.dbt_enabled and self._dbt_home)
        btn.display = active
        if active:
            btn.label = self.diff_controller.baseline_button_label()

    def refresh_model_badges(self) -> None:
        """Recompute cached model/file/dataset badges and update Schema, dbt Explorer, and Lineage in place."""
        if not self.is_mounted or self._closing:
            return
        badges = _dbt_sym("collect_workspace_badges")(self) if self._dbt_ext is not None else _NullModelBadges()
        sig = badges.signature()
        self.model_badges = badges
        self._sync_git_diff_toggle()
        self._sidebar.sync_reviews(badges)
        self._sync_schema_baseline_button()
        baseline_label = self.diff_controller.baseline_button_label() if badges.enabled else ""
        changed = (sig, baseline_label) != self._badge_sig
        self._badge_sig = (sig, baseline_label)
        if not changed:
            return
        datasets = self.session.source.datasets
        try:
            tree = self.query_one("#schema-tree", Tree)
            stack = list(tree.root.children)
            while stack:
                node = stack.pop()
                if isinstance(node.data, dict) and node.data.get("kind") == "dataset":
                    name = node.data.get("name", "")
                    if name in datasets:
                        new_label = self._dataset_node_label(name, datasets[name], badges)
                        if node.label != new_label:
                            node.set_label(new_label)
                if node.children:
                    stack.extend(node.children)
        except Exception:
            pass
        if self._dbt_ext is not None:
            try:
                self._dbt_query_one("DbtExplorer").refresh_badges(badges)
            except Exception:
                pass
            self.lineage.set_model_badges(badges)
            try:
                self._dbt_query_one("DbtLineage").refresh_badges(badges)
            except Exception:
                pass

    @on(Button.Pressed, "#schema-diff-baseline")
    def _schema_diff_baseline(self) -> None:
        if self.session.dbt_enabled and self._dbt_home:
            self.diff_controller.open_branch_compare()

    def _schema_updated(self, source: DataSource) -> None:
        for palette in self.query(CommandPalette):
            resume_local = (palette.suggestions_visible and palette.view is not None
                            and palette.view.phase == "argument" and self.focused is palette.editor
                            and self.session.sources.get(palette.source_id or self.session.active_id) is source)
            palette.close()
            if resume_local:
                palette.sync()
        if self.session.source is source:
            self._refresh_tree()
        if self._workspace_ready:
            self.dbt_authoring.request()
            self.refresh_model_badges()

    def _refresh_history(self) -> None:
        table = self.query_one("#history-table", DataTable)
        table.clear()
        for entry in self.session.history:
            table.add_row(
                entry.at,
                entry.source,
                entry.dialect,
                str(entry.rows),
                f"{entry.ms:.1f}",
                Text(entry.title),
            )

    # -- status -------------------------------------------------------------

    @property
    def _workspace_query(self) -> _RunningQuery | None:
        query = self._running_query
        if query and query.workspace == self._workspace_key and query.source is self.session.source:
            return query
        return None

    def _refresh_query_feedback(self) -> None:
        query = self._workspace_query
        started = query.started if query else None
        self.query_one(ActivityOutput).set_activity(started)
        task = self._dbt_query_task
        cancelling = task.cancelling() if task else self._query_runner.running and not self._query_runner.can_cancel
        cancel = self.query_one("#query-cancel", Button)
        cancel.display = query is not None
        cancel.disabled = bool(cancelling)
        cancel.tooltip = f"Cancel query\n{shortcut(self, 'cancel_operation')}"
        cancel.label = f"Cancel · {shortcut(self, 'cancel_operation')}"
        self._sync_statement(self.query_one(RunSplitButton))
        self._sync_result_controls()
        self.query_one("#status", QueryStatus).set_activity(started, cancelling=bool(query and cancelling))

    def _set_query_activity(self, page: str | None) -> None:
        self._running_query = (_RunningQuery(self._workspace_key, self.session.source, page, monotonic())
                               if page is not None else None)
        if not self._closing and self.is_running:
            self._refresh_query_feedback()
            self._refresh_pages()

    def _set_status(self, message: str) -> None:
        self.query_one("#status", Static).update(message)

    def update_settings(self, **changes) -> bool:
        """Persist before changing the workspace, reporting safe storage errors."""
        value_epoch = self.session.value_cache_epoch
        try:
            self.session.update_settings(**changes)
        except ValueError as exc:
            self._set_status(str(exc))
            self.notify(str(exc), title="Settings could not be saved", severity="error")
            return False
        if "completion_keys" in changes or "keybindings" in changes:
            self.set_keymap(self.session.keymap)
            if "keybindings" in changes:
                if self._dbt_ext is not None:
                    self._dbt_query_one("DbtExplorer").refresh_status_hint()
                self._sync_query_toolbar()
                brand_tip = f"DataPug menu · {shortcut(self, 'datapug_menu')}"
                self.query_one("#workspace-brand").tooltip = brand_tip
                self.query_one("#brand-mark").tooltip = brand_tip
                self.workspace_layout.apply()
        if {"intellisense", "completion_keys", "keybindings", "completion_auto_from", "completion_auto_cte_from",
                "completion_qualify_columns", "ai", "ai_completion", "ai_allow_schema_refreshes"} & changes.keys():
            for palette in self.query(CommandPalette):
                palette.close()
        if changes.get("ai_auto_document_pages") is False:
            self.query_one("#page-details", PageDetails).cancel_automatic_generations()
        if {"ai", "omp_bin", "ai_auto_approve_tools", "ai_auto_accept", "ai_allowed_tools",
                "ai_restricted_folders", "ai_task_elapsed_seconds", "ai_allow_sample_data",
                "ai_allow_schema_refreshes", "ai_test_queries", "ai_allow_query_execution"} & changes.keys():
            self.ai_chats.providers_changed()
        if self.session.value_cache_epoch != value_epoch:
            self.value_cache_changed()
        if "theme" in changes:
            self.theme = self.session.theme
        return True


    def clear_value_cache(self) -> None:
        self.session.clear_value_cache()
        self.value_cache_changed()

    def value_cache_changed(self) -> None:
        """Discard visible old pools without starting another read from Settings."""
        for palette in self.query(CommandPalette):
            palette.close()
        self._refresh_tree()

    def _set_sql(self, sql: str) -> None:
        self.query_one("#sql-text", TextArea).load_text(sql)

    def _set_error(self, message: str) -> None:
        """The Results tab's error line; empty text hides it again."""
        widget = self.query_one("#results-error", Static)
        widget.update(message)
        widget.set_class(bool(message), "error")

    def _show_tab(self, tab_id: str) -> None:
        """Reveal a result tab — a pane the user hid is never forced back."""
        for name, pane_id in self.TAB_PANES.items():
            if pane_id == tab_id and not self.pane_visible(name):
                return
        self.query_one("#result-tabs", TabbedContent).active = tab_id
        self.workspace_layout.show_output()

    # -- panes --------------------------------------------------------------

    @on(events.Click, "#brand-mark")
    def _brand_mark_clicked(self, event: events.Click) -> None:
        event.stop()
        self.action_datapug_menu()

    @on(Button.Pressed, "#workspace-brand")
    def action_datapug_menu(self) -> None:
        """Open the DataPug menu for the main sidebars and Settings."""
        if not self._workspace_ready or self._modal_open():
            return
        self.palette.close()
        previous_focus = self.screen.focused
        brand = self.query_one("#workspace-brand", Button)
        anchor: Widget = brand
        if not anchor.is_on_screen:
            mark = self.query_one("#brand-mark")
            anchor = mark if mark.is_on_screen else self.query_one("#document-header")

        explorer_open = self.query_one(ExplorerSlot).display
        sidebar_open = self._sidebar.display
        sidebar_view = self._sidebar.view if sidebar_open else None

        explorer_key = shortcut(self, "workspace_drawer")
        ai_key = shortcut(self, "conversations")
        runs_key = shortcut(self, "runs")
        settings_key = shortcut(self, "settings")

        options: list[Option] = []
        actions: dict[str, Callable[[], None]] = {}

        if explorer_open:
            options.append(Option(Content(f"Hide left sidebar (Explorer)  {explorer_key}"), id="left-hide"))
            actions["left-hide"] = self._close_explorer
        else:
            options.append(Option(Content(f"Left sidebar · Explorer  {explorer_key}"), id="left-open"))
            actions["left-open"] = self._show_explorer

        if sidebar_open:
            options.append(Option(Content("Hide right sidebar"), id="right-hide"))
            actions["right-hide"] = self._close_assistant
            if sidebar_view != "conversations":
                options.append(Option(Content(f"Right sidebar · AI Chat  {ai_key}"), id="right-ai"))
                actions["right-ai"] = self.action_conversations
        else:
            options.append(Option(Content(f"Right sidebar · AI Chat  {ai_key}"), id="right-ai"))
            actions["right-ai"] = self.action_conversations

        if self.session.dbt_enabled and sidebar_view != "runs":
            options.append(Option(Content(f"Right sidebar · Runs  {runs_key}"), id="right-runs"))
            actions["right-runs"] = self.action_runs
        if self._sidebar.ai_edits.display and sidebar_view != "ai-edits":
            options.append(Option(Content("Right sidebar · AI Edits"), id="right-ai-edits"))
            actions["right-ai-edits"] = lambda: self._show_sidebar_view("ai-edits")
        if self._sidebar.git.display and sidebar_view != "git":
            options.append(Option(Content("Right sidebar · Git"), id="right-git"))
            actions["right-git"] = lambda: self._show_sidebar_view("git")

        options.append(Option(Content(f"Command…  {shortcut(self, 'run_terminal_command')}"), id="run-command"))
        actions["run-command"] = self.action_run_terminal_command

        options.append(Option(Content(f"Settings…  {settings_key}"), id="settings"))
        actions["settings"] = self.action_settings

        aliases = {
            "left-open": "explorer schema pages functions dbt sidebar",
            "left-hide": "explorer close sidebar",
            "right-ai": "conversations assistant sidebar chat",
            "right-hide": "assistant close ai sidebar",
            "right-runs": "dbt history output sidebar",
            "right-ai-edits": "review changes diff sidebar",
            "right-git": "changes staged diff sidebar",
            "run-command": "cli terminal dbt run build test select target",
            "settings": "preferences options config keybindings theme",
        }

        def choose(choice: str | None) -> None:
            if choice is None:
                if previous_focus is not None and previous_focus.is_mounted and previous_focus.is_on_screen:
                    previous_focus.focus()
                else:
                    self._focus_editor()
                return
            invoke = actions.get(choice)
            if invoke is not None:
                invoke()

        self.push_screen(QueryActions(options, anchor, aliases=aliases, title="DataPug"), choose)

    @on(Button.Pressed, "#show-explorer")
    def _show_explorer(self) -> None:
        explorer = self.query_one(ExplorerSlot)
        if not explorer.display:
            self.action_workspace_drawer()
        if explorer.display:
            explorer.query_one(Tabs).focus(scroll_visible=False)

    def _hide_explorer(self) -> bool:
        if not self.update_settings(panes={"schema": False}):
            return False
        self.set_pane("schema", False)
        return True

    @on(Button.Pressed, "#explorer-close")
    def _close_explorer(self) -> None:
        if self.workspace_layout.compact:
            self.workspace_layout.close_drawer()
            return
        if self._hide_explorer():
            self._focus_editor()

    def action_dismiss_explorer(self) -> None:
        if self.workspace_layout.compact:
            self.workspace_layout.close_drawer()
            return
        self._hide_explorer()
        self.return_to_query()

    @on(Button.Pressed, "#output-close")
    def action_close_output(self) -> None:
        if not self.update_settings(panes={name: False for name in self.TAB_PANES}):
            return
        self._results_closed = True
        for name in self.TAB_PANES:
            self.set_pane(name, False)
        self._focus_editor()

    @on(Button.Pressed, "#show-sidebar")
    def _show_sidebar(self) -> None:
        view = self._sidebar.tabs.active.removeprefix("sidebar-")
        if view == "conversations":
            self.action_conversations()
        else:
            self._show_sidebar_view(view)

    @on(Button.Pressed, "#assistant-close")
    def _close_assistant(self) -> None:
        if self._sidebar.auxiliary:
            self._sidebar.select_view(None)
            self._focus_editor()
            self._refresh_splitters()
            return
        if not self.update_settings(panes={"ai": False}):
            return
        self.set_pane("ai", False)

    def hide_runs(self) -> None:
        if self._sidebar.view == "runs":
            self._close_assistant()

    def show_runs(self) -> None:
        if self._dbt_ext is None:
            return
        self._show_sidebar_view("runs")

    def _show_sidebar_view(self, view: str) -> None:
        if self._modal_open():
            return
        self.palette.close()
        self.workspace_layout.set_drawer(False)
        self._sidebar.select_view(view)
        if view == "runs":
            self.runs.sync()
        self._refresh_splitters()
        self._sidebar.tabs.focus(scroll_visible=False)

    @on(Button.Pressed, "#nav-lineage")
    def _header_lineage(self) -> None:
        self.action_lineage_graph()

    @on(Button.Pressed, "#nav-git")
    def _header_git(self) -> None:
        if self._sidebar.git.display:
            self._show_sidebar_view("git")

    @on(Button.Pressed, "#nav-runs, #compact-runs")
    def action_runs(self) -> None:
        if self._dbt_ext is None:
            self._set_status(_DBT_MISSING_HINT)
            return
        if not self._modal_open():
            self.runs_panel.close_config()
            self.show_runs()

    @on(Tabs.TabActivated, "#sidebar-tabs")
    def _sidebar_tab_selected(self, event: Tabs.TabActivated) -> None:
        event.stop()
        if event.tab.id != event.tabs.active:
            return
        if self._sidebar.display and event.tab.id != f"sidebar-{self._sidebar.view}":
            self._show_sidebar()

    def pane_visible(self, name: str) -> bool:
        """Read tab visibility, the explorer preference or the live AI panel."""
        if name == "schema":
            return self.session.pane_visibility["schema"]
        if name == "ai":
            return self.ai_panel.display
        tabs = self.query_one("#result-tabs", TabbedContent)
        return tabs.get_tab(self.PANES[name]).display

    def set_pane(self, name: str, visible: bool) -> None:
        """Show or hide one pane; hiding the active tab moves to a visible one."""
        if name == "schema":
            self.workspace_layout.set_drawer(visible)
            self._sync_layout()
            return
        if name == "ai":
            if visible:
                self.ai_panel.open()
            else:
                self.ai_panel.action_close()
            self.call_after_refresh(self._refresh_splitters)
            return
        tabs = self.query_one("#result-tabs", TabbedContent)
        pane_id = self.PANES[name]
        if visible:
            if name in self.TAB_PANES:
                self._results_closed = False
            tabs.show_tab(pane_id)
            # Showing a pane means wanting to see it: it comes to the front.
            tabs.active = pane_id
        else:
            tabs.hide_tab(pane_id)
        self._fit_result_tabs()

    def _fit_result_tabs(self) -> None:
        """Hand the document the whole bench once no result tab is left.

        Hiding Results, SQL and History is a legitimate choice, and then the tab
        strip and an empty pane would hold half the screen for nothing.
        """
        self._sync_layout()

    def _sync_document_frame(self) -> None:
        self.lineage.sync()
        graph_only = self.lineage.visible and not self.lineage.editor_visible
        page = bool(self._document_identity) and not self.function_mode
        if self._dbt_ext is not None:
            self._dbt_query_one("FirstQueryHint").sync_page(self._document_identity)
        editing = page or self.function_mode
        self.query_one("#editor-empty").display = not editing and not graph_only
        self.query_one("#query-toolbar").display = editing and not graph_only
        self.query_one("#run-tools").display = page
        self.query_one("#editor-context").visible = editing and not graph_only
        self.query_one("#query-header").display = page and not graph_only and not self.lineage.graph_edit
        self.query_one("#editor-body").display = page
        self.query_one("#dbt-compile-split").display = editing or self.lineage.visible

    def _sync_layout(self) -> None:
        """Swap slot contents, never the slots or their user-selected dimensions."""
        self.query_one("#fn-param-guide").display = self.function_mode
        self._sync_document_frame()
        self.query_one("#page-pin-bar").display = not self.function_mode
        self.query_one("#function-heading").display = self.function_mode
        self._sync_yaml_view()
        self._sync_query_toolbar()
        self.function_editor.display = self.function_mode
        # Data tabs are part of the strip too: hiding Results, SQL and History
        # never throws away a result the user pinned or a run still holding.
        self.query_one("#result-tabs").display = not self.function_mode and (
            any(self.pane_visible(name) for name in self.TAB_PANES)
            or ((self._plan_tree is not None
                 or self.query_one("#result-tabs", TabbedContent).active == "tab-problems"
                 or any(tab["source"] == self._workspace_key for tab in self._data_tabs.values()))
                and not self._results_closed)
        )
        self.query_one("#output-controls").display = self.query_one("#result-tabs").display
        self.query_one("#function-output").display = self.function_mode
        self._sync_result_controls()
        output = self.function_mode or self.query_one("#result-tabs").display
        self.query_one("#output-slot").display = output
        self.query_one("#editor-splitter").display = output
        if not output:
            self.query_one("#editor-slot").styles.height = "1fr"
        if self._workspace_ready:
            self._refresh_cursor_position()
            self.dbt_authoring.request()
        self.workspace_layout.apply()
        self.call_after_refresh(self._refresh_splitters)

    def _refresh_splitters(self) -> None:
        self.workspace_layout.apply()
        self._refresh_pages()
        for splitter in self.query(PaneSplitter):
            if splitter.display:
                splitter.refresh_size()
        self.workspace_layout.sync_tab_alignment()
        self.lineage.reposition_overlays()

    @on(AIPanel.VisibilityChanged)
    def _ai_visibility_changed(self) -> None:
        if self.query_one(AssistantSlot).view != "conversations":
            self.ai_panel.display = False
        if self._workspace_ready:
            self.call_after_refresh(self._refresh_splitters)

    def _reveal_ai_chat(self) -> None:
        self.workspace_layout.set_drawer(False)
        self.query_one(AssistantSlot).select_view("conversations")
        self._refresh_splitters()
        if (chat := self.ai_panel.chat) is not None and chat.unread:
            chat.unread = False
            self.ai_chats.persist(chat)
            self.ai_chats.changed(chat)

    def on_resize(self) -> None:
        if self._workspace_ready:
            self.call_after_refresh(self._refresh_splitters)
            self.call_after_refresh(self._place_history_preview)
            self.call_after_refresh(self.lineage.reposition_overlays)

    @on(PaneSplitter.Changed)
    def _pane_resized(self, event: PaneSplitter.Changed) -> None:
        if not self.update_settings(pane_sizes={event.setting_key: event.size}):
            event.splitter.set_preferred_size(self.session.pane_sizes[event.setting_key])
        self.call_after_refresh(self._refresh_pages)
        self.call_after_refresh(self.lineage.reposition_overlays)

    def action_resize_results(self, delta: int) -> None:
        # GUARD: Query results MUST remain resizable from anywhere in the workspace
        # (editor, explorer, AI sidebar, results, tabs), never stuck in Focus/compact mode.
        if self._modal_open() or not self._workspace_ready:
            return
        splitter = self.query_one("#editor-splitter", PaneSplitter)
        if not splitter.display and self.workspace_layout.compact and self.workspace_layout._editor_only and delta < 0:
            self.workspace_layout._editor_only = False
            self.workspace_layout.apply()
        if splitter.display:
            splitter.step(delta)

    def action_back_or_quit(self) -> None:
        if self.function_mode and not self._modal_open():
            self.return_to_query()
        else:
            self.exit()

    def _lineage_owns_input(self) -> bool:
        return self.lineage.visible and (
            not self.lineage.editor_visible or self.lineage.canvas.has_focus_within
            or self.lineage.code_popup.display or self.lineage.diff_popup.display
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if self.screen_stack:
            guide_screens: tuple[type, ...] = (SetupGuide, GuidePageName, ExampleProject)
            if self._dbt_ext is not None:
                guide_screens = (*guide_screens, _dbt_sym("OpenDbtProject"))
            if isinstance(self.screen, guide_screens):
                # Textual implements a modal's Tab and Shift+Tab as app actions.
                return action in {"focus_next", "focus_previous"}
            modal_screens: tuple[type, ...] = (CompletionKeyScreen, CopyPageScreen, GitStatusScreen, QueryActions)
            if self._dbt_ext is not None:
                modal_screens = (
                    *modal_screens,
                    _dbt_sym("DbtTestScreen"),
                    _dbt_sym("DbtRenameScreen"),
                    _dbt_sym("DbtRunScreen"),
                    _dbt_sym("LineageActions"),
                    _dbt_sym("LineageAIPromptScreen"),
                    _dbt_sym("ModelTestsScreen"),
                )
            if isinstance(self.screen, modal_screens):
                return False  # Keep workspace shortcuts out of the modal editor.
        if action == 'lineage_graph':
            return self._workspace_ready and self.session.dbt_enabled and not self.function_mode and not self._modal_open()
        if self._workspace_ready and self.workspace_layout.compact and not self.query_one("#work-bench").display:
            if action in {"run", "run_default", "run_selected", "run_statement", "query_actions"}:
                return False
            if action == "run_or_chat" and not self.ai_panel.has_focus_within:
                return False
        if self._lineage_owns_input():
            if action in {'run', 'run_default', 'run_selected', 'compile', 'explain', 'format_sql', 'save_file', 'query_sections'}:
                return False  # Never execute or mutate the SQL hidden behind the graph tab.
            if action == 'run_or_chat' and not self.ai_panel.has_focus_within:
                return False
        if action == "compile":
            return self._workspace_ready and not self._modal_open()
        if action == "git_status":
            return (self._workspace_ready and not self._modal_open()
                    and (self.git_badge.display
                         or (self.git_badge._target is not None and not self.git_badge.status_ready)))
        if action == "inline_git_diff":
            return self._workspace_ready and not self._modal_open() and self._inline_git_target() is not None
        if action == "cycle_pinned":
            return self._workspace_ready and not self._modal_open() and not self.function_mode
        if action == "close_dbt_file":
            return (self._workspace_ready and not self._modal_open() and not self.function_mode
                    and bool(self._document_identity))
        if action == "close_all_tabs":
            return (self._workspace_ready and not self._modal_open() and not self.function_mode
                    and bool(self._document_identity or self._open_pages or self.lineage.is_open))
        if action == "toggle_yaml_form":
            return self._workspace_ready and not self._modal_open() and self._can_edit_yaml()
        if action == "dbt_definition":
            if not self._workspace_ready or self._modal_open():
                return False
            editor = self.active_sql_editor()
            return self.screen.focused is editor and (editor.file_format == "sql" or bool(self._dbt_home))
        if action == "dbt_references":
            return (self._workspace_ready and self.session.dbt_enabled and bool(self._dbt_home)
                    and not self.function_mode and not self._modal_open() and self.screen.focused is self.editor)
        if action == "dbt_compiled_counterpart":
            return (self._dbt_ext is not None and self._workspace_ready and self.session.dbt_enabled
                    and not self.function_mode and not self._modal_open()
                    and self.query_one("#dbt-compiled-pane").display
                    and self.focused in (self.editor, self.query_one("#dbt-compiled-sql")))
        if action == "dbt_inspect":
            if not self._workspace_ready or self._modal_open():
                return False
            editor = self.active_sql_editor()
            return (self.screen.focused is editor and
                    (editor.file_format == "sql" or (self.session.dbt_enabled and bool(self._dbt_file))))
        if action in {"dbt_rename", "dbt_rename_column", "dbt_expand_star"}:
            return (self._workspace_ready and self.session.dbt_enabled and bool(self._dbt_file)
                    and not self.function_mode and not self._modal_open() and self.screen.focused is self.editor)
        if action == "go_to_run_error":
            return (self._workspace_ready and not self._modal_open() and not self.function_mode
                    and self.editor.has_run_highlight)
        if action == "preview_test_query":
            return (self._workspace_ready and not self.function_mode and not self._modal_open()
                    and self.focused is self.editor and bool(self._opened_singular_test()))
        if action == "dbt_target":
            return (self._workspace_ready and self.session.dbt_enabled and bool(self.session.dbt_project_dir)
                    and not self.function_mode and not self._modal_open())
        if action == "run_choices":
            return (self._workspace_ready and not self._modal_open() and not self._lineage_owns_input()
                    and (self.editor.has_focus or self.query_one(QueryToolbar).has_focus_within)
                    and not self.query_one(RunSplitButton).arrow.disabled)
        if action == "run_selected":
            return (self._workspace_ready and not self._modal_open() and not self.function_mode
                    and not self.query_one(AssistantSlot).has_focus_within)
        if action == "run_statement":
            return (self._workspace_ready and not self._modal_open() and not self.function_mode
                    and self.focused is self.editor and self.editor.file_format == "sql")
        if action == "cancel_operation":
            return (self._connection_progress is not None or self._query_runner.running
                    or self._dbt_query_task is not None or self.runs.busy) and not self._modal_open()
        if action == "indent_sql":
            return (self._workspace_ready and not self._modal_open() and not self.function_mode
                    and self.focused is self.editor and self.editor.file_format == "sql" and not self.editor.read_only)
        if action in {"find_sql", "format_sql", "save_file", "query_sections"}:
            if not self._workspace_ready or self._modal_open():
                return False
            if action == "find_sql" and isinstance(self.focused, ResultsTable):
                return True
            parent = self.active_sql_editor().parent
            return ((isinstance(parent, Widget) and parent.has_focus_within)
                    or self.query_one(FindBar).has_focus_within
                    or self.query_one(QueryToolbar).has_focus_within)
        if action in {"close_result_tab", "close_output"}:
            if not self._workspace_ready or self._modal_open() or self.function_mode:
                return False
            in_output = (self.query_one("#output-slot").has_focus_within
                         or self.query_one("#editor-splitter").has_focus_within)
            return in_output and (action == "close_output" or self.query_one("#results-actions").display)
        if action == "new_query":
            focused = self.screen.focused
            in_conversations = focused is not None and any(
                isinstance(widget, (ConversationTabs, AIPanel)) for widget in (focused, *focused.ancestors)
            )
            return not self._modal_open() and not in_conversations
        if action == "run_or_chat":
            return (self._workspace_ready and not self._modal_open()
                    and (not self.query_one(AssistantSlot).has_focus_within or self.ai_panel.has_focus_within))
        if action in {"run", "run_default"}:
            return (self._workspace_ready and not self._modal_open()
                    and not self.query_one(AssistantSlot).has_focus_within)
        if action == "delete_function":
            return self.function_mode and not self._modal_open() and self.function_editor.has_focus_within
        if action == "preview_function":
            return self.function_mode and not self._modal_open() and not self.query_one(AssistantSlot).has_focus_within
        return super().check_action(action, parameters)

    def action_preview_function(self) -> None:
        self.function_editor.action_preview()

    def action_delete_function(self) -> None:
        self.function_editor.action_delete()

    def toggle_pane(self, name: str) -> bool | None:
        """Persist and flip one pane; return None if saving failed."""
        if name == "schema" and self.workspace_layout.compact:
            return self.workspace_layout.toggle_drawer()
        visible = not self.pane_visible(name)
        panes = {**self.session.pane_visibility, name: visible}
        if not self.update_settings(panes=panes):
            return None
        self.set_pane(name, visible)
        return visible

    def _modal_open(self) -> bool:
        """True while a modal screen owns the keyboard."""
        return isinstance(self.screen, ModalScreen)

    @on(Button.Pressed, "#compact-explorer")
    def action_workspace_drawer(self) -> None:
        if self._workspace_ready and not self._modal_open():
            self.action_toggle_schema()

    @on(Button.Pressed, "#compact-focus")
    def _compact_editor_focus(self) -> None:
        self.workspace_layout.toggle_editor_focus()

    @on(Button.Pressed, "#compact-surface")
    def action_workspace_surface(self) -> None:
        if self._workspace_ready and not self._modal_open():
            self.workspace_layout.toggle_surface()

    def _navigation_busy(self, action: str) -> bool:
        # An AI context/tool read owns its connection, not the page stack.
        return self.session.busy != "AI context lookup running" and self.refuse_busy(action)

    def refuse_busy(self, action: str) -> bool:
        """Refuse shared-state work without blocking editor/navigation events."""
        if not self.session.busy:
            return False
        message = f"{action} unavailable · {self.session.busy}; wait for it to finish."
        self._set_status(message)
        self.notify(message, severity="warning")
        return True

    # -- actions ------------------------------------------------------------

    def action_run_or_chat(self) -> None:
        """Send focused chat, otherwise execute editor SQL independently of Run mode."""
        if self._modal_open():
            return
        focused = self.screen.focused
        if focused is not None:
            for widget in (focused, *focused.ancestors):
                if isinstance(widget, AIPanel):
                    widget.action_send()
                    return
        self.action_run()

    def action_run_default(self) -> None:
        """Preserve F5's workspace behavior without changing query entry points."""
        if self._sqlite_project and not self.function_mode:
            self.action_run_selected()
        else:
            self.action_run()

    def _run_context(self) -> tuple:
        home = self.session.dbt_project_dir if self.session.dbt_enabled else ""
        return (self._workspace_key, self._document_identity, home,
                self.session.dbt_target_settings(home) if home else None)

    def _run_enabled(self, mode: str) -> bool:
        return (bool(mode) and not self._query_runner.running and self._dbt_query_task is None
                and not (self.runs.busy and mode.startswith("dbt-")))

    def _sync_run_enabled(self) -> None:
        split = self.query_one(RunSplitButton)
        split.main.disabled = not self._run_enabled(split.selection)
        split.sql.disabled = not self._run_enabled("dbt-query" if self._sqlite_project else "sql")
        split.arrow.disabled = not split.arrow.display or not any(map(self._run_enabled, split.modes))

    @on(Button.Pressed, "#run-arrow")
    def action_run_choices(self) -> None:
        split = self.query_one(RunSplitButton)
        if self._modal_open() or self._lineage_owns_input() or split.arrow.disabled or self.refuse_busy("Run"):
            return
        origin = split.context
        source, target = self.session.source, self._destination_target
        options = []
        model = bool(self._dbt_file and self.is_dbt_model(self._dbt_file["path"]))
        sql_selection = not self.editor.selection.is_empty
        for mode in split.modes:
            label = split.label(mode, self._project_link_available)
            if mode == "dbt-preview-cte":
                start, end = self._query_selection()
                try:
                    cte = selected_cte_query(self.editor.text, start, end, dialect=self.session.dialect,
                                             dbt=True, at_caret=start == end)
                except (SqlError, DbtError):
                    cte = None
                if cte is None:
                    continue
                label = f"Preview CTE: {cte.name}"
            elif mode in MODEL_MODES:
                label = {"dbt-run": "Run model", "dbt-build": "Build model + tests"}.get(mode, label)
                label += " · Run now" if model else " · Choose model…"
            elif mode in {"dbt-run-full-refresh", "dbt-build-full-refresh"}:
                label += " · Review first"
            elif mode in {"dbt-build-test", "dbt-test-file", "dbt-seed", "dbt-snapshot", "dbt-source-freshness"}:
                label += " · Run now"
            elif mode == "dbt-preview":
                label += " · dbt show" if model else " · Choose model…"
            elif mode == "dbt-compile":
                label = "Compile model…" if model else "Compile · Choose model…"
            elif mode in {"dbt-debug", "dbt-compile-project"}:
                label += " · Review first"
            elif mode in {"sql", "dbt-query"} and not self._project_link_available:
                scope = "SQL selection" if sql_selection else "SQL"
                label = f"Preview {scope} · dbt show" if mode == "dbt-query" else f"Run {scope}"
                label += f"  {shortcut(self, 'run_or_chat')}"
            if mode.startswith("dbt-") and mode != "dbt-selection" and split.target.has_class("guarded-destination"):
                label = label.removesuffix(" · Run now") + " · Blocked"
            options.append(Option(Content(label), id=mode, disabled=not self._run_enabled(mode)))

        def choose(mode: str | None) -> None:
            if (mode is None or split.context != origin or self.session.source is not source
                    or self._destination_target != target):
                return
            self._dispatch_run(mode, remember=True)

        self.palette.close()
        title = self._document_label()
        if target:
            title += f" · dbt · {target.profile} / {target.name}"
        self.push_screen(RunActions(options, split.main, selected=split.selection, title=title,
                                    target=target.name if target else "dbt target",
                                    sql_source=self.session.native_destination(compact=True) if "sql" in split.modes else ""), choose)

    @on(Button.Pressed, "#run-sql")
    def _run_sql_button(self) -> None:
        if not self._modal_open() and not self._lineage_owns_input() and not self.function_mode:
            self.editor.focus(scroll_visible=False)
            self.action_run()

    @on(Button.Pressed, "#run-query")
    def action_run_selected(self) -> None:
        self._dispatch_run(self.query_one(RunSplitButton).selection)

    def _dispatch_run(self, mode: str, *, remember: bool = False) -> None:
        if self._modal_open() or self._closing or self.function_mode or self._lineage_owns_input():
            return
        split = self.query_one(RunSplitButton)
        # Never substitute the new default for a stale menu selection.
        if split.context != self._run_context() or mode not in self._query_modes() or not self._run_enabled(mode):
            self._sync_query_toolbar()
            return
        # Short-lived reservations (e.g. AI lookups) don't drive toolbar refreshes.
        if self.refuse_busy("Run"):
            return
        if remember:
            split.choice = mode
            self._sync_run_enabled()
            self._sync_run_hint()
        self.editor.focus(scroll_visible=False)
        if mode == "sql":
            self.action_run()
        elif mode == "explain":
            self.action_explain()
        else:
            self._run_dbt_mode(mode)

    def _run_dbt_mode(self, mode: str) -> None:
        if mode == "dbt-query":
            self._preview_dbt_query(self._opened_singular_test())
        elif mode == "dbt-selection":
            self.action_dbt_selection()
        elif mode in {"dbt-build-test", "dbt-test-file"}:
            if self._opened_singular_test() and self._dbt_action_allowed("Run dbt test"):
                if saved := self._dbt_model_input():
                    home, path, revision, _ = saved
                    self._run_saved_dbt_file("build-test" if mode == "dbt-build-test" else "test-file",
                                             home, path, revision, "")
        elif mode == "dbt-compile":
            self.action_dbt_compile()
        elif mode in MODEL_MODES:
            self._run_dbt_model(MODEL_MODES[mode])
        elif mode == "dbt-run-full-refresh":
            self.action_dbt_full_refresh("run")
        elif mode == "dbt-build-full-refresh":
            self.action_dbt_full_refresh("build")
        elif mode == "dbt-seed":
            self.action_dbt_seed()
        elif mode == "dbt-snapshot":
            self.action_dbt_snapshot()
        elif mode == "dbt-source-freshness":
            self.action_dbt_source_freshness()
        elif mode == "dbt-run-operation":
            self.action_dbt_run_operation()
        elif mode == "dbt-compile-project":
            self.action_dbt_compile_project()
        elif mode == "dbt-debug":
            self.action_dbt_debug()
        elif mode == "dbt-preview":
            self.action_dbt_preview_model()
        elif mode == "dbt-preview-cte":
            self.action_dbt_preview_cte()

    def _query_selection(self) -> tuple[int, int]:
        anchor, caret = self.editor.selection
        offset = self.editor._doc().get_index_from_location
        return offset(anchor), offset(caret)

    def _selected_query(self, *, at_caret: bool = False, dialect: str | None = None) -> _QueryInput:
        editor = self.editor
        document = editor.text
        dialect = dialect or self.session.dialect
        if at_caret:
            if self.session.dbt_enabled and has_query_jinja(document, dialect=dialect, dbt_file=editor.dbt_template):
                raise SqlError("Switch to the native SQL view before running a statement at the caret.")
            caret = editor._doc().get_index_from_location(editor.cursor_location)
            bounds = statement_at(document, caret, dialect=dialect)
            if bounds is None:
                raise SqlError("Place the caret inside a SQL statement.")
            start, end = bounds
            return _QueryInput(document[start:end], "", start, end)
        if editor.selection.is_empty:
            return _QueryInput(document, self._dbt_query_path, 0, len(document))
        start, end = sorted(self._query_selection())
        cte = selected_cte_query(document, start, end, dialect=dialect, dbt=editor.dbt_template)
        if cte is not None:
            # A positionless failure in a multi-CTE selection identifies only its target.
            if start < cte.declaration[0] and cte.declaration[1] <= end:
                start, end = cte.declaration
            path = self._dbt_query_path if cte.needs_render and not cte.edits else ""
            return _QueryInput(cte.sql, path, start, end, cte)
        # A fragment cannot borrow a complete model's compiled artifact.
        path = self._dbt_query_path if start == 0 and end == len(document) else ""
        return _QueryInput(document[start:end], path, start, end)

    @on(Button.Pressed, "#run-statement")
    def action_run_statement(self) -> None:
        if not self.function_mode and self.editor.file_format == "sql":
            self.action_run(at_caret=True)

    def action_run(self, paged_read: bool | None = None, *, at_caret: bool = False) -> None:
        """Execute editor SQL/Jinja only; toolbar actions have a separate dispatcher."""
        if self._modal_open() or self.query_one(AssistantSlot).has_focus_within:
            return
        if self._lineage_owns_input():
            return
        if self.function_mode:
            if paged_read is None:
                self.function_editor.action_preview()
            return
        if not self._can_query_workspace():
            return
        picker = self.query_one("#source-select", Select)
        if picker.expanded:
            if picker.has_focus_within:
                self.editor.focus(scroll_visible=False)
            picker.expanded = False
        if self._sqlite_project:
            if paged_read is not None:
                self._set_status("Native Run needs a native connection. Use Preview SQL on the SQLite dbt target.")
            else:
                self._preview_dbt_query(self._opened_singular_test(), at_caret=at_caret)
            return
        if self._workspace_key.startswith("dbt:"):
            if self._project_link_available:
                self.action_project_connection()
            else:
                self._set_status("No native SQL connection. Check the project's dbt profile and target in Project Home.")
            return
        dbt_home = self._dbt_home
        dbt_preview = self._dbt_preview_key()
        try:
            query = self._selected_query(at_caret=at_caret)
        except SqlError as exc:
            self._set_status(f"Not executed · {exc}")
            return
        if query.cte is not None:
            paged_read = True
        page, revision = self._document_identity, self.editor.draft_revision
        submitted_document = self.editor.text if self.session.ai_auto_document_pages and not self._dbt_file else None
        receipt = self.dreams.capture()

        def publish(source: DataSource, outcomes: list[RunOutcome]) -> None:
            self.dreams.native(receipt, source, outcomes)
            self._publish_run(source, outcomes, query, page, revision, submitted_document)

        self.submit_sql(self.session.source, "Query",
                        lambda source, stop: self.session.run_all(query.sql, paged_read=paged_read, cancel_event=stop,
                                                                  source=source, dbt_home=dbt_home, dbt_path=query.dbt_path,
                                                                  dbt_preview=dbt_preview, cte_name=query.render_cte_name),
                        publish, query_page=page)

    def submit_sql(self, source: DataSource, label: str, work: Callable[[DataSource, Event], T],
                   publish: Callable[[DataSource, T], None], *, reconnect: bool = True,
                   query_page: str | None = None) -> None:
        """One owner from liveness check through driver completion (including Cancel).

        Only a failed *pre-dispatch* check may continue on a new connection.
        Never replay a driver call: even a failed read can have side effects.
        """
        if self.refuse_busy(label):
            return
        target = self.session.source_key(source.id)
        workspace_source = self.session.source
        page = self._document_identity
        function = self.function_editor._draft_identity if self.function_mode else None

        def connected(built: DataSource | None) -> None:
            if built is None:
                return
            self._source_added(built, activate=source is workspace_source)
            if (self.session.source_key(built.id) != target or self._document_identity != page
                    or (self.function_editor._draft_identity if self.function_mode else None) != function):
                self._set_status(f"{label} not started · target changed while connecting")
                return
            self.submit_sql(built, label, work, publish, reconnect=False, query_page=query_page)

        if (reconnect and self._connection_progress is not None and self._connection_target == source.id
                and self._connection_progress.can_continue):
            # A startup/explicit connection is already in flight. Attach the
            # latest submission instead of opening the same connection twice.
            self._after_connect = connected
            return
        self._cancel_connection()
        for palette in self.query(CommandPalette):
            palette.cancel_ai()

        def finished(result: QueryResult[T]) -> None:
            current = query_page is None or self._workspace_query is not None
            if query_page is not None:
                self._set_query_activity(None)
            if self._closing or not self.is_running:
                return
            self._refresh_header()
            if not current:
                return
            if isinstance(result, QueryFailed):
                self._set_status(result.message)
            elif isinstance(result, QueryCompleted):
                publish(source, result.value)
            elif result is QueryNotStarted.CANCELLED:
                self._set_status(f"{label} cancelled before execution")
            elif reconnect and (query_page is None or page == self._document_identity):
                self.reconnect_source(source.id, connected)
            else:
                self._set_status(f"{label} not started · connection unavailable")

        work_finished = self._query_runner.start(source, label, work, finished)
        self._refresh_header()
        if query_page is not None:
            self._set_query_activity(query_page)
            self._set_status(f"{shortcut(self, 'cancel_operation')} to cancel · {source.display}")
        else:
            self._set_status(f"{label} · {source.display} · {shortcut(self, 'cancel_operation')} to cancel")
        self.run_worker(work_finished, name=label, group="query", exit_on_error=False)

    @on(Button.Pressed, "#query-cancel")
    def _cancel_query_clicked(self) -> None:
        if self._workspace_query is not None:
            self.action_cancel_operation()

    def action_cancel_operation(self) -> None:
        if self._connection_progress is not None:
            self._cancel_connection()
            self._set_status("Connection cancelled · nothing executed")
        elif (task := self._dbt_query_task) is not None:
            if not task.done() and not task.cancelling():
                self._set_status("Waiting for the dbt process to finish")
                task.cancel()
                self._refresh_query_feedback()
        elif label := self._query_runner.cancel():
            self._set_status(f"{label} cancellation requested · waiting for the driver")
            if self._running_query is not None:
                self._refresh_query_feedback()
        else:
            self.action_cancel_dbt_run()

    @on(Button.Pressed, "#refresh-schema")
    def action_refresh_schema(self) -> None:
        if self._workspace_key.startswith("dbt:"):
            if not self.refuse_busy("Refresh project schema"):
                self._refresh_dbt_destination()
        else:
            self._refresh_catalog(self.session.source)

    def action_refresh_pg_schema(self) -> None:
        from .catalog import PgSchemaRefreshScreen

        source = self.session.source
        if self._modal_open() or source.kind != "postgres-live" or not self.session.source_connected():
            return

        def selected(namespace: str | None) -> None:
            if namespace is not None and self.session.source is source and not self._closing:
                self._refresh_catalog(source, namespace)

        self.push_screen(PgSchemaRefreshScreen(source.default_schema or ""), selected)

    def _refresh_catalog(self, source: DataSource, namespace: str | None = None) -> None:
        def refreshed(source: DataSource, _: None) -> None:
            if self.session.source is not source:
                return
            self._schema_updated(source)
            self._set_status(f"Schema refreshed · {len(source.datasets)} tables"
                             + (f" · {self.session.metadata_cache_warning}" if self.session.metadata_cache_warning else ""))

        self.submit_sql(source, "Schema refresh", lambda live, stop: self.session.reload_schema(live, namespace=namespace),
                        refreshed, reconnect=namespace is None)

    @on(Button.Pressed, "#query-jump")
    def action_go_to_run_error(self) -> None:
        if not self.function_mode and self.editor.has_run_highlight:
            self._focus_editor(full=True)
            self.editor.reveal_run_error(move_caret=True)

    def _clear_run_error(self) -> None:
        self.editor.clear_run_highlight()

    def _locate_run_error(self, outcome: RunOutcome, query: _QueryInput, page: str, revision: int,
                          operation: str = "Run") -> str:
        diagnostic = outcome.diagnostic
        if diagnostic is None:
            return ""
        generated = ""
        mapped = None
        if (query.cte is not None and (diagnostic.exact or diagnostic.line_only)
                and diagnostic.start is not None and diagnostic.end is not None):
            mapped = query.cte.editor_span(diagnostic.start, diagnostic.end)
            if mapped is None:
                row, column = line_column(query.sql, diagnostic.start)
                generated = (f"Generated CTE SQL line {row}. " if diagnostic.line_only else
                             f"Generated CTE SQL line {row}, column {column}. ")
        if (self._document_identity != page or self.editor.draft_revision != revision or self.function_mode):
            return generated + f"Editor changed since {operation}; location not shown."
        if mapped is not None:
            start, end = mapped
            exact, target = diagnostic.exact, "template error" if diagnostic.line_only else "error"
        elif query.cte is not None:
            # The appended SELECT and errors without a position only identify the chosen CTE.
            start, end, exact = query.start, query.end, False
            target = "selected CTE (generated SQL)"
        elif diagnostic.start is not None and diagnostic.end is not None:
            start, end = query.start + diagnostic.start, query.start + diagnostic.end
            exact = diagnostic.exact
            target = "template error" if diagnostic.line_only else "error" if exact else "failed statement"
        else:
            return "Editor location unavailable."
        row, column = self.editor.mark_run_error(start, end, exact=exact)
        if exact:
            location = f"{target} · editor line {row + 1}, column {column + 1}"
        else:
            last, _ = self.editor._doc().get_location_from_index(max(start, end - 1))
            lines = f"line {row + 1}" if last == row else f"lines {row + 1}–{last + 1}"
            location = f"{target} · editor {lines}"
        return f"{generated}At {operation}: {location}"

    def _publish_run(self, source: DataSource, outcomes: list[RunOutcome], query: _QueryInput,
                     page: str, revision: int, submitted_document: str | None) -> None:
        if self.session.source is not source:
            return
        foreground = page == self._document_identity and not self.function_mode
        if foreground:
            self._clear_run_error()
        failed = outcomes[-1]
        if failed.error and (location := self._locate_run_error(failed, query, page, revision)):
            # Keep the coordinates with the historical result, not a live link into a later draft.
            outcomes[-1] = replace(failed, error=f"{failed.error}\n{location}")
        outcome = outcomes[0]
        self._render_results(outcome)
        # Executing a query always reveals Results, even if the output pane was closed.
        if foreground:
            self.set_pane("results", True)
        self._refresh_history()
        # Rollback or a partially successful document may also change tables.
        self._schema_updated(source)
        if outcomes[-1].error:
            status = outcomes[-1].status
        else:
            # Each result tab already shows its statement's execution summary.
            status = "Ready" if foreground else "Query finished"
            if len(outcomes) > 1:
                status = f"{len(outcomes)} results"
            if not self.pane_visible("results"):
                status += r" · \results to show details"
        self._set_status(status)
        if self.session.workspace_error:
            self.notify(self.session.workspace_error, title="History could not be saved", severity="error", timeout=15)
        self._open_data_tabs(outcomes[1:], select_error=foreground)
        if foreground and self.pane_visible("results"):
            self.workspace_layout.show_output()
        if foreground and self.editor.has_run_highlight:
            # Opening Results can shrink the editor viewport.
            self.call_after_refresh(self.editor.reveal_run_error)
        if (submitted_document is not None and not outcomes[-1].error and self.session.ai_auto_document_pages
                and not self._closing and page and (not foreground or self.editor.draft_revision == revision)):
            self.query_one(PageDetails).generate_background(page_id=page, submitted_document=submitted_document)

    def action_explain(self) -> None:
        """Inspect an estimate for the selected SQL or current draft."""
        if self.function_mode or self._modal_open() or self.query_one(AssistantSlot).has_focus_within:
            return
        if not self._can_query_workspace():
            return
        source = self.session.source
        if source.dialect != "postgres" or not self.session.source_connected():
            self._set_status("Connect to PostgreSQL to inspect query plans.")
            return
        try:
            query = self._selected_query()
        except SqlError as exc:
            self._set_status(f"Not explained · {exc}")
            return
        dbt_home, page = self._dbt_home, self._document_identity
        dbt_preview = self._dbt_preview_key()
        self.palette.close()
        revision = self.editor.draft_revision

        def plan(target, stop):
            try:
                return self.session.explain_query(target, query.sql, dbt_home=dbt_home, dbt_path=query.dbt_path,
                                                  dbt_preview=dbt_preview, cte_name=query.render_cte_name, cancel_event=stop)
            except ExplainQueryError as exc:
                return exc.outcome

        def publish(target, result):
            if isinstance(result, RunOutcome):
                if self.session.source is not target:
                    return
                self._clear_run_error()
                location = self._locate_run_error(result, query, page, revision, "Explain")
                self._set_status(f"Not explained · {result.error}" + (f" · {location}" if location else ""))
            else:
                self._publish_query_plan(target, page, result)

        self.submit_sql(source, "Explain query", plan, publish, reconnect=False)

    def _publish_query_plan(self, source: DataSource, page: str, result: dict) -> None:
        if self.session.source is not source or self._document_identity != page or self.function_mode:
            self._set_status("Plan discarded · query target changed")
            return
        tabs = self.query_one("#result-tabs", TabbedContent)
        if self._plan_tree is None:
            self._plan_tree = PlanTree(Text("Estimated plan"), id="plan-tree")
            tabs.add_pane(TabPane("Plan", self._plan_tree, id="tab-plan"), before="tab-sql")
        tree = self._plan_tree

        def reveal() -> None:
            if self._plan_tree is not tree or self.session.source is not source:
                return
            tree.show_plan(result, source_key=self.session.source_key(), source_label=source.id)
            self._results_closed = False
            tabs.active = "tab-plan"
            self._fit_result_tabs()
            self.workspace_layout.show_output()
            self._set_status("Plan withheld · output limit exceeded" if result["truncated"] else
                             "Imported actual plan · local data · origin unverified" if result.get("imported_actual") else
                             "Estimated plan · query not executed")
            if not self._modal_open():
                tree.focus()

        self.call_after_refresh(reveal)

    def action_compile(self) -> None:
        """Render dbt Jinja and expand local functions without executing SQL."""
        if self.function_mode or self._modal_open() or self.query_one(AssistantSlot).has_focus_within:
            return
        if not self._can_query_workspace():
            return
        if self.refuse_busy("SQL preview"):
            return
        self.palette.close()
        outcome = self.session.compile(self.editor.text, dbt_home=self._dbt_home, dbt_path=self._dbt_query_path,
                                       dbt_preview=self._dbt_preview_key())
        self._set_error(outcome.error)
        self._set_status(outcome.status)
        if not outcome.ok:
            return
        self._set_sql(outcome.sql)
        self._show_tab("tab-sql")

    def action_add_source(self, *, clone: bool = False) -> None:
        """Open the add-source modal; the built source registers on `Add`."""
        if not self._modal_open():
            self.open_source_form(_SourceAction.CLONE if clone else _SourceAction.ADD)

    def open_source_form(self, action: _SourceAction | str) -> None:
        """Open a connection form without switching to or connecting its target."""
        mode = _SourceAction(action)
        if self.refuse_busy("Manage connections"):
            return
        templates = None if mode is _SourceAction.ADD else self.session.connection_templates()
        if templates is not None:
            if not templates:
                self._set_status("No configured connections.")
                return
            self._cancel_connection()
        self.palette.close()
        edit = mode is _SourceAction.EDIT
        self.push_screen(AddSourceModal(self.session, templates=templates, edit=edit),
                         self._source_edited if edit else self._source_added)

    def _reconnect_active_source(self) -> None:
        if not self._modal_open() and not self.session.source_connected():
            self.reconnect_source(self.session.active_id, self._source_added)

    @on(events.Click, "#dbt-destination, #compact-dbt-target")
    def _click_dbt_target(self, event: events.Click) -> None:
        if event.button == 1:
            self.action_dbt_target()

    def action_dbt_target(self) -> None:
        if not self._dbt_action_allowed("Switch dbt target"):
            return
        if not self.session.dbt_project_dir:
            self._set_status("Open a dbt project home first.")
            return
        self.palette.close()
        _dbt_sym("ProjectTargets")(self).choose()

    def action_project_connection(self) -> None:
        if self._project_link_available and self._dbt_action_allowed("Link connection"):
            _dbt_sym("ProjectTargets")(self).link(self._destination_target)

    def _edit_target_protection(self) -> None:
        if self._modal_open() or self.refuse_busy("Edit execution protection"):
            return
        session = self.session
        origin, source, target = self._workspace_key, session.source, self._destination_target
        native = session.native_destination() if (source.dialect == "postgres" and not origin.startswith("dbt:")
                                                  and (source.postgres or session.saved_source_profile(source.id))) else ""
        def saved(values: tuple[bool | None, bool | None] | None) -> None:
            if values is None or session.source is not source or self._workspace_key != origin:
                return
            if target is not None:
                try:
                    target.verify_profile()
                except DbtError:
                    self._refresh_dbt_destination()
                    self._set_status("Profile changed. Review the destination and protection again.")
                    return
            native_flag, dbt_flag = values
            self._capture_workspace()
            states = deepcopy(session.workspace["source_workspaces"])
            outputs = dict(session.workspace["protected_dbt_outputs"])
            if native_flag is not None:
                states[origin]["native_protected"] = native_flag
            if target and dbt_flag is not None:
                if dbt_flag:
                    outputs[target.protection_key] = True
                else:
                    outputs.pop(target.protection_key, None)
            previous = session.workspace
            if not self.save_workspace(source_workspaces=states, protected_dbt_outputs=outputs, **self._workspace_snapshot):
                # A failed save must not silently *disable* a previously active guard.
                if previous["source_workspaces"].get(origin, {}).get("native_protected"):
                    states[origin]["native_protected"] = True
                session.stage_workspace(source_workspaces=states,
                                        protected_dbt_outputs={**outputs, **previous["protected_dbt_outputs"]})
            self._show_destinations()

        self.push_screen(ProtectionScreen(native, target, native_protected=session.native_protected(),
                                          dbt_protected=bool(target and target.protection_key in
                                                             session.workspace["protected_dbt_outputs"])), saved)

    def reconnect_source(
        self, source_id: str, connected: Callable[[DataSource | None], None],
        *, prompt_for_credentials: bool = True,
    ) -> None:
        """Reconnect a saved target with bounded progress and stale-target guards."""
        self._sync_source_select()
        self._cancel_connection()
        profile = self.session.saved_source_profile(source_id)
        if self.refuse_busy("Connect data source"):
            return
        self.palette.close()
        if self._dbt_ext is not None and _dbt_sym("reconnect_profile")(self, source_id, connected, prompt=prompt_for_credentials):
            return
        missing_credentials = profile is not None and profile.get("credentials_missing")
        if profile is None or missing_credentials:
            self._set_status("Saved credentials are unavailable. Re-enter them to reconnect." if missing_credentials else
                             "This source is disconnected. Add its connection details to reconnect.")
            if prompt_for_credentials:
                self.push_screen(AddSourceModal(self.session, profile=profile), connected)
            return
        profile = deepcopy(profile) if profile is not None else None
        generation = self._connection_generation
        source = self.session.source
        target_source = self.session.sources.get(source_id)
        # Closing a transient screen must not unmount and cancel the worker.
        screen = self.screen_stack[0]

        def valid() -> bool:
            return (not self._closing and generation == self._connection_generation
                    and self.session.source is source and screen.is_mounted
                    and self.session.sources.get(source_id) is target_source)

        def completed(built: DataSource) -> None:
            callback = self._after_connect
            self._connection_progress = self._connection_target = self._after_connect = None
            if callback is not None:
                callback(built)

        def failed(message: str) -> None:
            self._connection_progress = self._connection_target = self._after_connect = None
            self._set_status(message)

        progress = ConnectionProgress(
            saved_source_label(profile=profile),
            lambda: build_saved_source(self.session, profile=profile),
            completed, valid=valid, failed=failed,
        )
        self._connection_progress = progress
        self._connection_target = source_id
        self._after_connect = connected
        self._set_status(f"Connecting · {shortcut(self, 'cancel_operation')} to cancel")
        screen.mount(progress)

    def _cancel_connection(self) -> None:
        self._connection_generation += 1
        if self._connection_progress is not None:
            self._connection_progress.cancel()
            self._connection_progress = None
        self._connection_target = self._after_connect = None

    def action_toggle_results(self) -> None:
        """`\\results` — show or hide the results pane."""
        self._toggle_pane("results")

    def action_toggle_sql(self) -> None:
        """`\\sql` — show or hide the SQL pane."""
        self._toggle_pane("sql")

    def action_toggle_history(self) -> None:
        """`\\history` — show or hide the history pane."""
        self._toggle_pane("history")

    def action_toggle_schema(self) -> None:
        """`\\schema` — show or hide the schema pane."""
        self._toggle_pane("schema")

    def _toggle_pane(self, name: str) -> None:
        if self._modal_open():
            return
        self.palette.close()
        visible = self.toggle_pane(name)
        if visible is not None:
            self._set_status(f"{self.PANE_TITLES[name].lower()} {'shown' if visible else 'hidden'}")

    def action_settings(self) -> None:
        """`\\settings` — open the full-screen settings menu."""
        if self._modal_open():
            return
        self.palette.close()
        self.push_screen(SettingsScreen(self))

    def action_example_project(self) -> None:
        if (self._closing or self._modal_open() and not isinstance(self.screen, SetupGuide)
                or self.refuse_busy("Load example project")):
            return
        self.palette.close()

        def selected(choice: tuple[str, bool] | None) -> None:
            if choice is None or self._closing:
                return
            backend, enable_dbt = choice
            if backend == "sqlite":
                self.push_screen(_dbt_sym("DbtSetupScreen")(self, example="sqlite"), self._dbt_setup_completed)
                return

            def connected(source: DataSource | None) -> None:
                if self._closing:
                    if source is not None:
                        release_source(source)
                    return
                self._source_added(source)
                if isinstance(self.screen, SetupGuide):
                    self.screen._draw()
                if enable_dbt and source is not None and self.session.source is source:
                    self.push_screen(_dbt_sym("DbtSetupScreen")(self, example="postgres"), self._dbt_setup_completed)

            self.push_screen(AddSourceModal(self.session, backend="postgres", pagila=True), connected)

        self.push_screen(ExampleProject(), selected)

    def action_remove_project(self) -> None:
        key = self._workspace_key
        if not key.startswith("dbt:") or self._modal_open() or self.refuse_busy("Remove project") or self.runs.busy:
            return
        source = self.session.source

        def removed(confirmed: bool | None) -> None:
            if not confirmed or self._closing or self.session.source is not source or self.refuse_busy("Remove project"):
                return
            if not self._finish_yaml_edit():
                return
            self._prepare_workspace_switch()
            if self.session.workspace_error:
                return
            fallback = next(name for name in self.session.sources if name != source.id)
            self._cancel_connection()
            if not self.update_settings(source=fallback):
                return
            self._load_source_workspace()
            if self.session.workspace_error:
                return
            try:
                self.session.remove_project_bookmark(key)
            except ValueError as exc:
                self._report_workspace_save(str(exc))
                return
            self._workspace_outputs.pop(key, None)
            with self.prevent(Select.Changed):
                self.query_one("#source-select", Select).set_options(self._source_options())
            self._sync_source_select()
            self._set_status("Project removed from list · files, database and saved drafts kept")

        self.push_screen(_dbt_sym("DbtRemoveProjectScreen")(self.session.dbt_project_dir), removed)

    def action_setup_guide(self, *, welcome: bool = False) -> None:
        if self._closing or not self._workspace_ready or self._modal_open() or self.refuse_busy("Setup guide"):
            return
        if self._connection_progress is not None:
            self._set_status("Setup unavailable while connecting. Finish or cancel the connection first.")
            return
        self.palette.close()

        def closed(status: str | None) -> None:
            if not self._closing and status in {"skipped", "completed"}:
                self.update_settings(setup_guide=status)

        self.push_screen(SetupGuide(self, welcome=welcome), closed)

    def use_setup_source(self, source_id: str, use: Callable[[DataSource], None]) -> None:
        """Reuse an open handle or confirm a reconnect before selecting a target."""
        if self._closing or self.refuse_busy("Use existing data source"):
            return
        if self.session.source_connected(source_id):
            use(self.session.sources[source_id])
            return
        try:
            profile = self.session.setup_reconnect_profile(source_id)
        except ConnectionEditError as exc:
            self.notify(str(exc), severity="warning")
            return

        def connected(source: DataSource | None) -> None:
            if source is None:
                return
            if self._closing:
                release_source(source)
                return
            self._source_added(source, activate=False)
            use(source)

        if self._dbt_ext is None or not _dbt_sym("reconnect_profile")(self, source_id, connected, prompt=True):
            self.push_screen(AddSourceModal(self.session, profile=profile, fixed_target=True), connected)

    def open_setup_action(self, action: str, refresh: Callable[[], None]) -> None:
        """Keep the current step underneath its normal source, project or settings form."""
        guide = self.screen
        if not isinstance(guide, SetupGuide) or self._closing or self.refuse_busy("Setup"):
            return

        def resumed(_=None) -> None:
            if not self._closing and self.screen is guide:
                refresh()

        def created(result: Any | None) -> None:
            if result is None:
                resumed()
            elif not self._closing and self.screen is guide:
                self._dbt_setup_completed(result)

        def connect(backend: str) -> None:
            def added(source: DataSource | None) -> None:
                if self._closing:
                    if source is not None:
                        release_source(source)
                    return
                self._source_added(source)
                if guide.welcome and source is not None and self.session.source is source and self.screen is guide:
                    guide.dismiss("completed")
                    self._focus_editor()
                else:
                    resumed()

            self.push_screen(AddSourceModal(self.session, backend=backend), added)

        if action in {"postgres", "d1", "parquet"}:
            connect(action)
        elif action in {"try", "project", "dbt-home", "dbt-new"} and self._dbt_ext is None:
            self._set_status(_DBT_MISSING_HINT)
            resumed()
        elif action == "try":
            self.push_screen(_dbt_sym("DbtSetupScreen")(self, example="sqlite", trial=True), created)
        elif action == "project":
            def opened(root: Path | None) -> None:
                if root is None or self._closing or self.screen is not guide:
                    return
                bookmark = project_bookmark(root)
                key = bookmark["id"]
                self._capture_workspace()
                if not self._dbt_workspace_settings(source_key=key, bookmark=bookmark,
                                                    dbt_project_dir=str(root), dbt_enabled=True):
                    return
                if not self.select_source(key):
                    return
                guide.dismiss("completed")
                self.show_dbt_explorer("dbt-panel-files")
                if not self._document_identity:
                    self.action_new_query()
                else:
                    self._focus_editor()

            self.push_screen(_dbt_sym("OpenDbtProject")(), opened)
        elif action == "existing-source":
            choices = self.session.setup_source_options()
            if choices:
                def selected(source: DataSource) -> None:
                    self.select_source(source.id)
                    resumed()

                def chosen(source_id: str | None) -> None:
                    if source_id is not None and self.screen is guide:
                        self.use_setup_source(source_id, selected)

                self.push_screen(SetupSourceScreen(choices, self.session.active_id), chosen)
        elif action == "example":
            self.action_example_project()
        elif action == "page-name" and not self.function_mode and self._dbt_file is None:
            origin = self._workspace_key, self._document_identity
            details = self.query_one(PageDetails)
            previous = details.values()["title"]

            def named(title: str | None) -> None:
                if title is not None and not self._closing:
                    values = details.values()
                    if origin != (self._workspace_key, self._document_identity) or values["title"] != previous:
                        self.notify("The active page or its name changed. Reopen the name field.", severity="warning")
                    elif title != previous:
                        self._capture_workspace()
                        self.save_workspace(page_details={**values, "title": title}, **self._workspace_snapshot)
                resumed()

            self.push_screen(GuidePageName(previous), named)
        elif action == "dbt-enable":
            self.set_dbt_enabled(not self.session.dbt_enabled)
            resumed()
        elif action == "dbt-home" and self.session.dbt_enabled:
            def linked(home: str | None) -> None:
                if home and not self._closing:
                    self.show_dbt_explorer()
                resumed()

            self.push_screen(_dbt_sym("DBTScreen")(self), linked)
        elif action == "dbt-new":
            self.push_screen(_dbt_sym("DbtSetupScreen")(self), created)
        elif action == "rows":
            self.push_screen(DefaultRowsScreen(self), resumed)
        elif action == "provider":
            self.push_screen(AIProviderScreen(self), resumed)
        else:
            menu = {"panes": "menus", "theme": "theme", "keys": "keys", "ai-permissions": "ai_permissions"}.get(action)
            if menu:
                self.push_screen(SettingsScreen(self, menu=menu), resumed)

    def action_new_dbt_project(self) -> None:
        if self._dbt_ext is None:
            self._set_status(_DBT_MISSING_HINT)
            return
        if isinstance(self.screen, SetupGuide):
            self.screen.open_step_action("dbt-new")
            return
        if self._modal_open() or self.refuse_busy("Set up a dbt project"):
            return
        self.palette.close()
        self.push_screen(_dbt_sym("DbtSetupScreen")(self), self._dbt_setup_completed)

    def _dbt_setup_completed(self, result: Any | None) -> None:
        if result is None or self._closing:
            return
        if not self.select_source(result.source_id):
            self.notify("Project linked. Select its workspace to open it.")
            return
        if isinstance(self.screen, SetupGuide):
            self.screen.dismiss("completed")
        self._sync_dbt_availability()
        self.dbt_authoring.invalidate()
        self.show_dbt_explorer("dbt-panel-files")
        if result.example:
            self.open_dbt_file(result.home, "README.md")
        if not result.example or result.trial:
            self.action_new_query()
        if result.trial and not result.draft_exercise:
            self._dbt_query_one("FirstQueryHint").start(self)
            self._sync_query_toolbar()
        self._set_status("dbt project created · nothing executed")

        def ready(_: None = None) -> None:
            if self._closing or self.session.active_id != result.source_id or self._dbt_home != result.home:
                return
            if result.draft_exercise:
                self.ai_panel.new_chat(self.dbt_model_chat_target("models/marts"), draft=result.draft_exercise)
            if result.offer_git:
                self.diff_controller.open_init_git(result.home, reason=(
                    "Keep an initial commit so you can compare your work. Use Alt+G to create a branch before editing."
                ))

        # The setup guide can be the current message pump, but it has just been
        # dismissed. Let the app own the provider and Git result callbacks.
        if not self.session.active_ai_provider and (not result.trial or result.draft_exercise):
            self.call_later(self.push_screen, AIProviderScreen(self, project_setup=True), ready)
        elif result.offer_git or result.draft_exercise:
            self.call_later(ready)

    def action_fn(self) -> None:
        """Open a searchable library without replacing the active editor."""
        if self._modal_open():
            return
        if not self.session.pane_visibility["schema"] and not self.update_settings(panes={"schema": True}):
            return
        self._function_pick = self._function_pick_snapshot()
        for palette in self.query(CommandPalette):
            palette.close()
        self.set_pane("schema", True)
        self.query_one("#explorer-tabs", TabbedContent).active = "tab-functions"
        source_id = self.function_editor.source_id if self.function_mode else self.session.active_id
        explorer = self.query_one(FnExplorer)
        explorer.show_functions(self.session.functions_for(source_id))
        self.call_after_refresh(explorer.focus_search)

    @property
    def _dbt_home(self) -> str:
        if not self.session.dbt_enabled:
            return ""
        return self._dbt_file["project_dir"] if self._dbt_file else self.session.dbt_project_dir

    @property
    def _dbt_views(self) -> dict:
        views = self._active_page().get("dbt_views", {})
        return views if views.get("project_dir") == self._dbt_home else {}

    def _dbt_preview_key(self) -> str | None:
        views = self._active_page().get("dbt_views", {})
        if not views or views["sql"] == views["jinja"] or not (self.session.dbt_enabled or views.get("artifact_key")):
            return None
        text = self.editor.text
        if text != views["sql"] and has_query_jinja(text, dialect=self.session.dialect, dbt_file=bool(self._dbt_file)):
            return None
        # Keep stale views recognizable so previously rendered SQL cannot bypass validation.
        return views.get("artifact_key", "") if views["project_dir"] == self._dbt_home else "stale"

    @property
    def _dbt_query_path(self) -> str:
        # A SQL preview is already rendered, including any literal template markers it contains.
        if self._dbt_file and self.editor.text != self._dbt_views.get("sql"):
            return self._dbt_file["path"]
        return ""

    def _can_query_workspace(self) -> bool:
        return (bool(self._document_identity) and self.editor.file_format == "sql"
                and (not self._dbt_file or self.session.dbt_enabled))

    def _sync_dbt_availability(self) -> None:
        # Disabling dbt or changing the project can revoke the graph without a page load.
        leaving_graph = self.lineage.visible and self.query_one("#editor-slot").has_focus_within
        if self.lineage.is_open:
            self._sync_document_frame()
        if self._dbt_ext is not None:
            tabs = self.query_one(ExplorerTabs)
            if self.session.dbt_enabled:
                tabs.show_tab("tab-dbt")
            else:
                if tabs.active == "tab-dbt":
                    tabs.active = "tab-schema"
                if self._last_explorer_tab == "tab-dbt":
                    self._last_explorer_tab = "tab-schema"
                tabs.hide_tab("tab-dbt")
        self.runs.sync()
        if self._dbt_ext is not None:
            self._dbt_query_one("DbtExplorer").refresh_project()
        self._refresh_dbt_destination()
        if self._workspace_ready and not self._workspace_key.startswith("dbt:"):
            self._refresh_tree()
        self._sync_dbt_controls()
        if leaving_graph and not self.lineage.visible and not self._modal_open():
            self._focus_editor()
        self._review_check_pending = bool(self._dbt_home)
        if self._review_check_pending and self._startup_connection_started:
            self.call_after_refresh(self._check_workspace_review)
        self._refresh_repo_formatting(announce=True)
        self.workspace_layout.apply()

    def _check_workspace_review(self) -> None:
        if (not self._review_check_pending or not self._startup_connection_started
                or self._closing or self._modal_open()):
            return
        self._review_check_pending = False
        self.diff_controller.check_orphaned_on_open(self._dbt_home)

    @property
    def _sqlite_project(self) -> bool:
        return (self._workspace_key.startswith("dbt:") and self.session.dbt_enabled
                and self._destination_target is not None and self._destination_target.adapter == "sqlite")

    def _set_dbt_destination(self, target: Any | None, *, link_postgres: bool = False, resolved: bool = True) -> None:
        self._destination_resolved = resolved
        self._destination_target = target
        available = self._workspace_key.startswith("dbt:") and link_postgres
        if self._project_link_available != available:
            self._project_link_available = available
            select = self.query_one("#source-select", Select)
            with self.prevent(Select.Changed):
                select.set_options(self._source_options())
                select.value = self.session.active_id
        self._sync_query_toolbar()

    @on(Button.Pressed, "#dbt-refresh")
    def _refresh_dbt_destination(self) -> None:
        self._destination_request += 1
        request = self._destination_request
        previous = self._destination_target
        self._set_dbt_destination(None, resolved=False)
        source, workspace = self.session.source, self._workspace_key
        project_only = workspace.startswith("dbt:")
        home = self.session.dbt_project_dir if self.session.dbt_enabled else ""
        if project_only:
            source.datasets = {}
            source.default_schema = None
            source.server_version = ""
            self._project_catalog_note = "Reading project schema…" if home else "Enable dbt to read this project's schema."
            self.session.refresh_schema()
            self._schema_updated(source)
        if not home:
            if previous is not None:
                self.dreams.revoke()
            return
        settings = self.session.dbt_target_settings(home)
        project_dialect = self.session.workspace["source_workspaces"].get(workspace, {}).get("dbt_dialect")

        def resolve():
            project = _dbt_sym("DbtFiles")(home)
            target = settings.resolve(project.root, project.config)
            link_postgres = (target.adapter == "postgres" if target else
                             not project.config_error and ("profile" not in project.config or project_dialect == "postgres"))
            catalog = None
            note = "No native schema. Link a native connection or select a local SQLite dbt target."
            if project_only and target is not None and target.adapter == "sqlite":
                try:
                    catalog = _dbt_sym("read_sqlite_catalog")(project.root, target)
                    if _dbt_sym("sqlite_catalog_identity")(project.root, target) != catalog.identity:
                        raise DbtError("The SQLite project changed while reading its schema. Refresh schema again.")
                except DbtError as exc:
                    catalog = None
                    note = str(exc)
                else:
                    note = "No tables or views in this SQLite dbt target. Build a model to create its relation."
            return target, link_postgres, catalog, note

        async def read_profile():
            try:
                target, link_postgres, catalog, note = await asyncio.to_thread(resolve)
            except (DbtError, OSError):
                target, link_postgres, catalog = None, False, None
                note = "Cannot read the dbt target. Check Project Home and profiles.yml."
            if (request != self._destination_request or self._closing or self.session.source is not source
                    or workspace != self._workspace_key or not self.session.dbt_enabled
                    or home != self.session.dbt_project_dir or settings != self.session.dbt_target_settings(home)):
                return
            if previous != target:
                self.dreams.revoke()
            self._set_dbt_destination(target, link_postgres=link_postgres)
            if project_only:
                self._project_catalog_note = note
                if target and target.adapter in {"sqlite", "postgres", "duckdb"}:
                    source.dialect = self.session.dialect = target.adapter
                if catalog is not None:
                    source.datasets = catalog.datasets
                    source.default_schema = catalog.default_schema
                    source.server_version = f"SQLite catalog reader {catalog.server_version}; dbt runtime version unknown"
                self.session.refresh_schema()
                self._schema_updated(source)
                self._refresh_header()
                self.ai_panel.target_changed()
        self.run_worker(read_profile, group="destination", exclusive=True, exit_on_error=False)

    def _show_destinations(self) -> None:
        self._sync_run_hint()

    def _sync_run_hint(self) -> None:
        self.query_one(RunSplitButton).empty_selection = self.editor.selection.is_empty
        execution_destinations(self)
        self._show_run_shortcut()

    def _sync_statement(self, split: RunSplitButton) -> None:
        can_query = (not self.function_mode and self._can_query_workspace() and
                     (not self._workspace_key.startswith("dbt:") or self._sqlite_project))
        self.query_one("#run-statement").display = bool(
            can_query and split.statement_available(self) and self._workspace_query is None)

    def _query_modes(self) -> tuple[str, ...]:
        if self.function_mode or not self._document_identity:
            return ()
        modes = []
        project = self._workspace_key.startswith("dbt:")
        if project and (not self._destination_resolved or self._destination_target is None and not self._project_link_available):
            return ()
        if self._can_query_workspace() and (not project or self._project_link_available):
            modes.append("sql")
            if self.session.dialect == "postgres" and not project:
                modes.append("explain")
        home = self.session.dbt_project_dir if self.session.dbt_enabled else ""
        if not home:
            return tuple(modes)
        link = self._dbt_file
        model = link and link["project_dir"] == home and self.is_dbt_model(link["path"])
        sql = self.editor.file_format == "sql"
        if self._sqlite_project and self._opened_singular_test():
            modes.extend(("dbt-build-test", "dbt-test-file", "dbt-query") if self.editor.selection.is_empty else (
                "dbt-query", "dbt-build-test", "dbt-test-file"))
            modes.append("dbt-selection")
        else:
            if not model:
                if self._sqlite_project and sql and (self.editor.text.strip() or self._dbt_query_one("FirstQueryHint").display):
                    modes.append("dbt-query")
                modes.append("dbt-selection")
            if not model or sql:
                modes.extend(("dbt-preview", "dbt-compile") if self._sqlite_project else ("dbt-compile", "dbt-preview"))
            if model and sql:
                modes.append("dbt-preview-cte")
        # Scopes can also open a model picker from a test, README or scratch page.
        modes.extend(MODEL_MODES)
        modes.extend(("dbt-run-full-refresh", "dbt-build-full-refresh"))
        if model:
            modes.append("dbt-selection")
        modes.extend(PROJECT_MODES)
        return tuple(modes)

    def _sync_query_toolbar(self) -> None:
        split = self.query_one(RunSplitButton)
        modes = self._query_modes()
        resolving = not modes and not self._destination_resolved and not self.function_mode
        split.sync(modes, self._run_context(), resolving=resolving)
        self._sync_run_enabled()
        self._sync_statement(split)
        self._sync_run_hint()
        self._sync_error_jump()
        self.query_one(DocumentView).display = (not self.function_mode and self.session.dbt_enabled
                                                and (self.editor.file_format == "sql" or self._can_edit_yaml()))
        self._sync_git_diff_toggle()
        self.query_one("#open-find", Button).disabled = not self.function_mode and self._yaml_form_page is not None
        self.query_one("#format-query", Button).disabled = (not self.function_mode and
                                                            (self.editor.file_format != "sql" or self.editor.read_only))
        self._sync_repo_formatting_ui()

    def _document_label(self) -> str:
        if self.function_mode:
            return "Function editor"
        if self._dbt_file:
            return Path(self._dbt_file["path"]).name
        if self._document_identity:
            return self._active_page().get("title") or "Query"
        return "Workspace"

    def _output_at_caret(self) -> str:
        """Only current, published output definitions can seed a direct trace."""
        if (not self._dbt_file or self.editor.file_format != "sql" or not self.dbt_authoring.current
                or self._dbt_preview_key() is not None or not self.is_dbt_model(self._dbt_file["path"])):
            return ""
        analysis = self.dbt_authoring._feedback.analysis
        start, end = sorted(self._query_selection())
        field = analysis.output_at(start)
        if not field or not field.definition:
            return ""
        if start != end and (start, end) != (field.definition.start, field.definition.end):
            return ""
        return field.column.name

    def _trace_output_column(self) -> None:
        self.lineage.open_column_trace(self._output_at_caret())

    def _investigate_selected(self) -> None:
        if self.session.dbt_enabled and not self._modal_open():
            self.action_runs()
            self.runs_panel.investigate_selected()

    def _query_action_items(self):
        """Stable IDs bind commands. Recompute availability after the menu closes."""
        busy = bool(self.session.busy)
        if self._connection_progress or self._query_runner.running or self._dbt_query_task is not None:
            query_task = self._dbt_query_task
            yield "cancel-query", "Cancel connection" if self._connection_progress else "Cancel query", (
                self._connection_progress is not None or self._query_runner.can_cancel
                or query_task is not None and not query_task.done() and not query_task.cancelling()), self.action_cancel_operation
        if self.function_mode or (self.editor.file_format == "sql" and not self.editor.read_only):
            yield "format-sql", "Format SQL", True, self.action_format_sql
        if self.function_mode:
            yield "query-sections", "Fold/Expand All", True, self._fold_all_clicked
            yield "problems", "Problems", True, self.action_dbt_problems
            return
        if self.editor.has_run_highlight:
            yield "go-to-run-error", "Go to query error", True, self.action_go_to_run_error
        can_navigate = not busy or self.session.busy == "AI context lookup running"
        yield "query-new", "New Query", can_navigate, self.action_new_query
        if self._document_identity:
            yield "dbt-close-file", "Close File", can_navigate, self.action_close_dbt_file
        if self._document_identity or self._open_pages or self.lineage.is_open:
            yield "close-all-tabs", "Close All Tabs", can_navigate, self.action_close_all_tabs
        yield "open-ai", "Ask AI", True, self.action_ai
        if self.session.dbt_enabled and self.session.dbt_project_dir:
            reason = self.runs_panel.investigation_unavailable()
            label = "Investigate failed test" + (f" · {reason}" if reason else "")
            yield "investigate-failure", label, not reason and not busy, self._investigate_selected
        sql = self.editor.file_format == "sql"
        project_only = self._workspace_key.startswith("dbt:")
        current_project = self.session.dbt_enabled and self._dbt_home == self.session.dbt_project_dir
        link = self._dbt_file if current_project else None
        if current_project:
            explorer = self._dbt_query_one("DbtExplorer")
            if self.session.dbt_project_dir:
                yield "dbt-project-actions", "Project Actions…", True, lambda: self._show_query_actions(explorer.project_action_items)
                yield "dbt-branch-compare", "Diff Baseline / Branch Compare…", True, self.diff_controller.open_branch_compare
                if not self.diff_controller.is_real_git_project():
                    yield "dbt-init-git", "Initialize Git Repository…", not busy, self.diff_controller.open_init_git
            else:
                yield "dbt-home", "Project Home…", not busy, explorer._home
        if link and self._opened_singular_test():
            yield "dbt-test-query", "Preview test query", not busy and not self.runs.busy, self.action_preview_test_query
            yield "dbt-delete-test-file", "Delete Test File…", not busy and not self.runs.busy, (
                lambda: self.action_dbt_delete_test_file(link["path"]))
        elif link and self.editor.file_format == "yaml":
            index = self.dbt_authoring._index
            if (index is not None and str(index.project.root) == self._dbt_home
                    and any(resource.kind == "unit_test" for resource in index.for_path(link["path"]))):
                yield "dbt-delete-test-file", "Delete Test File…", not busy and not self.runs.busy, (
                    lambda: self.action_dbt_delete_test_file(link["path"]))
        if (self._document_identity and sql and not self._lineage_owns_input()
                and (not project_only or self._sqlite_project) and (not self._dbt_file or link)):
            label = "Preview SQLite statement at caret" if self._sqlite_project else "Run native statement at caret"
            yield "sql-preview", "Preview expanded SQL offline", not busy, self.action_compile
            yield "run-statement", label, not busy and self.query_one(RunSplitButton).statement_available(self), self.action_run_statement
        if sql and not self.editor.read_only:
            details = "Hide" if self.query_one(PageDetails).display else "Show"
            label = "Model properties…" if link and self.is_dbt_model(link["path"]) else f"{details} Page Details"
            yield "page-details-toggle", label, True, self._toggle_page_details
            if not self._dbt_file:
                generate = self.query_one("#page-details-generate", Button)
                yield "page-doc-ai", "Document page with AI", not generate.disabled, self._document_page_ai
            yield "copy-page-to-ws", "Copy Page To Workspace…", True, self.action_copy_page_to_ws
            yield "query-sections", "Fold/Expand All", True, self._fold_all_clicked
        if link:
            if self.query_one("#dbt-compiled-pane").display:
                yield "dbt-close-compiled", "Close compiled SQL", True, self._close_dbt_compile_view
            yield "dbt-reload-file", "Reload File from Disk", not busy, self.reload_dbt_file
            yield "dbt-file-diff", "Git Diff", True, self.action_dbt_diff
            yield "dbt-build-selector", "dbt Build Selector…", True, self.diff_controller.open_dbt_build_selector
            if self.inline_git and self._inline_git_target() is not None:
                mgr = self.diff_controller.cached_manager()
                if mgr is None or mgr.mode == DiffMode.GIT_DIFF:
                    active = self._git_diff_toggle_active()
                    state = "on" if active else "off"
                    yield "dbt-inline-toggle", f"Inline Git diff: {state}", True, self.action_inline_git_diff
            if self.is_dbt_model(link["path"]):
                yield "dbt-rename-model", "Rename Model…", not busy, self.action_dbt_rename
                yield "dbt-delete-model", "Delete Model…", not busy and not self.runs.busy, (
                    lambda: self.action_dbt_delete_model(link["path"]))
            elif not self._opened_singular_test() and _dbt_sym("can_delete_file_path")(link["path"]):
                yield "dbt-delete-file", "Delete File…", not busy and not self.runs.busy, (
                    lambda: self.action_dbt_delete_file(link["path"]))
            if sql:
                yield "dbt-inspect", "Inspect", True, self.action_dbt_inspect
                yield "dbt-lineage-graph", "Open Lineage", True, self.action_lineage_graph
                if self.is_dbt_model(link["path"]):
                    yield "trace-column", "Trace column in Lineage", True, self._trace_output_column
                if not self.editor.read_only:
                    yield "dbt-expand-star", "Expand SELECT * at caret", not busy, self.action_dbt_expand_star
            if self._yaml_form_page is None and self.editor.file_format in {"sql", "yaml"}:
                yield "dbt-definition", "Go to definition at caret", True, self.action_dbt_definition
                yield "dbt-references", "Find references at caret…", True, self.action_dbt_references
        if link and self._can_edit_yaml():
            view = "raw" if self._yaml_form_page else "form"
            yield "yaml-toggle", f"Switch to YAML {view}", True, self.action_toggle_yaml_form
        if not project_only and not self.session.source_connected():
            yield "reconnect-source", "Reconnect", not busy, self._reconnect_active_source
        yield from self._analysis_actions()

    def _analysis_actions(self):
        """Commands shared by the Actions menu and backslash palette, bound to this workspace."""
        session = self.session
        yield "problems", "Problems", True, self.action_dbt_problems
        if self.function_mode:
            return
        yield "dreams", "Workspace insights", True, self.dreams.open
        if session.dialect == "postgres" and not self._workspace_key.startswith("dbt:"):
            yield "import-plan", "Import actual plan JSON…", True, self.action_import_plan
            if self._plan_tree is not None:
                yield "copy-plan", "Copy original plan JSON", True, self._plan_tree.action_copy_plan
                yield "pin-plan", "Pin estimated plan", True, self._plan_tree.action_pin_plan
                yield "compare-plan", "Compare with pinned plan", True, self._plan_tree.action_compare_plan
            if session.source_connected():
                yield "refresh-pg-schema", "Refresh one PostgreSQL schema…", not session.busy, self.action_refresh_pg_schema
                yield "pg-workload", "PostgreSQL workload and index evidence…", not session.busy, self.action_pg_workload
        if not session.dbt_enabled or not session.dbt_project_dir or self._dbt_home != session.dbt_project_dir:
            return
        yield "dbt-target", "Switch dbt target…", not session.busy and not self.runs.busy, self.action_dbt_target
        yield "dbt-project-tools", "Project SQL tools: lint / review fixes…", not session.busy, self.action_dbt_project_tools
        if self.git_badge.display:
            yield "git-status", "Git Status…", True, self.action_git_status
        if self.runs.available:
            yield "dbt-report", "Show dbt runs", True, self.action_runs
        link = self._dbt_file
        if not link or link["project_dir"] != session.dbt_project_dir:
            return
        if self.editor.file_format == "yaml":
            yield "dbt-run-unit-test", "Review unit test at caret…", not session.busy, self.action_run_dbt_unit_test
        if self.is_dbt_model(link["path"]):
            yield "dbt-model-tests", "Model tests…", True, self.action_dbt_model_tests
        if self.editor.file_format == "sql" and self.is_dbt_model(link["path"]):
            yield "dbt-rename-column", "Rename output column at caret…", not session.busy, self.action_dbt_rename_column
            yield "dbt-impact", "Model impact and baseline comparison…", True, self.action_dbt_impact
            yield "dbt-create-unit-test", "Create unit test for this model…", not session.busy, self.action_create_dbt_unit_test
            if self.query_one("#dbt-compiled-pane").display:
                yield "dbt-compiled-counterpart", "Go to source / compiled counterpart", True, self.action_dbt_compiled_counterpart

    def action_pg_workload(self) -> None:
        from .pg_workload import PgWorkloadScreen

        if not self._modal_open() and self.session.source.kind == "postgres-live" and self.session.source_connected():
            self.push_screen(PgWorkloadScreen(self.session))

    def action_import_plan(self) -> None:
        from .plans import ImportActualPlan

        if self._modal_open() or self.function_mode or self.session.dialect != "postgres":
            return
        source, page = self.session.source, self._document_identity

        def selected(plan: dict | None) -> None:
            if plan is not None and not self._closing:
                self._publish_query_plan(source, page, plan)

        self.push_screen(ImportActualPlan(), selected)

    def action_dbt_project_tools(self) -> None:
        if self._dbt_ext is None:
            self._set_status(_DBT_MISSING_HINT)
            return
        if self._dbt_action_allowed("Project SQL tools") and self.session.dbt_project_dir:
            self.push_screen(_dbt_sym("ProjectToolsScreen")(self))

    def action_dbt_impact(self) -> None:
        if self._dbt_ext is None:
            self._set_status(_DBT_MISSING_HINT)
            return
        _dbt_sym("open_dbt_impact")(self)

    def action_dbt_model_tests(self, path: str | None = None) -> None:
        if self._dbt_ext is None:
            self._set_status(_DBT_MISSING_HINT)
            return
        _dbt_sym("open_model_tests")(self, path=path)

    def action_create_dbt_unit_test(self, path: str | None = None) -> None:
        if self._dbt_ext is None:
            self._set_status(_DBT_MISSING_HINT)
            return
        _dbt_sym("create_for_model")(self, path=path)

    def action_run_dbt_unit_test(self) -> None:
        if self._dbt_ext is None:
            self._set_status(_DBT_MISSING_HINT)
            return
        _dbt_sym("review_at_cursor")(self)

    def action_dbt_compiled_counterpart(self) -> None:
        self.dbt_authoring.compiled_counterpart()

    @on(Button.Pressed, "#query-actions")
    def action_query_actions(self) -> None:
        if self._lineage_owns_input():
            self._set_status("Focus the editor for query actions. Use M for Lineage actions.")
            return
        self._show_query_actions(self._query_action_items)

    def _show_query_actions(self, items: Callable[[], Iterable[tuple[str, str, bool, Callable[[], None]]]]) -> None:
        if not self._workspace_ready or self._modal_open():
            return

        def context():
            return (self._workspace_key, self._document_identity, self.function_mode, self.session.dbt_project_dir,
                    self.editor.draft_revision, self.editor.selection)

        origin = context()
        if (parent := self.active_sql_editor().parent) is not None:
            parent.query_one(CommandPalette).close()
        anchor = self.query_one("#query-actions", Button)
        # Keep keys beside the commands that actually own them, including remaps.
        keys = {"cancel-query": "cancel_operation", "go-to-run-error": "go_to_run_error",
                "sql-preview": "compile",
                "query-new": "new_query", "format-sql": "format_sql", "query-sections": "query_sections",
                "open-ai": "conversations", "dbt-target": "dbt_target", "dbt-lineage-graph": "lineage_graph",
                "dbt-inspect": "dbt_inspect", "dbt-references": "dbt_references", "dbt-definition": "dbt_definition",
                "dbt-rename-column": "dbt_rename_column", "dbt-rename-model": "dbt_rename",
                "dbt-expand-star": "dbt_expand_star", "dbt-report": "runs", "git-status": "git_status",
                "dbt-compiled-counterpart": "dbt_compiled_counterpart", "dbt-inline-toggle": "inline_git_diff",
                "dbt-test-query": "preview_test_query", "yaml-toggle": "toggle_yaml_form"}
        aliases = {"dbt-inspect": "column type field", "dbt-references": "column uses consumers",
                   "dbt-definition": "source origin", "dbt-lineage-graph": "graph",
                   "run-statement": "execute one statement", "trace-column": "lineage origin",
                   "page-details-toggle": "properties title description"}
        contextual = items == self._query_action_items
        column = self._output_at_caret() if contextual else ""
        selection = contextual and not self.editor.selection.is_empty and self.editor.file_format == "sql"
        title = "Project actions"
        sections: dict[str, str] = {}
        if contextual:
            subject = column or ("SQL selection" if selection else "")
            title = f"Actions · {self._document_label()}" + (f" · {subject}" if subject else "")
        cursor = ["cancel-query", "go-to-run-error", "dbt-inspect", "dbt-references", "dbt-rename-column",
                  "dbt-definition", "dbt-run-unit-test", "run-statement"]
        related = ["trace-column", "dbt-model-tests", "problems", "investigate-failure", "dbt-impact"]
        document = ["sql-preview", "format-sql", "page-details-toggle", "query-sections", "dbt-lineage-graph",
                    "dbt-inline-toggle", "dbt-file-diff", "dbt-reload-file", "dbt-close-file", "page-doc-ai",
                    "copy-page-to-ws", "dbt-compiled-counterpart", "dbt-test-query", "yaml-toggle"]
        if selection:
            cursor[:0] = ["sql-preview", "format-sql"]
        options = []
        for key, label, enabled, _ in items():
            if contextual:
                if key in cursor and (key != "run-statement" or enabled):
                    sections[key] = "Selection" if selection else "At the cursor"
                elif key in related:
                    sections[key] = "Related"
                else:
                    sections[key] = "Document" if key in document else "Workspace"
                if column:
                    label = {"dbt-inspect": f"Inspect {column}", "dbt-references": "Find column references",
                             "dbt-rename-column": "Rename output column…"}.get(key, label)
            if key in keys:
                label += f"  {shortcut(self, keys[key])}"
            options.append(Option(Content(label), id=key, disabled=not enabled))
        priority = [*cursor, *related, *document] if contextual else []
        groups = ["At the cursor", "Selection", "Related", "Document", "Workspace"]
        options.sort(key=lambda option: (groups.index(sections[option.id]) if option.id in sections else len(groups),
                                         priority.index(option.id) if option.id in priority else len(priority),
                                         str(option.prompt).casefold()))

        def choose(key: str | None) -> None:
            if origin != context() or self._lineage_owns_input():
                return
            if key is None:
                anchor.focus()
                return
            self._focus_editor()
            for command, _, enabled, invoke in items():
                if command == key and enabled:
                    invoke()
                    break

        self.push_screen(QueryActions(options, anchor, aliases=aliases, title=title, sections=sections), choose)

    def _sync_dbt_controls(self, *, defer_diff: bool = False) -> None:
        enabled = self.session.dbt_enabled
        project_file = self._dbt_file
        link = project_file if enabled else None
        suffix = Path(project_file["path"]).suffix.lower() if project_file else ".sql"
        sql = suffix == ".sql"
        editor = self.editor
        views = self._dbt_views
        preview = editor.text == views.get("sql")
        editor.read_only = (not self._document_identity or bool(project_file and not enabled
                                                               or preview and views.get("render_only")))
        editor.file_format = "sql" if sql else "yaml" if suffix in {".yaml", ".yml"} else "text"
        self._sync_yaml_view(defer_diff=defer_diff)
        home = self._dbt_home
        self.git_badge.set_project(home, self._workspace_key)
        dbt_template = enabled and sql and not preview and has_query_jinja(
            editor.text, dialect=self.session.dialect, dbt_file=link is not None)
        if dbt_template != editor.dbt_template:
            editor.dbt_template = dbt_template
            self.palette.close()
            # The accepted edit can be this page's first ref(). Recompute its continuation in the new mode.
            self.palette.queue_sync()
        file_tab = self.query_one("#dbt-file-bar")
        file_tab.display = project_file is not None
        if project_file:
            if not enabled:
                mode = "Read-only draft"
            elif sql and views and views.get("sql") != views.get("jinja") and not dbt_template:
                mode = "SQL preview (read-only)" if editor.read_only else "SQL preview"
            else:
                draft = _DbtDraftText.from_page(project_file, self._page_document(editor.text), views)
                mode = "Draft" if draft.dirty else "✓ Saved"
            path = project_file["path"]
            file_path = self.query_one("#dbt-file-path", Static)
            if str(file_path.content) != path:
                directory, slash, name = path.rpartition("/")
                file_path.update(Content.assemble((directory + slash, "$text-muted"), (name, "bold")))
            file_path.tooltip = Content(str(Path(project_file["project_dir"]) / path))
            state = self.query_one("#dbt-file-state", Static)
            if str(state.content) != mode:
                state.update(mode)
            state.set_class(mode == "✓ Saved", "saved")
            details = self.query_one("#page-details", PageDetails)
            details.display = False
        self._sync_query_toolbar()
        self._sync_dbt_compile_view()
        if sql:
            self.query_one(DocumentView).sync("dbt" if dbt_template else "sql")
        if self._workspace_ready:
            self.dbt_authoring.request()
            if not defer_diff:
                self.refresh_model_badges()

    def _can_edit_yaml(self) -> bool:
        return (not self.function_mode and self.session.dbt_enabled and self._dbt_file is not None
                and self.editor.file_format == "yaml" and not self.editor.read_only)

    def _sync_yaml_view(self, *, defer_diff: bool = False) -> None:
        if self._dbt_ext is None:
            self._yaml_form_page = None
            self.query_one("#open-find", Button).disabled = False
            self._sync_inline_git()
            self.diff_controller.sync_editor(defer_git_diff=defer_diff)
            return
        form = self._dbt_query_one("YamlForm")
        available = self._can_edit_yaml()
        if not available or self._yaml_form_page != self._document_identity or form.text != self.editor.text:
            self._yaml_form_page = None
        show = self._yaml_form_page is not None
        if available:
            self.query_one(DocumentView).sync("form" if show else "raw")
        if show != form.display:
            form.display = show
            self._refresh_cursor_position()
            self.query_one("#editor-pane").display = not show
            if not show:
                form.clear_document()
        self.query_one("#open-find", Button).disabled = show
        self._sync_inline_git()
        self.diff_controller.sync_editor(defer_git_diff=defer_diff)

    def _inline_git_target(self) -> tuple[str, str, str, str] | None:
        link = self._dbt_file
        if (not self.function_mode and self.session.dbt_enabled and link and not self.editor.read_only
                and self._yaml_form_page is None and link["project_dir"] == self.session.dbt_project_dir
                and self._dbt_preview_key() is None):
            return self._workspace_key, self._document_identity, link["project_dir"], link["path"]
        return None

    def _git_diff_toggle_active(self) -> bool:
        mgr = self.diff_controller.cached_manager()
        if mgr is not None:
            return self.diff_controller._git_diff_active(mgr)
        if self.diff_controller._git_missing_error:
            return bool(self.inline_git and self.inline_git.enabled)
        if self._dbt_home:
            return self.diff_controller.is_git_diff_wanted(self._dbt_home)
        return bool(self.inline_git and self.inline_git.enabled)

    def _sync_git_diff_toggle(self) -> None:
        if not self.is_mounted:
            return
        try:
            toggle = self.query_one(GitDiffToggle)
        except NoMatches:
            return
        target = self._inline_git_target()
        mgr = self.diff_controller.cached_manager() if target is not None else None
        visible = target is not None and (mgr is None or mgr.mode == DiffMode.GIT_DIFF)
        if toggle.display != visible:
            toggle.display = visible
            self.query_one(QueryToolbar).fit()
        if visible:
            toggle.sync(self._git_diff_toggle_active())

    def _sync_inline_git(self) -> None:
        if self.inline_git:
            self.inline_git.sync()

    def action_inline_git_diff(self) -> None:
        if self._inline_git_target() is not None and not self._modal_open():
            mgr = self.diff_controller.active_manager()
            if mgr is not None:
                if mgr.mode != DiffMode.GIT_DIFF:
                    self._sync_git_diff_toggle()
                    return
                self.editor.focus()
                enabled = self.diff_controller.toggle_git_diff()
                if self.inline_git:
                    self.inline_git.enabled = False
                    self.inline_git.sync(force=True)
                if enabled:
                    self.diff_controller.sync_editor()
                self._sync_git_diff_toggle()
                return
            if self.inline_git:
                self.editor.focus()
                self.inline_git.toggle()
                self._sync_inline_git()
                self._sync_git_diff_toggle()

    @on(GitDiffToggle.Requested)
    def _git_diff_requested(self, event: GitDiffToggle.Requested) -> None:
        if self._inline_git_target() is None or self._modal_open():
            return
        if event.enabled != self._git_diff_toggle_active():
            self.action_inline_git_diff()
        else:
            self.editor.focus()

    @on(GitStatusButton.HeadChanged)
    def _git_baseline_changed(self, event: GitStatusButton.HeadChanged) -> None:
        if not event.initial and self._workspace_ready and self.session.dbt_enabled and self._dbt_home:
            status = self.git_badge._snapshot[0]
            self.reconcile_workspace(
                self._dbt_home,
                repo_root=status.root if status is not None else None,
                git_changed=True,
                check_repo_kind=True,
                refresh_destination=True,
            )
            return
        if self.inline_git:
            self.inline_git.sync(force=True)
        self.diff_controller.invalidate_head_cache(self._dbt_home or None)
        if not event.initial or self.diff_controller._draft_timer is None:
            self.diff_controller.schedule_draft_refresh(immediate=True)
        self.diff_controller.request_lineage_impact(immediate=True)
        self.refresh_model_badges()

    @on(GitStatusButton.SnapshotChanged)
    def _lineage_git_changed(self) -> None:
        if self._workspace_ready and self.session.dbt_enabled and not self._closing and self.is_mounted:
            self.dbt_authoring.request()
            self.diff_controller.sync_editor(check_external=True)
            self.diff_controller.request_lineage_impact()
            self.refresh_model_badges()

    def _finish_yaml_edit(self) -> bool:
        # Keyboard navigation may replace a page before its fields receive blur.
        if self._dbt_ext is None or self._yaml_form_page is None or self._dbt_query_one("YamlForm").finish_edit():
            return True
        self._set_status("YAML field not applied · correct it or use Cancel to discard the field edit")
        return False

    def action_toggle_yaml_form(self) -> None:
        if not self._can_edit_yaml() or self._modal_open():
            return
        link = self._dbt_file
        if link is None:
            return
        opening = self._yaml_form_page is None
        if not opening and not self._finish_yaml_edit():
            return
        self._yaml_form_page = None
        if opening:
            try:
                self._dbt_query_one("YamlForm").open_document(self.editor.text, Path(link["path"]).name,
                                                       row=self.editor.cursor_location[0])
            except _dbt_sym("YamlFormError") as exc:
                self._set_status(str(exc))
            else:
                self.query_one(FindBar).close(restore_focus=False)
                self.palette.close()
                self._yaml_form_page = self._document_identity
        self._sync_yaml_view()
        self._focus_editor()

    def on_yaml_form_pick_model(self) -> None:
        if self._yaml_form_page is not None and self._can_edit_yaml():
            self.action_new_dbt_file(test=True)

    def on_yaml_form_history(self, event: Any) -> None:
        if self._dbt_ext is None:
            return
        form = self._dbt_query_one("YamlForm")
        if (not self._can_edit_yaml() or self._yaml_form_page != self._document_identity
                or not form.sheet.has_focus or form.text != self.editor.text):
            return
        if event.redo:
            self.editor.action_redo()
        else:
            self.editor.action_undo()
        if form.text != self.editor.text:
            try:
                form.refresh_document(self.editor.text)
            except _dbt_sym("YamlFormError") as exc:
                self.focus_raw_editor()
                self._set_status(str(exc))

    async def _yaml_tests(self) -> dict[str, Any] | None:
        link = self._dbt_file
        if not self._can_edit_yaml() or link is None:
            return None
        home, path = link['project_dir'], link['path']
        source, workspace, page = self.session.source, self._workspace_key, self._document_identity
        revision = self.editor._syntax_revision
        tests = await asyncio.to_thread(_dbt_sym("discover_generic_tests"), home, self._dbt_project_drafts(home))
        if (self._closing or not self._can_edit_yaml() or self.session.source is not source
                or self._workspace_key != workspace or self._document_identity != page or self._yaml_form_page != page
                or self._dbt_home != home or not self._dbt_file or self._dbt_file['path'] != path
                or self.editor._syntax_revision != revision):
            return None
        return tests

    def _apply_yaml_form(self, before: str, after: str) -> bool:
        # The raw editor owns undo, Pages and revision-checked autosave in both modes.
        if not self._can_edit_yaml() or self._yaml_form_page != self._document_identity or self.editor.text != before:
            return False
        if after != before:
            self._replace_dbt_draft(self.editor, after)
        return True

    def focus_raw_editor(self, *, keep_lineage: bool = False) -> None:
        if self._yaml_form_page is not None:
            if not self._finish_yaml_edit():
                return
            self._yaml_form_page = None
            self._sync_yaml_view()
        if keep_lineage:
            self.editor.focus()
        else:
            self._focus_editor(full=True)

    def _dbt_conversion_target(self) -> dict[str, str]:
        source = self.session.source
        target = source.postgres or self.session.saved_source_profile(source.id) or {}
        return {"database": target.get("database", ""), "schema": source.default_schema or target.get("schema", "")}

    @on(DocumentView.Requested)
    def _document_view_requested(self, event: DocumentView.Requested) -> None:
        if event.view in {"raw", "form"}:
            if self._can_edit_yaml() and (event.view == "form") != (self._yaml_form_page is not None):
                self.action_toggle_yaml_form()
        elif (event.view == "dbt") != self.editor.dbt_template:
            self.action_dbt(event.view == "dbt")

    def action_dbt(self, to_dbt: bool | None = None, *, compiled_sql: str | None = None) -> None:
        """Switch views offline, or offer a dbt compile when a saved model needs one."""
        if (not self._workspace_ready or not self.session.dbt_enabled or self._modal_open()
                or self.function_mode or self.editor.file_format != "sql"):
            return
        editor = self.editor
        document = editor.text
        directory = self._dbt_home
        dialect = self.session.dialect
        path = self._dbt_query_path
        views = self._dbt_views
        artifact_key = views.get("artifact_key", "")
        templated = document != views.get("sql") and has_query_jinja(document, dialect=dialect, dbt_file=bool(path))
        if to_dbt is None:
            to_dbt = not templated
        render_only = bool(views.get("render_only", False))
        restored = to_dbt and document == views.get("sql")
        note = ""
        try:
            if not directory:
                raise DbtError("Set a project home in Settings → Workspace Settings first")
            if not document.strip():
                raise DbtError("Open a model or enter a SQL query first")
            if restored:
                sql, jinja = document, views["jinja"]
                if not render_only:
                    # Keep literal normalization for reversible drafts, but never
                    # strand the authored template if project mappings changed.
                    try:
                        project = self.session.dbt_project(directory)
                        if project.artifact_key == artifact_key:
                            _, jinja = project.query_views(jinja, **self._dbt_conversion_target())
                    except (DbtError, OSError) as exc:
                        note = f" · restored without normalization: {exc}"
            elif to_dbt:
                project = self.session.dbt_project(directory)
                preview_key = self._dbt_preview_key()
                if not templated and preview_key is not None and preview_key != project.artifact_key:
                    raise DbtError("This edited SQL preview is stale for the workspace's dbt target. Restore its target before converting it.")
                artifact_key = project.artifact_key
                target = self._dbt_conversion_target()
                sql, jinja = project.query_views(document, **target)
                render_only = False
                if not templated:
                    sql = document
                    if views and not views.get("render_only"):
                        configs = project.config_calls(views["jinja"], database=target["database"])
                        if configs:
                            jinja = "\n".join((*configs, jinja))
            else:
                jinja = document
                project = self.session.dbt_project(directory)
                if (compiled_sql is None and not path and not render_only and document == views.get("jinja")
                        and project.artifact_key == artifact_key):
                    sql = views["sql"]
                else:
                    sql, reversible = project.preview_query(document, database=self._dbt_conversion_target()["database"],
                                                            path=path, compiled_only=compiled_sql is not None)
                    if compiled_sql is not None and sql != compiled_sql:
                        raise DbtError("The compiled SQL changed before the switch. Try switching again.")
                    render_only = not reversible
                artifact_key = project.artifact_key
            next_view = "jinja" if to_dbt else "sql"
            replacement = jinja if to_dbt else sql
            if document == replacement:
                raise DbtError("No dbt references to convert in this query")
        except (DbtError, OSError) as exc:
            self._set_status(str(exc))
            self._sync_dbt_controls()
            editor.focus()
            if (isinstance(exc, _dbt_sym("DbtCompileRequired")) and not to_dbt and compiled_sql is None and path
                    and directory == self.session.dbt_project_dir):
                self._compile_dbt_model(switch_reason=getattr(exc, "reason", ""))
            return
        # Persist prior edits, not the representation change itself. Edits made
        # in a native preview become writable once they are converted back.
        original = (self._active_dbt_draft().authored if self._dbt_file else document)
        edited_sql_view = False
        if self._dbt_file and to_dbt and not templated and views and not restored:
            try:
                disk = _dbt_sym("DbtFiles")(directory).read(self._dbt_file["path"], missing=True)
                edited_sql_view = has_query_jinja(disk.text, dialect=dialect, dbt_file=True) or not disk.revision
            except (DbtError, OSError):
                edited_sql_view = True  # Keep the edits; autosave will report the disk error.
        if not edited_sql_view:
            self._flush_workspace()
        self.query_one(FindBar).close(restore_focus=False)
        self._replace_dbt_draft(editor, replacement)
        if self._dbt_file:
            self._dbt_autosave_text = document if edited_sql_view else self._page_document(editor.text)
            if edited_sql_view:
                self._queue_workspace_save()
        editor.focus()
        self._capture_workspace()
        views = {"project_dir": directory, "sql": sql, "jinja": jinja, "render_only": render_only,
                 "artifact_key": artifact_key, next_view: editor.text}
        if self._dbt_file:
            views["authored"] = editor.text if edited_sql_view else original
        saved = self.save_workspace(dbt_views=views, **self._workspace_snapshot)
        self._sync_dbt_controls()
        if saved:
            mode = "dbt Jinja" if to_dbt else "Native SQL (read-only preview)" if render_only else "Native SQL"
            suffix = " · dbt compile completed" if compiled_sql is not None else " · nothing executed"
            self._set_status(f"{mode}{suffix}{note}")

    def _dbt_action_allowed(self, label: str) -> bool:
        if self.runs.busy:
            self._set_status("A dbt run is already in progress.")
            return False
        return (self._workspace_ready and not self._closing and self.session.dbt_enabled
                and not self.function_mode and not self._modal_open() and not self.refuse_busy(label))

    def _dbt_model_input(self) -> tuple[str, str, str, str] | None:
        link = self._dbt_file
        home = self.session.dbt_project_dir
        if not link or link["project_dir"] != home:
            self._set_status("Open a model from this workspace's configured dbt project first.")
            return None
        self._flush_workspace()
        link = self._dbt_file
        if not link or link["project_dir"] != home:
            self._set_status("Open a model from this workspace's configured dbt project first.")
            return None
        path, revision = link["path"], link["revision"]
        draft = self._active_dbt_draft()
        if not revision or draft.dirty:
            self._set_status(f"Save {path} before running dbt. Check for unsaved edits or a disk conflict.")
            return None
        return home, path, revision, draft.authored

    def _show_dbt_run(self, prepare: Callable[[str], Any], *,
                      accept: Callable[[Any, Any], None] | None = None, compile_reason: str = "",
                      run_label: str = "", vars_override: str = "", debug: bool = False) -> None:
        """Explicit compile/preview/setup flow. Materializing commands belong to Runs."""
        home, workspace = self.session.dbt_project_dir, self._workspace_key
        settings = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        source = self.session.source

        def current() -> bool:
            return (not self._closing and self.session.dbt_enabled and workspace == self._workspace_key
                    and self.session.source is source and home == self.session.dbt_project_dir
                    and settings == (self.session.dbt_target_settings(home), self.session.dbt_runtime_path))

        def checked(overrides: str) -> Any:
            if not current():
                raise DbtError("The workspace changed. Reopen the dbt command.")
            run = prepare(overrides)
            if not current():
                raise DbtError("The workspace changed; nothing was executed.")
            if run.verb != "deps" and run.target != self._destination_target:
                self.call_from_thread(self._refresh_dbt_destination)
                raise DbtError("The displayed dbt destination changed; nothing was executed. Review the target and retry.")
            self.session.check_dbt_dispatch(run.target)
            return run

        def closed(selection: Any | None) -> None:
            if selection is None or not current():
                return
            self._set_status(selection.message)
            self.dbt_authoring.invalidate()
            run, result = selection.run, selection.result
            if selection.fix_node is not None or selection.fix_all:
                target_label = f"{run.target.profile} / {run.target.name}" if run and run.target else ""
                verb_label = f"dbt {run.verb}" if run else "dbt run"
                messages = tuple(filter(None, (result.message if result and result.message else selection.message,)))
                nodes = (
                    (selection.fix_node,)
                    if selection.fix_node is not None
                    else tuple(n for n in (result.nodes if result else ()) if _dbt_sym("is_failed_node_status")(n.status))
                )
                failures = tuple(
                    _dbt_sym("RunFailureItem")(
                        unique_id=n.unique_id,
                        status=n.status,
                        reason=n.reason,
                        path=n.path,
                        row=n.row,
                        revision=n.source_revision,
                        parents=n.evidence.parents if n.evidence is not None else (),
                        failure_count=n.evidence.failures if n.evidence is not None else None,
                        test_kind=n.evidence.kind if n.evidence is not None else "",
                    )
                    for n in nodes
                )
                self._fix_dbt_run(_dbt_sym("RunFixRequest")(
                    run_id=result.invocation_id if result and result.invocation_id else "dbt-dialog",
                    project=home,
                    label=verb_label,
                    target=target_label,
                    status="failed",
                    exit_code=result.exit_code if result else 1,
                    messages=messages,
                    failures=failures,
                    fix_all=selection.fix_all,
                ))
            elif selection.jump is not None and selection.jump.path:
                self.open_dbt_file(home, selection.jump.path, row=selection.jump.row)
            elif run and result is not None and result.exit_code == 0 and accept is not None:
                accept(run, result)

        self.palette.close()
        screen = _dbt_sym("DbtRunScreen")(checked, sql_source=self.session.native_destination(),
                              auto_close=accept is not None, can_rerun=False, compile_reason=compile_reason,
                              run_label=run_label, vars_override=vars_override, can_fix=not debug,
                              debug=debug, model_guard=current if debug else None)
        self.push_screen(screen, closed)

    def _launch_dbt(self, prepare: Callable[[str], Any], *, label: str,
                    vars_override: str = "", once: Any | None = None,
                    file_guard: Callable[[], bool] | None = None, expected: Any | None = None) -> None:
        if self._dbt_action_allowed(label):
            self.palette.close()
            self.runs.start(prepare, label=label, vars_override=vars_override, file_guard=file_guard,
                            expected=expected, once=once)

    def action_cancel_dbt_run(self) -> None:
        if self.runs.can_cancel():
            self.runs.cancel()

    def _rerun_dbt(self, run_id: str) -> None:
        self.runs.rerun(run_id)

    def _investigate_run_node(self, run_id: str, node_id: str) -> None:
        self.runs.investigate(run_id, node_id)

    def action_investigate_node_failure(self, run_id: str, node_id: str) -> None:
        """Jump from a failure badge straight to live investigation evidence or the matching Runs entry."""
        if not self.session.dbt_enabled or self._modal_open():
            return
        if self.runs.can_investigate(run_id, node_id):
            self.runs.investigate(run_id, node_id)
            return
        self.action_runs()
        self.runs_panel.select_run_node(run_id, node_id)
        self._set_status(f"Focused failure evidence in Runs for {node_id}")

    def action_compile_and_preview_draft(self, path: str | None = None) -> None:
        """Open a SQL model's current draft and run dbt compile + dbt show preview (distinct from querying built relation)."""
        if not self._dbt_action_allowed("Compile & preview draft") or not self._finish_yaml_edit():
            return
        home = self._dbt_home
        target_path = path or (self._dbt_file["path"] if self._dbt_file and not self.function_mode else "")
        if not home or not target_path or not target_path.lower().endswith(".sql"):
            self._set_status("Select a SQL model in the active dbt project to compile and preview its draft.")
            return
        if not self._dbt_file or (self._dbt_file["project_dir"], self._dbt_file["path"]) != (home, target_path):
            if not self.open_dbt_file(home, target_path):
                return
        elif self.lineage.visible:
            self._focus_editor(full=True)
        self._preview_dbt_model(False)

    def _fix_run_node(self, run_id: str, node_id: str) -> None:
        if request := self.runs.fix_request(run_id, node_id):
            self._fix_dbt_run(request)

    def _fix_run_failures(self, run_id: str) -> None:
        if request := self.runs.fix_request(run_id):
            self._fix_dbt_run(request)

    def _fix_dbt_run(self, request: Any) -> None:
        if self._modal_open() or self.function_mode:
            return
        if not self.session.dbt_enabled or self.session.dbt_project_dir != request.project:
            self._set_status("Open the dbt project for this run before requesting an AI fix.")
            return
        config = self.session.ai_config
        if not config.base_url or not config.model or self.session.ai_credentials_missing:
            self.notify("Configure or unlock the AI provider in Settings, then choose Ask AI again. Nothing was sent.")
            self.push_screen(AIProviderScreen(self))
            return
        self.palette.close()
        self.ai_panel.fix_dbt_run(request)

    def _open_run_node(self, record: Any, node: Any) -> None:
        if (self._modal_open() or not self.session.dbt_enabled or record.workspace != self._workspace_key
                or record.project != self.session.dbt_project_dir or not any(r is record for r in self.runs.records)
                or record.nodes.get(node.unique_id) != node or not node.path or not node.revision):
            return
        try:
            disk = _dbt_sym("DbtFiles")(record.project).read(node.path)
        except (DbtError, OSError):
            self._set_status("That run location no longer exists in this project.")
            return
        if disk.revision != node.revision:
            self._set_status("File changed since this run; the historical location was not opened.")
            return
        page = self._dbt_page(record.project, node.path)
        if page:
            text = self._page_document(self.editor.text) if page["id"] == self._document_identity else page["document"]
            if file_revision(text) != node.revision:
                self._set_status("This page has a different draft or SQL view; the run location was not opened.")
                return
        self.open_dbt_file(record.project, node.path, row=node.row or 0)
        if self.workspace_layout.compact and self._dbt_file and self._dbt_file["path"] == node.path:
            self.hide_runs()

    def _open_failed_test_query(self, record: Any, node: Any) -> None:
        if (self._modal_open() or not self.session.dbt_enabled or record.workspace != self._workspace_key
                or record.project != self.session.dbt_project_dir or not any(r is record for r in self.runs.records)
                or record.nodes.get(node.unique_id) != node):
            return
        if self._navigation_busy("Open test query") or not self._finish_yaml_edit():
            return
        sql = self.runs.test_query_sql(record.id, node.unique_id)
        if not sql:
            self._set_status(
                "Executed SQL for this failed test is unavailable (artifacts missing or superseded). Press Enter to open its definition."
            )
            return
        short_name = _dbt_sym("_run_node_name")(node.unique_id)
        if self.function_mode:
            self.return_to_query()
        self.ai_panel._flush_chat()
        self._flush_workspace()
        header = f"-- Failed dbt test: {short_name}\n"
        document = header + sql.lstrip("\r\n")
        self._restore_page({
            "id": str(uuid4()),
            "source": self._workspace_key,
            "title": f"Test: {short_name}",
            "document": document,
            "cursor": [0, 0],
        })
        if self.workspace_layout.compact:
            self.hide_runs()
        self._focus_editor()
        self._set_status(f"Opened test query for {short_name} · nothing executed")
        self._flush_workspace()

    def is_dbt_model(self, path: str) -> bool:
        explorer = self._dbt_query_one("DbtExplorer")
        return explorer.home == self.session.dbt_project_dir and path in explorer.model_paths

    def _opened_singular_test(self) -> str:
        """The authored test path in this workspace's current inventory, or an empty string."""
        link = self._dbt_file
        if not link or not self.session.dbt_enabled or link["project_dir"] != self.session.dbt_project_dir:
            return ""
        explorer = self._dbt_query_one("DbtExplorer")
        if ((explorer.workspace, explorer.home) == (self._workspace_key, link["project_dir"])
                and link["path"] in explorer.singular_test_paths):
            return self._dbt_query_path
        return ""

    def _with_dbt_model(self, action: Callable[[], None], *, sql_only: bool = False,
                        choice_title: str = "Select a dbt model") -> None:
        """Target the open model, or let the user choose one from this workspace's index."""
        if not self._dbt_action_allowed("Choose dbt model"):
            return
        home = self.session.dbt_project_dir
        explorer = self._dbt_query_one("DbtExplorer")
        workspace, page, source = self._workspace_key, self._document_identity, self.session.source
        paths = explorer.model_paths if home and (home, workspace) == (explorer.home, explorer.workspace) else ()
        link = self._dbt_file
        if link and link["project_dir"] == home and link["path"] in paths and (not sql_only or self.editor.file_format == "sql"):
            action()
            return
        choices = tuple(sorted((p for p in paths if not sql_only or Path(p).suffix.lower() == ".sql"), key=str.casefold))
        if not choices:
            self._set_status("No indexed SQL models. Check model-paths and refresh dbt Files." if sql_only else
                             "No indexed models. Check model-paths and refresh dbt Files.")
            return
        target = self._destination_target
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path

        def selected(path: str | None) -> None:
            if path is None:
                return
            if (self._closing or not self.session.dbt_enabled or source is not self.session.source
                    or (workspace, page, home) != (self._workspace_key, self._document_identity, self.session.dbt_project_dir)
                    or not self.is_dbt_model(path) or target != self._destination_target
                    or (settings, runtime) != (self.session.dbt_target_settings(home), self.session.dbt_runtime_path)):
                self._set_status("The dbt model or workspace changed. Choose the model again.")
                return
            self.open_dbt_file(home, path)
            if self._dbt_file and (self._dbt_file["project_dir"], self._dbt_file["path"]) == (home, path):
                action()

        self.palette.close()
        if sql_only:
            self.push_screen(_dbt_sym("DbtModelScreen")(choices), selected)
        else:
            self.show_runs()
            self.runs_panel.configure(_dbt_sym("DbtRunChoice")(choice_title, choices, selected))

    def _run_dbt_model(self, command: Any, vars_override: str = "", *, full_refresh: bool = False) -> None:
        def launch() -> None:
            if model := self._dbt_model_input():
                home, path, revision, _ = model
                self._run_saved_dbt_file(command, home, path, revision, vars_override, full_refresh=full_refresh)
        self._with_dbt_model(launch, choice_title=f"Select a model · {MODEL_COMMANDS[command]}")

    def action_dbt_full_refresh(self, command: Any = "run") -> None:
        """Prompt for explicit review before running a model or build with --full-refresh."""
        if command not in {"run", "build"}:
            return

        def launch() -> None:
            model = self._dbt_model_input()
            if not model:
                return
            home, path, revision, _ = model
            target = self._destination_target
            target_label = target.destination if target else "unresolved target"
            verb_label = "dbt build" if command == "build" else "dbt run"

            def confirmed(ok: bool | None) -> None:
                if ok is True:
                    self._run_saved_dbt_file(command, home, path, revision, "", full_refresh=True)

            idx = self._current_dbt_index(home)
            blast = _dbt_sym("full_refresh_incremental_blast_radius")(
                idx, model_path=path, include_upstream=command in {"run-up", "run-both", "build-up", "build-both"},
            )
            self.push_screen(
                _dbt_sym("DbtFullRefreshConfirmScreen")(verb_label, target_label, path, upstream_incrementals=blast),
                confirmed,
            )

        self._with_dbt_model(launch, choice_title=f"Select a model · {command} (--full-refresh)")

    def _run_saved_dbt_file(self, command: Any, home: str, path: str, revision: str,
                            vars_override: str, *, full_refresh: bool = False) -> None:
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        label = {"build-test": "Build & test", "test-file": "Test file", "build": "Build model",
                 "test": "Test model"}.get(command, "Run model")
        if full_refresh:
            label = f"{label} (full refresh)"

        def file_current() -> bool:
            link = self._dbt_file
            return (not link or (link["project_dir"], link["path"]) != (home, path) or
                    link["revision"] == revision and not self._active_dbt_draft().dirty)

        self._launch_dbt(lambda values: _dbt_sym("prepare_dbt_run")(home, path, revision, settings, command,
                                                       runtime_path=runtime, vars_override=values,
                                                       full_refresh=full_refresh),
                         label=label, vars_override=vars_override, file_guard=file_current)

    def action_dbt_source_freshness(self, *, select: str = "") -> None:
        if not self._dbt_action_allowed("dbt source freshness") or not (home := self.session.dbt_project_dir):
            return
        self._flush_workspace()
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        self._launch_dbt(
            lambda values: _dbt_sym("prepare_dbt_run")(home, "", "", settings, "source-freshness",
                                           runtime_path=runtime, select=select, vars_override=values),
            label="Source freshness",
        )

    def action_dbt_seed(self, *, select: str = "", full_refresh: bool = False) -> None:
        if not self._dbt_action_allowed("dbt seed") or not (home := self.session.dbt_project_dir):
            return
        self._flush_workspace()
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        label = "Seed selection (full refresh)" if full_refresh else ("Seed selection" if select else "Seed")
        self._launch_dbt(
            lambda values: _dbt_sym("prepare_dbt_run")(home, "", "", settings, "seed",
                                           runtime_path=runtime, select=select,
                                           full_refresh=full_refresh, vars_override=values),
            label=label,
        )

    def action_dbt_snapshot(self, *, select: str = "") -> None:
        if not self._dbt_action_allowed("dbt snapshot") or not (home := self.session.dbt_project_dir):
            return
        self._flush_workspace()
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        label = "Snapshot selection" if select else "Snapshot"
        self._launch_dbt(
            lambda values: _dbt_sym("prepare_dbt_run")(home, "", "", settings, "snapshot",
                                           runtime_path=runtime, select=select, vars_override=values),
            label=label,
        )

    def action_dbt_run_operation(self) -> None:
        if not self._dbt_action_allowed("dbt run-operation") or not (home := self.session.dbt_project_dir):
            return
        index = self.dbt_authoring._index
        macros = tuple(sorted({m.name for m in (index.macros if index is not None else ())}))
        target_label = self._destination_target.destination if self._destination_target else "unresolved target"
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path

        def submitted(payload: tuple[str, str, str] | None) -> None:
            if payload is None or not self._dbt_action_allowed("dbt run-operation"):
                return
            macro_name, macro_args, vars_override = payload
            self._flush_workspace()
            self._launch_dbt(
                lambda values: _dbt_sym("prepare_dbt_run")(home, "", "", settings, "run-operation",
                                               runtime_path=runtime, macro_name=macro_name,
                                               macro_args=macro_args, vars_override=values),
                label="Run operation",
                vars_override=vars_override,
            )

        self.push_screen(_dbt_sym("DbtRunOperationScreen")(macros, target_label), submitted)

    def _current_dbt_index(self, home: str) -> Any | None:
        resolved = str(Path(home).expanduser().resolve())
        authoring = self.dbt_authoring
        fresh_cache = (
            authoring._published is not None
            and authoring._published.epoch == authoring._epoch
        )
        if fresh_cache:
            graph = self.lineage.graph
            if graph is not None and str(graph.index.project.root) == resolved:
                return graph.index
            cached = authoring._index
            if cached is not None and str(cached.project.root) == resolved:
                return cached
        try:
            return _dbt_sym("DbtIndex")(_dbt_sym("DbtFiles")(home), self._dbt_project_drafts(home), dialect=self.session.dialect,
                            target_settings=self.session.dbt_target_settings(home))
        except (DbtError, OSError):
            return None

    def action_dbt_exposures(self) -> None:
        if not self._dbt_action_allowed("Exposures") or not (home := self.session.dbt_project_dir):
            return
        index = self._current_dbt_index(home)
        if index is None:
            self._set_status("Could not index this dbt project for exposures.")
            return

        def chosen(result: tuple[str, str] | None) -> None:
            if not result:
                return
            action, key = result
            if action == "new":
                self.action_dbt_new_exposure()
            elif action == "edit":
                self.action_dbt_edit_exposure(key)
            elif action == "open":
                exp = index.exposures.get(key)
                if exp and exp.path:
                    self.open_dbt_file(home, exp.path, row=exp.row)
            elif action in {"build-upstream", "test-upstream"}:
                self.action_dbt_run_exposure_upstream(key, verb="build" if action == "build-upstream" else "test")

        self.push_screen(_dbt_sym("ExposuresManagerScreen")(self, home, index), chosen)

    def action_dbt_new_exposure(self, *, preselected_deps: tuple[str, ...] = ()) -> None:
        if not self._dbt_action_allowed("Create Exposure") or not (home := self.session.dbt_project_dir):
            return
        index = self._current_dbt_index(home)
        self.push_screen(_dbt_sym("ExposureEditorScreen")(self, home, index, preselected_deps=preselected_deps))

    def action_dbt_edit_exposure(self, key: str) -> None:
        if not self._dbt_action_allowed("Edit Exposure") or not (home := self.session.dbt_project_dir):
            return
        index = self._current_dbt_index(home)
        if index is None or key not in index.exposures:
            self._set_status("Exposure not found in the active dbt index.")
            return
        exp = index.exposures[key]
        if not exp.path:
            self._set_status(f"Exposure {exp.name!r} comes from a manifest/package and cannot be edited locally.")
            return
        self.push_screen(_dbt_sym("ExposureEditorScreen")(self, home, index, existing=exp))

    def action_dbt_run_exposure_upstream(self, key: str, *, verb: Literal["build", "test"] = "build") -> None:
        if verb not in {"build", "test"}:
            return
        if not self._dbt_action_allowed(f"{verb.title()} exposure upstream") or not (home := self.session.dbt_project_dir):
            return
        index = self._current_dbt_index(home)
        if index is None or key not in index.exposures:
            self._set_status("Exposure not found in the active dbt index.")
            return
        exp = index.exposures[key]
        try:
            selector, upstream_paths = _dbt_sym("exposure_upstream_selector")(exp, index)
        except DbtError as exc:
            self._set_status(str(exc))
            return
        path_set = set(upstream_paths)
        if any(link["path"] in path_set and draft.dirty for _, link, draft in self._dbt_page_drafts(home)):
            self._set_status(f"Save modified upstream drafts before running dbt {verb} for {exp.name}.")
            return
        self._flush_workspace()
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        label = "Build selection" if verb == "build" else "Test selection"
        self._launch_dbt(
            lambda values: _dbt_sym("prepare_dbt_run")(home, "", "", settings, verb, select=selector,
                                           runtime_path=runtime, vars_override=values),
            label=label,
        )

    def action_dbt_debug(self) -> None:
        if self._dbt_action_allowed("dbt debug") and (home := self.session.dbt_project_dir):
            settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
            self._show_dbt_run(lambda _: _dbt_sym("prepare_dbt_run")(home, "", "", settings, "debug", runtime_path=runtime), debug=True)

    def action_dbt_selection(self, *, once: Any | None = None) -> None:
        if not self._dbt_action_allowed("Run dbt selection") or not (home := self.session.dbt_project_dir):
            return
        project_build = self._workspace_key.startswith("dbt:") and (
            once.adapter == "sqlite" if once is not None else self._sqlite_project
        )
        # A project scaffold may have gained its private profile since it was opened.
        # Keep the workspace target stable for a reviewed one-off selection.
        if once is None:
            self._refresh_dbt_destination()
        workspace = self._workspace_key

        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        source = self.session.source

        def current() -> bool:
            return (workspace == self._workspace_key and home == self.session.dbt_project_dir and self.session.dbt_enabled
                    and self.session.source is source and not self._closing and
                    (settings, runtime) == (self.session.dbt_target_settings(home), self.session.dbt_runtime_path))

        selection_settings = replace(settings, override=once.name) if once else settings

        def prepare(options: Any) -> Any:
            return _dbt_sym("prepare_dbt_run")(
                home, "", "", selection_settings, options.command, runtime_path=runtime,
                named_selector=options.selector, state_path=options.state_path, defer=options.defer,
                vars_override=options.vars_override, select=options.select, exclude=options.exclude,
                full_refresh=options.full_refresh, threads=options.threads, fail_fast=options.fail_fast,
                store_failures=options.store_failures, indirect_selection=options.indirect_selection,
            ).with_review_inputs()

        def guard(run: Any) -> None:
            if not current():
                raise DbtError("The dbt workspace changed. Reopen the selection.")
            if run.target != (once or self._destination_target):
                raise DbtError("The displayed dbt destination changed. Reopen the selection.")
            self.session.check_dbt_dispatch(run.target)

        def selected(options: Any, reviewed: Any) -> None:
            if current():
                self.runs_panel.close_config()
                if reviewed.verb == "source-freshness":
                    run_label = "Source freshness"
                else:
                    base = f"{reviewed.verb.title()} selection"
                    run_label = f"{base} (full refresh)" if reviewed.full_refresh else base
                self._launch_dbt(lambda values: prepare(replace(options, vars_override=values)),
                                 label=run_label, vars_override=reviewed.vars_override,
                                 expected=reviewed, once=once)

        self._flush_workspace()
        self.palette.close()
        self.show_runs()
        self.runs_panel.configure(_dbt_sym("DbtRunOptionsForm")(home, prepare, guard, selected, project_build=project_build,
                                                    once=once.destination if once else ""))

    def action_dbt_deps(self) -> None:
        if not self._dbt_action_allowed("Install dbt packages") or not (home := self.session.dbt_project_dir):
            return
        workspace, runtime = self._workspace_key, self.session.dbt_runtime_path
        try:
            plan = _dbt_sym("prepare_dbt_run")(home, "", "", self.session.dbt_target_settings(home), "deps", runtime_path=runtime)
        except (DbtError, OSError) as exc:
            self._set_status(str(exc) if isinstance(exc, DbtError) else "Cannot inspect the dbt package installation path.")
            return

        def approved(run: Any | None) -> None:
            if (run is not None and workspace == self._workspace_key and home == self.session.dbt_project_dir
                    and runtime == self.session.dbt_runtime_path and self._dbt_action_allowed("Install dbt packages")):
                self._show_dbt_run(lambda _: run)

        self.palette.close()
        self.push_screen(_dbt_sym("DbtDepsScreen")(plan), approved)

    def review_project_maintenance(self, *, document: bool) -> None:
        label = "Document Project" if document else "Format Project"
        if not self._dbt_action_allowed(label) or not self._finish_yaml_edit():
            return
        if not (home := self.session.dbt_project_dir):
            self._set_status("Open a dbt project home first.")
            return
        self.palette.close()
        self.push_screen(_dbt_sym("ProjectMaintenanceScreen")(self, home, document=document))

    def action_dbt_vars(self) -> None:
        if not self._dbt_action_allowed("Edit dbt project variables"):
            return
        if not (home := self.session.dbt_project_dir):
            self._set_status("Open a dbt project home first.")
            return
        workspace = self._workspace_key

        def guard() -> None:
            if (self._closing or self._workspace_key != workspace or not self.session.dbt_enabled
                    or self.session.dbt_project_dir != home):
                raise DbtError("The project changed. Reopen the variables editor.")
            for _, link, draft in self._dbt_page_drafts(home, all_sources=True):
                if link["path"] in {_dbt_sym("PROJECT_YAML"), _dbt_sym("VARS_YAML")} and draft.dirty:
                    raise DbtError(f"Save or reload your {link['path']} draft before editing project variables.")

        try:
            guard()
        except DbtError as exc:
            self._set_status(str(exc))
            return

        def saved(result: tuple[str, DbtFile, DbtFile] | None) -> None:
            if (result is None or self._closing or workspace != self._workspace_key
                    or not self.session.dbt_enabled or home != self.session.dbt_project_dir):
                return
            owner, before, content = result
            updates = {}
            for page, link, text in self._linked_dbt_pages(home, all_sources=True):
                if link["path"] == owner and file_revision(text) == link["revision"] == before.revision:
                    updates[page["id"]] = {**page, "document": content.text,
                                           "dbt_file": {**link, "revision": content.revision}}
            if current := updates.get(self._document_identity):
                caret = self.editor.cursor_location
                self._dbt_file = current["dbt_file"]
                self.editor.load_text(content.text)
                self.editor.move_cursor(caret)
                self._remember_dbt_load(content.text)
                self.ai_panel.target_changed()
            if updates:
                pages = [updates.get(page["id"], page) for page in self.session.workspace["pages"]]
                self._capture_workspace()
                self.save_workspace(pages=pages, **self._workspace_snapshot)
            self._mark_dbt_compile_stale(home)
            self._sync_dbt_controls()
            self.dbt_authoring.invalidate()
            self._set_status("Saved dbt project variables · nothing executed")

        self.palette.close()
        self.push_screen(_dbt_sym("DbtVarsScreen")(home, guard), saved)

    def action_dbt_results(self) -> None:
        self.action_runs()

    def action_dbt_compile_project(self) -> None:
        if not self._dbt_action_allowed("Compile dbt project"):
            return
        if not (home := self.session.dbt_project_dir):
            self._set_status("Open a dbt project home first.")
            return
        if self._dbt_file and self._dbt_file["project_dir"] == home:
            if not self._finish_yaml_edit():
                return
            self._flush_workspace()
        if drafts := self._dbt_project_drafts(home):
            self._set_status(f"Save or reload {next(iter(drafts))} before compiling the project.")
            return
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        self._show_dbt_run(lambda _: _dbt_sym("prepare_dbt_run")(home, "", "", settings, "compile-project", runtime_path=runtime),
                           compile_reason="Refresh manifest.json and run_results.json from the saved project files.")

    def action_dbt_compile(self) -> None:
        self._with_dbt_model(self._compile_dbt_model, sql_only=True)

    def _compile_dbt_model(self, *, preview: bool = False, selection: tuple[int, int] | None = None,
                           switch_reason: str = "") -> None:
        if not self._dbt_action_allowed("Compile dbt") or not (model := self._dbt_model_input()):
            return
        home, path, revision, source = model
        page = self._document_identity
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path

        def compiled(run: Any, result: Any) -> None:
            if not result.compiled_sql or not self._dbt_file or self._dbt_file["path"] != path:
                return
            if switch_reason:
                if (self._document_identity != page or self._page_document(self.editor.text) != source
                        or not _dbt_sym("dbt_artifact_current")(run, result.artifact_revision)):
                    self._set_status("The source or artifacts changed during compile. Switch to SQL again.")
                    return
                self.action_dbt(False, compiled_sql=result.compiled_sql)
                return
            self._set_compiled_dbt(_CompiledDbt(self._workspace_key, path, revision, settings, runtime, run, result))
            if preview and self._document_identity == page and self._active_dbt_draft().authored == source:
                self.call_later(self._preview_dbt_model, selection is not None, selection)

        self._show_dbt_run(lambda overrides: _dbt_sym("prepare_dbt_run")(home, path, revision, settings, "compile",
                                                            runtime_path=runtime, vars_override=overrides),
                           accept=compiled, compile_reason=switch_reason, run_label="" if switch_reason else "Compile")

    def _set_compiled_dbt(self, snapshot: _CompiledDbt | None) -> None:
        self._compiled_dbt = snapshot
        if self._dbt_ext is None:
            return
        self.query_one("#dbt-compiled-sql", TextArea).load_text(snapshot.result.compiled_sql if snapshot else "")
        self._sync_dbt_compile_view()

    def _sync_dbt_compile_view(self) -> None:
        if self._dbt_ext is None:
            return
        snapshot = self._compiled_dbt
        pane = self.query_one("#dbt-compiled-pane", Vertical)
        link = self._dbt_file
        home = self.session.dbt_project_dir
        pane.display = bool(self.session.dbt_enabled and snapshot and link and self._workspace_key == snapshot.workspace
                            and link["path"] == snapshot.file and link["project_dir"] == home == str(snapshot.run.root))
        self.workspace_layout.apply()
        if not pane.display or snapshot is None or link is None:
            return
        draft = self._active_dbt_draft()
        snapshot.invalidated |= (snapshot.settings != self.session.dbt_target_settings(home)
                                 or snapshot.runtime_path != self.session.dbt_runtime_path
                                 or link["revision"] != snapshot.revision)
        snapshot.draft_dirty = draft.dirty
        target = snapshot.run.target
        self.query_one("#dbt-compiled-status", Static).update(
            "Compiled SQL · " + (f"{target.profile}/{target.name}" if target else "dbt target")
            + (" · variable overrides" if snapshot.run.vars_override else "")
            + (" · stale — recompile" if snapshot.stale else ""))

    def _compile_view_active(self, snapshot: _CompiledDbt) -> bool:
        # Textual stops the app before pruning its screen, but sends Unmount afterwards.
        return (self._dbt_ext is not None and self.is_running and not self._closing
                and self._compiled_dbt is snapshot and not snapshot.stale
                and not self.function_mode and not self._modal_open() and self.query_one("#dbt-compiled-pane").display)

    async def _check_dbt_compile_view(self) -> bool:
        snapshot = self._compiled_dbt
        if snapshot is None or not self._compile_view_active(snapshot):
            return False
        current = await asyncio.to_thread(_dbt_sym("dbt_artifact_current"), snapshot.run, snapshot.result.artifact_revision)
        if not self._compile_view_active(snapshot):
            return False
        if not current:
            snapshot.invalidated = True
            self._sync_dbt_compile_view()
        return current

    def _mark_dbt_compile_stale(self, home: str) -> None:
        if (snapshot := self._compiled_dbt) is not None and str(snapshot.run.root) == home:
            snapshot.invalidated = True

    @on(Button.Pressed, "#dbt-close-compiled")
    def _close_dbt_compile_view(self) -> None:
        self._set_compiled_dbt(None)
        self.editor.focus()

    def action_preview_test_query(self) -> None:
        if path := self._opened_singular_test():
            self._preview_dbt_query(path)

    def _preview_dbt_query(self, test_path: str, *, at_caret: bool = False) -> None:
        if not (test_path or self._sqlite_project) or not self._dbt_action_allowed("Preview SQL"):
            return
        target = self._destination_target
        if target is None:
            self._set_status("Choose a dbt target in Project Home before previewing SQL.")
            return
        try:
            # A templated test is one query, even with the caret on its final blank line.
            caret = at_caret and not (test_path and self.editor.dbt_template)
            query = self._selected_query(at_caret=caret, dialect=target.adapter)
            sql = query.sql
            if not has_query_jinja(sql, dialect=target.adapter, dbt_file=self.editor.dbt_template):
                sql, _ = _dbt_sym("dbt_preview_query")(sql, target.adapter)
        except (DbtError, SqlError) as exc:
            self._set_status(f"Not executed · {exc}")
            return
        # Finish pending autosave before dbt snapshots the saved source revision.
        # The submitted SQL remains the captured draft, even if saving conflicts.
        self._flush_workspace()
        home = self.session.dbt_project_dir
        path = test_path or (self._dbt_query_path if self.is_dbt_model(self._dbt_query_path) else "")
        settings, runtime = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        limit = min(self.session.default_rows or 50, 100)
        preview_key, source = self._dbt_preview_key(), self.session.source

        def prepare(overrides: str) -> Any:
            run = _dbt_sym("prepare_dbt_query_preview")(home, path, sql, settings, runtime_path=runtime, limit=limit,
                                            vars_override=overrides, cte_name=query.render_cte_name)
            if run.target != target:
                self.call_from_thread(self._refresh_dbt_destination)
                raise DbtError("The dbt target changed. Review the destination and preview again.")
            if preview_key is not None:
                try:
                    current_key = self.session.dbt_project(home, source).artifact_key
                except (DbtError, OSError):
                    raise DbtError("Cannot verify this SQL preview. Switch back to dbt and render again.") from None
                if preview_key != current_key:
                    raise DbtError("This SQL preview is stale for the workspace's dbt target. Switch back to dbt and render again.")
            return run

        self._show_dbt_preview("Test query" if test_path else "SQL", prepare)

    @on(Button.Pressed, "#dbt-preview-model")
    def action_dbt_preview_model(self) -> None:
        self._with_dbt_model(lambda: self._preview_dbt_model(False), sql_only=True)

    @on(Button.Pressed, "#dbt-preview-cte")
    def action_dbt_preview_cte(self) -> None:
        self._preview_dbt_model(True)

    def _preview_dbt_model(self, cte: bool, selection: tuple[int, int] | None = None) -> None:
        if not self._dbt_action_allowed("Preview dbt") or not (model := self._dbt_model_input()):
            return
        home, path, revision, source = model
        if cte:
            if source != self.editor.text:
                self._set_status("Switch back to the dbt source and place the caret in a top-level CTE.")
                return
            if selection is None:
                selection = self._query_selection()
        snapshot = self._compiled_dbt
        self._sync_dbt_compile_view()
        if not snapshot or snapshot.stale or not self.query_one("#dbt-compiled-pane", Vertical).display:
            self._compile_dbt_model(preview=True, selection=selection)
            return
        limit = min(self.session.default_rows or 50, 100)
        target = snapshot.run.target
        dialect = {"postgres": "postgres", "duckdb": "duckdb", "sqlite": "sqlite"}.get(
            target.adapter if target else "", self.session.dialect)
        try:
            sql, label = _dbt_sym("dbt_preview_query")(snapshot.result.compiled_sql, dialect, source=source, selection=selection)
        except DbtError as exc:
            self._set_status(str(exc))
            return

        def prepare(vars_override: str) -> Any:
            if not _dbt_sym("dbt_artifact_current")(snapshot.run, snapshot.result.artifact_revision):
                raise DbtError("The compiled artifacts changed. Recompile the model before previewing.")
            run = _dbt_sym("prepare_dbt_run")(home, path, revision, snapshot.settings, "show", runtime_path=snapshot.runtime_path,
                                  preview_sql=sql, limit=limit, vars_override=vars_override)
            if run.runtime.argv != snapshot.run.runtime.argv or run.target != target:
                raise DbtError("The dbt runtime or target changed. Recompile the model before previewing.")
            return run

        self._show_dbt_preview(label, prepare, vars_override=snapshot.run.vars_override)

    def _show_dbt_preview(self, label: str, prepare: Callable[[str], Any], *, vars_override: str = "") -> None:
        """Run dbt-backed SQL in the editor's query lane, never in a command dialog."""
        if self.refuse_busy("SQL query"):
            return
        home, workspace = self.session.dbt_project_dir, self._workspace_key
        source, target = self.session.source, self._destination_target
        settings = self.session.dbt_target_settings(home), self.session.dbt_runtime_path
        page, revision = self._document_identity, self.editor.draft_revision

        def current() -> bool:
            return (not self._closing and self.session.dbt_enabled and workspace == self._workspace_key
                    and source is self.session.source and home == self.session.dbt_project_dir
                    and target == self._destination_target
                    and settings == (self.session.dbt_target_settings(home), self.session.dbt_runtime_path))

        def document_current() -> bool:
            return (page == self._document_identity and revision == self.editor.draft_revision
                    and not self.function_mode)

        def progress(text: str) -> None:
            task = self._dbt_query_task
            if text and current() and task is not None and not task.cancelling():
                # Only classified runtime progress is safe to display, never raw process output.
                self._set_status(f"{shortcut(self, 'cancel_operation')} to cancel · {text}")

        async def execute() -> Any:
            run = None
            try:
                run = await asyncio.to_thread(prepare, vars_override)
                if not current() or not document_current():
                    raise DbtError("The query document or workspace changed; nothing was executed. Run the query again.")
                if run.target != target:
                    self._refresh_dbt_destination()
                    raise DbtError("The displayed dbt destination changed; nothing was executed. Review the target and retry.")
                self.session.check_dbt_dispatch(run.target)
                progress("Running on the dbt target; no models are run or built")
                result = await self.session.with_dbt_password(run).execute(progress)
                return _dbt_sym("DbtRunSelection")(run, result, result.message or f"dbt show · exit {result.exit_code}")
            except DbtError as exc:
                return _dbt_sym("DbtRunSelection")(run, None, f"SQL query could not run · {exc}")
            except OSError:
                return _dbt_sym("DbtRunSelection")(run, None, "Could not access the dbt project files. Check permissions.")

        def finished(task: asyncio.Task[Any]) -> None:
            self._dbt_query_task = None
            self.session.busy = ""
            self._set_query_activity(None)
            selection = None if task.cancelled() else task.result()
            if self._closing or not self.is_running:
                return
            self._refresh_header()
            if not current():
                if source is self.session.source and workspace == self._workspace_key:
                    self._set_status("Query target changed; results were not shown.")
                return
            if selection is None:
                self._set_status("SQL query cancelled.")
                return
            if not document_current():
                self._set_status("Query document changed; results were not shown. Run the query again.")
                return
            self.dbt_authoring.invalidate()
            run, result = selection.run, selection.result
            self._clear_run_error()
            if run is not None and result is not None and result.exit_code == 0 and result.preview_available:
                columns = list(result.preview[0]) if result.preview else []
                rows = [list(row.values()) for row in result.preview]
                status = (f"{label} preview · dbt target {run.target.name if run.target else 'default'}"
                          f" · {len(rows)} row(s) · limit {run.limit}")
                outcome = RunOutcome(status=status, ok=True, columns=columns, rows=rows, total=len(rows),
                                     source_label=f"dbt · {run.target.name}" if run.target else "dbt")
                self._dbt_query_one("FirstQueryHint").previewed(page)
            else:
                status = f"SQL query failed · {selection.message}"
                outcome = RunOutcome(status=status, error=status)
            self._render_results(outcome)
            self.set_pane("results", True)
            self.workspace_layout.show_output()
            self._set_status(status)

        self._cancel_connection()
        for palette in self.query(CommandPalette):
            palette.cancel_ai()
        self.palette.close()
        self.editor.focus(scroll_visible=False)
        self.session.busy = "SQL query running"
        self._dbt_query_task = asyncio.create_task(execute(), name="DataPug SQL query")
        self._dbt_query_task.add_done_callback(finished)
        self._refresh_header()
        self._set_query_activity(page)
        self._set_status(f"{shortcut(self, 'cancel_operation')} to cancel · checking the project and target")
        # Keep ownership until the runtime reaps its process, even if Textual stops its observer.
        self.run_worker(asyncio.shield(self._dbt_query_task), name="SQL query", group="query", exit_on_error=False)

    def _save_dbt_settings(self, **updates) -> bool:
        # Failed saves must not leave a new execution destination in memory or queued for idle save.
        previous = {key: self.session.workspace[key] for key in updates}
        if self.save_workspace(**updates, **self._workspace_snapshot):
            return True
        self.session.stage_workspace(**previous)
        return False

    def _dbt_workspace_settings(self, *, source_key: str | None = None,
                                bookmark: dict[str, str] | None = None,
                                config: DbtProjectConfig | None = None, link: str = "", **changes) -> bool:
        workspaces = deepcopy(self.session.workspace["source_workspaces"])
        active_key = self.session.source_key()
        source_key = active_key if source_key is None else source_key
        state = workspaces.setdefault(source_key, {
            "document_id": self._document_identity if source_key == active_key else "",
            "function_draft": None, "active_view": "workspace",
            "open_pages": self._open_pages if source_key == active_key else [],
        })
        state.update(changes)
        updates = {"source_workspaces": workspaces}
        if "dbt_project_dir" in changes:
            updates = self.session.dbt_project_updates(workspaces, source_key, changes["dbt_project_dir"], config, link=link)
        if bookmark is not None:
            updates["sources"] = {**self.session.workspace["sources"], source_key: bookmark}
        return self._save_dbt_settings(**updates)

    def set_dbt_enabled(self, enabled: bool) -> bool:
        if self.session.dbt_enabled == enabled:
            return True
        if not self._finish_yaml_edit():
            return False
        self.palette.close()
        # Do not write project files as a side effect of toggling the switch.
        # A pending edit remains in Pages, where it can be resumed later.
        self._capture_workspace()
        if self._dbt_file:
            self._dbt_autosave_text = self._page_document(self.editor.text)
        saved = self._dbt_workspace_settings(dbt_enabled=enabled)
        with self.prevent(Select.Changed):
            self.query_one("#source-select", Select).set_options(self._source_options())
        self._sync_source_select()
        self._page_rows = ()
        self._refresh_pages()
        self._sync_dbt_availability()
        self.dbt_authoring.invalidate()
        self.ai_panel.target_changed()
        if saved:
            self._set_status(f"dbt {'enabled' if enabled else 'disabled'} for this workspace")
        return saved

    def set_dbt_project_dir(self, path: str, *, target_settings: Any | None = None,
                            runtime_path: str | None = None, sources_path: str | None = None,
                            link_target: Any | None = None) -> bool:
        if not self.session.dbt_enabled:
            return False
        if (self._workspace_key.startswith("dbt:")
                and os.path.normcase(self.session._dbt_root(path))
                != os.path.normcase(self.session._dbt_root(self.session.dbt_project_dir))):
            raise DbtError("Open another project with datapug <directory> to keep project workspaces separate.")
        self._capture_workspace()
        settings = target_settings or self.session.dbt_target_settings(path)
        config = self.session.dbt_project_config(path)
        if runtime_path is None:
            runtime_path = config.runtime_path
        if sources_path is None:
            sources_path = config.sources_path
        if sources_path:
            _dbt_sym("validate_source_path")(_dbt_sym("DbtFiles")(path), sources_path)
        saved = self._dbt_workspace_settings(dbt_project_dir=path, dbt_target_override=settings.override,
                                             config=DbtProjectConfig(settings.profiles_path, runtime_path, sources_path),
                                             link=link_target.protection_key if link_target else "")
        if saved:
            self._dbt_settings_changed()
        return saved

    def _dbt_settings_changed(self) -> None:
        self._sync_dbt_availability()
        self.runs.target_changed()
        self.dbt_authoring.invalidate()
        self.ai_panel.target_changed()

    def link_new_dbt_project(self, source: DataSource | None, path: str, *, target: str) -> str | None:
        """Save a native link or a separate project bookmark without retargeting current drafts."""
        self._capture_workspace()
        settings = {}
        if source is None:
            bookmark = project_bookmark(Path(path))
            source_id = bookmark["id"]
            settings["dbt_dialect"] = "sqlite" if target == "d1" else target
        else:
            bookmark = None
            source_id = source.id
        config = DbtProjectConfig(path, _dbt_sym("SQLITE_UV_RUNTIME")) if target == "sqlite" else DbtProjectConfig()
        saved = self._dbt_workspace_settings(source_key=self.session.source_key(source_id), bookmark=bookmark,
                                             dbt_project_dir=path, dbt_enabled=True, dbt_target_override="",
                                             config=config, **settings)
        return source_id if saved else None

    def show_dbt_explorer(self, panel: str | None = None) -> None:
        if not self.session.dbt_enabled:
            return
        if not self.pane_visible("schema") and not self.update_settings(panes={"schema": True}):
            return
        self.set_pane("schema", True)
        self.query_one("#explorer-tabs", TabbedContent).active = "tab-dbt"
        self._dbt_query_one("DbtExplorer").refresh_project()
        if panel is not None:
            self.query_one("#dbt-panels", TabbedContent).active = panel
        self._sync_dbt_controls()
        self.save_workspace(explorer_tab="dbt")
        if panel == "dbt-panel-lineage":
            self._dbt_query_one("DbtLineage").focus_view()
        elif panel == "dbt-panel-problems":
            self.query_one("#dbt-problems-list", OptionList).focus()

    def action_dbt_problems(self) -> None:
        if not self._modal_open():
            self.query_one(ProblemsPanel).open_surface()

    def action_init_git_now(self, token: str = "") -> None:
        if not self._modal_open():
            self.diff_controller.initialize_git_from_toast(token)

    def action_dbt_lineage(self) -> None:
        self.show_dbt_explorer("dbt-panel-lineage")

    @on(Button.Pressed, '#lineage-tab-open')
    def _open_lineage_tab(self) -> None:
        if self.lineage.is_open:
            self.lineage.open_graph()

    def action_lineage_graph(self) -> None:
        if self.lineage.visible:
            self.lineage.close()
        else:
            self.lineage.open_graph()

    @on(Button.Pressed, '#lineage-tab-close')
    def _close_lineage_tab(self) -> None:
        self.lineage.close()

    @on(Button.Pressed, '#lineage-editor-close')
    def _close_lineage_editor(self) -> None:
        self.lineage.close_graph_editor()

    @on(Button.Pressed, '#lineage-editor-popout')
    def _popout_lineage_editor(self) -> None:
        self.lineage.popout_graph_editor()

    @on(Button.Pressed, '#lineage-show-close')
    def _close_lineage_show(self) -> None:
        self.lineage.close_show()

    @on(Button.Pressed, '#lineage-show-edit')
    def _edit_from_lineage_show(self) -> None:
        key = self.lineage.code_popup.node_key
        if key:
            self.lineage.edit_node(key)

    @on(Button.Pressed, '#lineage-show-diffs')
    def _diff_from_lineage_show(self) -> None:
        key = self.lineage.code_popup.node_key
        if key:
            self.lineage.inspect_node_diff(key)

    @on(Button.Pressed, '#lineage-show-copy')
    def _copy_lineage_show(self) -> None:
        popup = self.lineage.code_popup
        patch = popup.viewer.pending_patch
        text = patch.after if patch else popup.code_text
        if text:
            self.copy_to_clipboard(text)
            self._set_status('Code copied')

    def on_lineage_canvas_focused(self, event: Any) -> None:
        event.stop()
        if self.lineage.visible:
            self.lineage.focus_node(event.key)

    def on_lineage_canvas_open_node(self, event: Any) -> None:
        event.stop()
        if self.lineage.visible:
            self.lineage.open_node(event.key, split=event.split)

    def on_lineage_canvas_trace_changed(self, event: Any) -> None:
        event.stop()
        if self.lineage.visible:
            self.lineage.select_column(event.key, event.column)

    def on_lineage_canvas_apply_requested(self, event: Any) -> None:
        event.stop()
        self.lineage.apply_pending_file(event)

    def on_lineage_canvas_action_requested(self, event: Any) -> None:
        event.stop()
        if not self.lineage.visible:
            return
        if event.action == 'menu':
            self.lineage.menu(event.key, anchor=event.anchor, column=event.column)
        elif event.action == 'close':
            self.lineage.close()
        else:
            self.lineage.perform(event.key, event.action)

    def action_dbt_inspect(self) -> None:
        self.dbt_authoring.inspect()

    def action_dbt_expand_star(self) -> None:
        self.dbt_authoring.expand_star()

    def _active_page(self) -> dict:
        return next((item for item in self.session.workspace["pages"] if item["id"] == self._document_identity), {})

    def _dbt_page(self, home: str, path: str) -> dict | None:
        return next((item for item in self.session.workspace["pages"] if item["source"] == self._workspace_key
                     and (link := item.get("dbt_file")) and link["project_dir"] == home and link["path"] == path), None)

    def _dbt_file_page(self, home: str, path: str, contents: DbtFile, *, text: str | None = None) -> dict:
        return {"id": str(uuid4()), "title": "", "description": "", "cursor": [0, 0], "source": self._workspace_key,
                "document": contents.text if text is None else text, "dialect": self.session.dialect,
                "dbt_file": {"project_dir": home, "path": path, "revision": contents.revision}}

    @staticmethod
    def _read_dbt_page(link: dict[str, str]) -> DbtFile:
        return _dbt_sym("DbtFiles")(link["project_dir"]).read(link["path"])

    def _dbt_draft_reader(self, home: str, *, ai_only: bool = False) -> tuple[Callable[[Any, str], DbtFile], tuple[str, ...]]:
        # Tool calls may run on a worker thread. Capture page state on the UI thread;
        # only immutable text and revision values are consulted alongside the disk file.
        edits = {link["path"]: (draft.authored, link["revision"])
                 for _, link, draft in self._dbt_page_drafts(home) if draft.authored_dirty}

        def read_file(project: Any, path: str) -> DbtFile:
            if ai_only and not project.is_ai_readable(path):
                raise DbtError("Companion configuration files are editable in the UI but excluded from AI context.")
            disk = project.read(path, missing=True)
            if path not in edits:
                return disk
            text, revision = edits[path]
            if disk.revision != revision:
                raise DbtError(f"{path} changed on disk. Review Git Diff or reload before applying.")
            return DbtFile(text, revision, disk.bom)

        return read_file, tuple(
            path for path in edits
            if Path(path).suffix.lower() in {".yml", ".yaml"} and (not ai_only or is_ai_candidate_path(path))
        )

    def _publish_dbt_edits(self, project: Any, drafts: Sequence[Any], document: str | None = None, *,
                           written: dict[str, DbtFile] | None = None) -> str:
        home = str(project.root)
        if self.diff_controller.is_git_init_busy(home):
            raise DbtError("Git initialization is in progress for this project; wait for it to finish before applying AI edits.")
        paths = {draft.path for draft in drafts}
        occupied = []
        for page, link, state in self._dbt_page_drafts(home, all_sources=True):
            occupied.append(link["path"])
            if page["source"] != self._workspace_key and link["path"] in paths and state.dirty:
                raise DbtError(f"An unsaved page for {link['path']} is open in another workspace; no changes were applied.")
        saved = _dbt_sym("save_dbt_drafts")(project, tuple(drafts), occupied=occupied)
        if written is not None:
            written.update(saved)

        # Publish Pages and the editor only after every project file is on disk.
        pages = []
        for page in self.session.workspace["pages"]:
            link = page.get("dbt_file")
            if (page["source"] == self._workspace_key and link and link["project_dir"] == home
                    and (contents := saved.pop(link["path"], None)) is not None):
                page = {**page, "dbt_file": {**link, "revision": contents.revision}, "document": contents.text}
                page.pop("dbt_views", None)
                if page["id"] == self._document_identity:
                    self._dbt_file = page["dbt_file"]
                    self._replace_dbt_draft(self.editor, contents.text, keep_cursor=True)
                    if self._yaml_form_page == page["id"]:
                        try:
                            self._dbt_query_one("YamlForm").refresh_document(contents.text)
                        except _dbt_sym("YamlFormError"):
                            self._yaml_form_page = None  # The new YAML is only editable in RAW.
                    self._remember_dbt_load(contents.text)
            pages.append(page)
        pages.extend(self._dbt_file_page(home, path, contents) for path, contents in saved.items())
        if document is not None:
            if not self._document_identity or self.editor.read_only:
                new_id = str(uuid4())
                pages.append({"id": new_id, "title": "", "document": document, "cursor": [0, 0],
                              "source": self.session.source_key(), "dialect": self.session.dialect})
                self._document_identity = new_id
                self._dbt_file = None
                self._remember_open_page(new_id)
                self.editor.load_text(document)
                self.editor.move_cursor((0, 0))
                self._sync_document_frame()
            else:
                self._replace_dbt_draft(self.editor, document, keep_cursor=True)
        if drafts:
            self._mark_dbt_compile_stale(home)
            self.git_badge.request_status()
        self._capture_workspace()
        stored = self.save_workspace(pages=pages, dbt_views={} if document is not None else None,
                                     **self._workspace_snapshot)
        self._sync_dbt_controls()
        self.dbt_authoring.invalidate()
        if any(not draft.before.revision or draft.path == _dbt_sym("PROJECT_YAML") for draft in drafts):
            self._dbt_query_one("DbtExplorer").refresh_project(force=True)
        changes = ["Query page updated"] if document is not None else []
        for label, created in (("Created", True), ("Updated", False)):
            names = [draft.path for draft in drafts if (not draft.before.revision) == created]
            if names:
                changes.append(label + " " + ", ".join(names))
        status = " · ".join((*changes, "nothing executed"))
        if any(draft.new_model for draft in drafts):
            status += " · Choose Run dbt model from the Run arrow to build the database relation."
        if stored:
            self._set_status(status)
        else:
            status += " Workspace history could not be saved."
        return status

    @on(Button.Pressed, "#dbt-close-file")
    def action_close_dbt_file(self) -> None:
        if (not self.check_action("close_dbt_file", ()) or self._navigation_busy("Close file")
                or not self._finish_yaml_edit()):
            return
        self.ai_panel._flush_chat()
        self._flush_workspace()
        self._dismiss_document_tab(self._document_identity)

    def action_close_all_tabs(self) -> None:
        if (not self.check_action("close_all_tabs", ()) or self._navigation_busy("Close all tabs")
                or not self._finish_yaml_edit()):
            return
        self.ai_panel._flush_chat()
        self._flush_workspace()
        pages = self.session.workspace["pages"]
        changes = {}
        if any(page["source"] == self._workspace_key and page.get("pinned") for page in pages):
            changes["pages"] = [
                {**page, "pinned": False} if page["source"] == self._workspace_key and page.get("pinned") else page
                for page in pages
            ]
        self.lineage.deactivate(close=True)
        self._open_pages = []
        self._restore_page(None)
        self._capture_workspace()
        if self.save_workspace(**changes, **self._workspace_snapshot):
            self._set_status("All tabs closed · drafts kept in Pages")
        else:
            self._refresh_pages()
        self._focus_editor()

    def _dismiss_document_tab(self, page_id: str) -> None:
        query = self._workspace_query
        if query and query.page == page_id and self._navigation_busy("Close file"):
            return
        active = page_id == self._document_identity
        pages = self.session.workspace["pages"]
        target = next((page for page in pages if page["id"] == page_id and page["source"] == self._workspace_key), None)
        if not active and page_id not in self._open_pages:
            return  # The clicked tab no longer belongs to this workspace.
        changes = {}
        if target is not None and target.get("pinned"):
            changes["pages"] = [{**page, "pinned": False} if page is target else page for page in pages]
        self._close_page_tab(page_id)
        if not self._document_identity and self.lineage.graph_edit:
            self.lineage.graph_edit = False
            self.lineage.graph_edit_key = ""
        self._capture_workspace()
        if self.save_workspace(**changes, **self._workspace_snapshot):
            self._set_status("File closed · draft kept in Pages")
        else:
            self._refresh_pages()
        if active or self.query_one("#editor-slot").is_on_screen:
            self._focus_editor()

    def open_dbt_file(self, home: str, path: str, *, row: int | None = None,
                      draft: Any | None = None, autosave: bool = False,
                      keep_lineage: bool = False, focus_editor: bool = True) -> bool:
        """Activate a file, even if its page is already loaded behind Lineage."""
        if (self._closing or not self.session.dbt_enabled or self._workspace_key != self.session.source_key()
                or self._navigation_busy("Open dbt file") or not self._finish_yaml_edit()):
            return False
        self.ai_panel._flush_chat()
        self._flush_workspace()
        page = self._dbt_page(home, path)
        if page is None:
            try:
                # A deletion made by AI has a reviewable empty working side,
                # even when no page for the original file was open at shutdown.
                mgr = self.diff_controller.cached_manager(home)
                review = mgr.file_diff(path) if mgr and mgr.mode == DiffMode.AI_REVIEW else None
                contents = (_dbt_sym("DbtFiles")(home).read(path, missing=bool(review and review.status == "deleted"))
                            if draft is None else draft.before)
            except (DbtError, OSError) as exc:
                self._set_status(str(exc))
                return False
            page = self._dbt_file_page(home, path, contents, text=draft.text if draft else None)
        elif draft is not None:
            self._set_status(f"A draft for {path} already exists in Pages")
            return False
        if self.function_mode:
            self.action_workspace()
        if self._document_identity != page["id"]:
            self._restore_page(page, keep_lineage=keep_lineage)
        if draft is not None and autosave:
            self._dbt_autosave_text = draft.before.text
        if row is not None:
            self.editor.move_cursor((min(row, self.editor.document.line_count - 1), 0))
        if not keep_lineage or focus_editor:
            self.focus_raw_editor(keep_lineage=keep_lineage)
        self._flush_workspace()
        self._refresh_repo_formatting(file_path=path)
        if not self._autosave_error and not autosave:
            self._set_status(f"dbt · {path}")
        return True

    def _linked_dbt_pages(self, home: str, *, all_sources: bool = False):
        for page in self.session.workspace["pages"]:
            if not all_sources and page["source"] != self._workspace_key:
                continue
            current = page["id"] == self._document_identity
            link = self._dbt_file if current else page.get("dbt_file")
            if link and link["project_dir"] == home:
                yield page, link, self._page_document(self.editor.text) if current else page["document"]

    def _active_dbt_draft(self) -> _DbtDraftText:
        assert self._dbt_file is not None
        return _DbtDraftText.from_page(self._dbt_file, self._page_document(self.editor.text), self._dbt_views)

    def _dbt_page_drafts(self, home: str, *, all_sources: bool = False):
        for page, link, text in self._linked_dbt_pages(home, all_sources=all_sources):
            yield page, link, _DbtDraftText.from_page(link, text, page.get("dbt_views", {}))

    def _dbt_project_drafts(self, home: str) -> dict[str, str]:
        return {link["path"]: draft.authored for _, link, draft in self._dbt_page_drafts(home) if draft.authored_dirty}

    def _dbt_open_paths(self, home: str) -> tuple[str, ...]:
        return tuple(link["path"] for _, link, _ in self._linked_dbt_pages(home, all_sources=True))

    def _dbt_rename_dirty(self, home: str) -> frozenset[str]:
        project = _dbt_sym("DbtFiles")(home)
        revisions: dict[str, str | None] = {}
        dirty = set()
        for _, link, draft in self._dbt_page_drafts(home, all_sources=True):
            path = link["path"]
            if not draft.dirty and path not in revisions:
                try:
                    revisions[path] = project.read(path, missing=True).revision
                except (DbtError, OSError):
                    revisions[path] = None
            if draft.dirty or revisions[path] != link["revision"]:
                dirty.add(path)
        return frozenset(dirty)

    def action_dbt_move_model(self, path: str | None = None) -> None:
        if not self._dbt_action_allowed("Move model") or not self._finish_yaml_edit():
            return
        if not (home := self.session.dbt_project_dir):
            self._set_status("Open a dbt project home first.")
            return
        if home != self._dbt_home:
            self._set_status("Open this workspace's dbt project before moving a model.")
            return
        self.palette.close()
        self.push_screen(_dbt_sym("DbtMoveScreen")(self, home, path=path))

    def apply_dbt_file_move(self, home: str, move: Any) -> str:
        if (self._closing or not self.session.dbt_enabled or self.session.dbt_project_dir != home
                or self._workspace_key != self.session.source_key()):
            raise DbtError("The dbt workspace changed; review the move again.")
        if self.diff_controller.is_git_init_busy(home):
            raise DbtError("Git initialization is in progress for this project; wait for it to finish before applying AI edits.")
        with self.session.guard_dbt_files(home, move.source, move.destination):
            saved = _dbt_sym("apply_file_move")(_dbt_sym("DbtFiles")(home), move, dirty=self._dbt_rename_dirty(home),
                                    occupied=self._dbt_open_paths(home))
            return self._finish_dbt_paths(home, {Path(move.source): (move.destination, saved)},
                                          f"Moved {move.source} → {move.destination} · nothing executed")

    def action_dbt_delete_file(self, path: str | None = None) -> None:
        if not self._dbt_action_allowed("Delete file") or not self._finish_yaml_edit():
            return
        home = self.session.dbt_project_dir
        if not home or self._dbt_home != home:
            self._set_status("Open this workspace's dbt project first.")
            return
        self.palette.close()
        self.push_screen(_dbt_sym("DbtDeleteFileScreen")(self, home, path, kind="file"))

    def action_dbt_delete_model(self, path: str | None = None) -> None:
        if not self._dbt_action_allowed("Delete model") or not self._finish_yaml_edit():
            return
        home = self.session.dbt_project_dir
        if not home or self._dbt_home != home:
            self._set_status("Open this workspace's dbt project first.")
            return
        self.palette.close()
        self.push_screen(_dbt_sym("DbtDeleteFileScreen")(self, home, path))

    def action_dbt_delete_test_file(self, path: str | None = None) -> None:
        if not self._dbt_action_allowed("Delete test file") or not self._finish_yaml_edit():
            return
        home = self.session.dbt_project_dir
        if not home or self._dbt_home != home:
            self._set_status("Open this workspace's dbt project first.")
            return
        self.palette.close()
        self.push_screen(_dbt_sym("DbtDeleteFileScreen")(self, home, path, kind="test"))

    def action_dbt_delete_folder(self, path: str | None = None) -> None:
        if not self._dbt_action_allowed("Delete folder") or not self._finish_yaml_edit():
            return
        home = self.session.dbt_project_dir
        if not home or self._dbt_home != home:
            self._set_status("Open this workspace's dbt project first.")
            return
        self.palette.close()
        self.push_screen(_dbt_sym("DbtDeleteFolderScreen")(self, home, path))

    def action_dbt_rename(self, path: str | None = None) -> None:
        target_path = path or (self._dbt_file["path"] if self._dbt_file else "")
        if (not self.session.dbt_enabled or self._modal_open() or self.function_mode
                or not self._dbt_home or not target_path or self.refuse_busy("Rename model")):
            return
        self._flush_workspace()
        self.palette.close()
        self.push_screen(_dbt_sym("DbtRenameScreen")(self, self._dbt_home, target_path))

    def action_dbt_rename_column(self, *, path: str | None = None, column: str = "") -> None:
        if not self.session.dbt_enabled or self._modal_open() or self.function_mode or self.refuse_busy('Rename column'):
            return
        if path and column:
            if not (home := self._dbt_home or self.session.dbt_project_dir):
                self._set_status("Open a dbt project home first.")
                return
            self._flush_workspace()
            self.palette.close()
            self.push_screen(_dbt_sym("DbtRenameScreen")(self, home, path, column_name=column))
            return
        if not self._dbt_file or self.editor.file_format != 'sql':
            return
        views = self._active_page().get('dbt_views', {})
        if self.editor.text == views.get('sql') and views.get('sql') != views.get('jinja'):
            self._set_status('Switch back to the dbt draft before renaming a column')
            return
        self._flush_workspace()
        self.palette.close()
        offset = self.editor._doc().get_index_from_location(self.editor.cursor_location)
        self.push_screen(_dbt_sym("DbtRenameScreen")(self, self._dbt_home, self._dbt_file['path'], column_offset=offset))

    def action_dbt_references(self) -> None:
        if self.session.dbt_enabled and not self.function_mode and not self._modal_open():
            self.palette.close()
            self.dbt_authoring.references()

    def finish_dbt_rename(self, home: str, plan: Any, saved: dict[str, DbtFile]) -> None:
        updates = {Path(edit.path): (edit.destination, saved[edit.destination]) for edit in plan.edits}
        status = f"Renamed {plan.old_name} → {plan.new_name} · {len(saved)} file(s) · nothing executed"
        self._finish_dbt_paths(home, updates, status)

    def _finish_dbt_paths(self, home: str, updates: Mapping[Path, tuple[str | None, DbtFile]], status: str) -> str:
        """Retarget or detach linked pages before autosave can see an old filename."""
        self._mark_dbt_compile_stale(home)
        self.runs.invalidate(home)
        pages = []
        detached = set()
        for item in self.session.workspace["pages"]:
            page = dict(item)
            link = page.get("dbt_file", {})
            if link.get("project_dir") == home and (change := updates.get(Path(link["path"]))) is not None:
                destination, content = change
                converted = page.pop("dbt_views", None)
                if destination is None:
                    detached.add(page["id"])
                    del page["dbt_file"]
                    page.update(document=content.text, title=page["title"] or link["path"], pinned=False)
                    pages.append(page)
                    continue
                page.update(document=content.text, dbt_file={**link, "path": destination, "revision": content.revision})
                if page["id"] == self._document_identity:
                    self.palette.close()
                    self._dbt_file = dict(page["dbt_file"])
                    if converted or self._page_document(self.editor.text) != content.text:
                        caret = self.editor.cursor_location
                        self.editor.load_text(content.text)
                        self.editor.move_cursor(caret)
                    self._remember_dbt_load(content.text)
            elif (views := page.get("dbt_views", {})).get("project_dir") == home:
                # Retain both representations: stale SQL must not become an ordinary runnable page.
                page["dbt_views"] = {**views, "artifact_key": "stale"}
            pages.append(page)
        if detached:
            self._open_pages = [key for key in self._open_pages if key not in detached]
            if self._document_identity in detached:
                self._close_page_tab(self._document_identity)
        self._capture_workspace()
        stored = self.save_workspace(pages=pages, **self._workspace_snapshot)
        if any(destination != path.as_posix() for path, (destination, _) in updates.items()):
            # Confirmed file/folder deletions and moves also retire old review
            # paths that never had a linked Page. Don't wait for a Git poll.
            self.diff_controller.reconcile_external(home)
            self.git_badge.request_status()
        self.ai_panel.target_changed()
        self._sync_dbt_controls()
        self._dbt_query_one("DbtExplorer").refresh_project(force=True)
        self.dbt_authoring.invalidate()
        if not stored:
            raise DbtError(f"{status}. Workspace links could not be saved: {self._autosave_error}")
        self._set_status(status)
        return status

    def _dbt_yaml_drafts(self, home: str) -> dict[str, str]:
        return {path: text for path, text in self._dbt_project_drafts(home).items()
                if Path(path).suffix.lower() in {".yml", ".yaml"}}

    def _open_dbt_properties(self, path: str | None = None, *, resource_key: str = "",
                             open_yaml_form: bool = False) -> None:
        if not self.session.dbt_enabled:
            return
        home = self._dbt_home or (self._dbt_file["project_dir"] if self._dbt_file else "")
        target_path = path or (self._dbt_file["path"] if self._dbt_file else "")
        if not home:
            return
        try:
            opened = False
            model = None
            if resource_key:
                index = self._current_dbt_index(home)
                if index is not None:
                    resource = index.resources.get(resource_key)
                    if resource is not None and resource.properties_path:
                        self.open_dbt_file(home, resource.properties_path, row=resource.properties_row)
                        opened = True
                    elif resource is not None and resource.path and Path(resource.path).suffix.lower() in {".yml", ".yaml"}:
                        self.open_dbt_file(home, resource.path, row=resource.row)
                        opened = True
            if not opened:
                if not target_path:
                    raise DbtError("No YAML properties entry describes this resource.")
                project = _dbt_sym("DbtFiles")(home)
                drafts = self._dbt_yaml_drafts(home)
                model = project.model(target_path, drafts)
                if model is None:
                    if open_yaml_form and not resource_key:
                        raise DbtError("The selected model is no longer available. Refresh dbt Files.")
                    text = (
                        self.editor.text
                        if self._dbt_file and self._dbt_file["path"] == target_path
                        else project.read(target_path).text
                    )
                    entry = project.resource_properties(target_path, text, drafts)
                    if entry is None:
                        raise DbtError("No YAML properties entry describes this SQL file")
                    self.open_dbt_file(home, entry[0], row=entry[1])
                elif self._dbt_page(home, model.properties) or project.read(model.properties, missing=True).revision:
                    self.open_dbt_file(home, model.properties, row=model.row)
                else:
                    before = DbtFile("", "")
                    self.open_dbt_file(home, model.properties,
                                       draft=_dbt_sym("DbtDraft")(model.properties, before, _dbt_sym("add_description")(model, before, "")))
            if open_yaml_form and self._can_edit_yaml() and self._yaml_form_page is None:
                if model and (not self._dbt_file or self._dbt_file['path'] != model.properties):
                    return
                self.action_toggle_yaml_form()
                if (model and self._yaml_form_page is not None
                        and not self._dbt_query_one("YamlForm").select_test_model(model.name, model.version)):
                    self.focus_raw_editor()
                    self._set_status(f"No editable test entry for {model.name} in {model.properties}. Check the YAML.")
        except (DbtError, OSError) as exc:
            self._set_status(str(exc))

    def create_dbt_file(self, home: str, destination: str, text: str, *, model: bool,
                        folder: Any | None, reviewed_path: str | None) -> str:
        if (self._closing or not self.session.dbt_enabled or not home or self.session.dbt_project_dir != home
                or self._workspace_key != self.session.source_key()):
            raise DbtError("The dbt workspace changed; reopen the project before creating a file.")
        path, contents = _dbt_sym("create_project_file")(
            _dbt_sym("DbtFiles")(home), destination, text, model=model, folder=folder,
            occupied=self._dbt_open_paths(home), reviewed_path=reviewed_path,
            allow_companions=(not model and folder is None and reviewed_path is None),
        )
        page = self._dbt_file_page(home, path, contents)
        self._capture_workspace()
        self.save_workspace(pages=[*self.session.workspace["pages"], page], **self._workspace_snapshot)
        self._mark_dbt_compile_stale(home)
        self.dbt_authoring.invalidate()
        explorer = self._dbt_query_one("DbtExplorer")
        if folder is None:
            explorer.refresh_project(force=True)
        else:
            explorer.file_created(folder, path)
        return path

    def action_new_dbt_file(self, *, model: bool = False, folder: Any | None = None,
                            initial_body: str = "", test: bool = False) -> None:
        if not self._dbt_action_allowed("Create dbt file") or not self._finish_yaml_edit():
            return
        if not (home := self.session.dbt_project_dir):
            self._set_status("Open a dbt project home first.")
            return
        workspace, source = self._workspace_key, self.session.source

        def current() -> bool:
            return (not self._closing and self.session.dbt_enabled and self.session.source is source
                    and self._workspace_key == workspace == self.session.source_key()
                    and self.session.dbt_project_dir == home)

        def created(path: str | None) -> None:
            if path and current():
                self.open_dbt_file(home, path)

        def choose(mode: str | None) -> None:
            if mode is None or self._closing:
                return
            if not current():
                self._set_status("The dbt workspace changed. Reopen New Model in the intended project.")
            elif mode == "ai":
                self.start_dbt_model_chat(folder)
            else:
                self.push_screen(_dbt_sym("DbtCreateScreen")(self, home, model=model, folder=folder, initial_body=initial_body), created)

        page = self._document_identity

        def test_selected(selection: str | Any | None) -> None:
            if selection is None or self._closing:
                return
            if not current() or self._document_identity != page:
                self._set_status("The dbt workspace changed. Choose the model again.")
            elif not self._dbt_action_allowed("Add new test"):
                return
            elif isinstance(selection, _dbt_sym("ArtifactFolder")):
                choose("manual")
            elif self._dbt_home != home or not self.is_dbt_model(selection):
                self._set_status("The dbt model or project changed. Refresh dbt Files and choose the model again.")
            else:
                self._open_dbt_properties(selection, open_yaml_form=True)

        self.palette.close()
        if initial_body:
            self.push_screen(_dbt_sym("DbtCreateScreen")(self, home, model=model, folder=folder, initial_body=initial_body), created)
        elif model or (folder is not None and folder.kind == "model"):
            self.push_screen(_dbt_sym("DbtNewModelScreen")(home, folder), choose)
        elif test or (folder is not None and folder.kind == "test"):
            paths = tuple(sorted(self._dbt_query_one("DbtExplorer").model_paths, key=str.casefold))
            self.push_screen(_dbt_sym("DbtModelScreen")(paths, test_folder=folder), test_selected)
        else:
            self.push_screen(_dbt_sym("DbtCreateScreen")(self, home, model=model, folder=folder), created)

    def action_create_dbt_test(self, path: str | None = None) -> None:
        if not self.session.dbt_enabled:
            return
        self._flush_workspace()
        home = self._dbt_home
        try:
            if not home:
                raise DbtError("Open a dbt project home first")
            project = _dbt_sym("DbtFiles")(home)
            active = path or (self._dbt_file["path"] if self._dbt_file and not self.function_mode else None)
            model = project.model(active, self._dbt_yaml_drafts(home)) if active else None
            if model is None:
                paths = project.models()
                if not paths:
                    raise DbtError("No dbt models found under model-paths")
                workspace = self._workspace_key

                def selected(chosen_path: str | None) -> None:
                    if chosen_path and workspace == self._workspace_key and home == self._dbt_home:
                        self.open_dbt_file(home, chosen_path)
                        if self._dbt_file and self._dbt_file["path"] == chosen_path:
                            self.action_create_dbt_test(chosen_path)

                self.push_screen(_dbt_sym("DbtModelScreen")(paths), selected)
            else:
                workspace = self._workspace_key

                def open_test(draft: Any | None) -> None:
                    if draft is not None and workspace == self._workspace_key and home == self._dbt_home:
                        self.open_dbt_file(home, draft.path, draft=draft, autosave=True)

                self.push_screen(_dbt_sym("DbtTestScreen")(self.session, project, model), open_test)
        except (DbtError, OSError) as exc:
            self._set_status(str(exc))

    def action_add_column_test(self, path: str | None = None, *, column: str = "",
                               columns: tuple[str, ...] = (), choice: Any | None = None) -> None:
        """Review a column test, or apply an explicit no-input choice from the graph."""
        if not self._dbt_action_allowed("Add column test") or not self._finish_yaml_edit():
            return
        # A picker choice must not autosave a dirty linked file before checking it.
        if choice is None:
            self._flush_workspace()
        home = self._dbt_home
        target_path = path or (self._dbt_file["path"] if self._dbt_file and not self.function_mode else "")
        try:
            if not home or not target_path:
                raise DbtError("Select a dbt model first.")
            project = _dbt_sym("DbtFiles")(home)
            model = project.model(target_path, self._dbt_yaml_drafts(home))
            if model is None:
                raise DbtError("Select a dbt model to add a column test.")
            edit = _dbt_sym("ColumnTestEdit")(self, home, model, choice)
            if choice is not None:
                if column not in columns or not column or column.strip() != column:
                    raise DbtError('Select a valid model column first.')
                if not choice.needs_input:
                    edit.apply(edit.plan(column, choice.name, '', choice.tests))
                    return
        except (DbtError, OSError) as exc:
            self._set_status(str(exc))
            return
        workspace = self._workspace_key

        def done(result: tuple[str, str] | None) -> None:
            if not result or workspace != self._workspace_key or home != self._dbt_home:
                return
            kind, dest = result
            if kind == "singular":
                self.action_create_dbt_test(path=dest)

        self.palette.close()
        self.push_screen(_dbt_sym("DbtColumnTestScreen")(edit, columns=columns, initial_column=column), done)

    def action_dbt_definition(self, offset: int | None = None, *, prefer_alias_definition: bool = False) -> None:
        if self._modal_open() or not self._workspace_ready:
            return
        if self.dbt_authoring.open_definition(offset, prefer_alias_definition=prefer_alias_definition):
            return
        editor = self.active_sql_editor()
        if (self.function_mode or not self._dbt_home or editor.file_format != "sql"
                or offset is None and not editor.selection.is_empty):
            return
        if offset is None:
            offset = editor._doc().get_index_from_location(editor.cursor_location)
        document = self.editor.text
        home = self._dbt_home
        try:
            call = _dbt_sym("reference_at")(document, offset)
            if call is None and not has_query_jinja(document, dialect=self.session.dialect):
                project = self.session.dbt_project(home)
                expression = project.relation_call_at(document, offset, **self._dbt_conversion_target())
                call = _dbt_sym("reference_at")(expression, 0) if expression else None
            if call is not None:
                cached = self.dbt_authoring._index
                if cached is not None and str(cached.project.root) == home:
                    resolved = cached.resolve(*call)
                    if resolved is not None and resolved.path:
                        self.open_dbt_file(home, resolved.path, row=resolved.row)
                        return
                path, row = _dbt_sym("DbtFiles")(home).definition(*call, drafts=self._dbt_yaml_drafts(home))
                self.open_dbt_file(home, path, row=row)
        except (DbtError, OSError) as exc:
            self._set_status(str(exc))

    @on(QueryTextArea.DefinitionRequested)
    def _dbt_definition_clicked(self, event: QueryTextArea.DefinitionRequested) -> None:
        self.action_dbt_definition(event.offset, prefer_alias_definition=True)

    def _save_active_dbt_file(self, text: str, *, explicit: bool = False) -> bool:
        link = self._dbt_file
        if link is None:
            return False
        # Observe each edit once. A conflict leaves the draft in Pages, and
        # cursor moves must not keep retrying the same failed write.
        self._dbt_autosave_text = text
        draft = _DbtDraftText.from_page(link, text, self._dbt_views)
        if not explicit and not draft.dirty:
            return True
        try:
            project = _dbt_sym("DbtFiles")(link["project_dir"])
            if not draft.dirty:
                if project.read(link["path"]).revision != link["revision"]:
                    raise DbtError(f"{link['path']} changed on disk. Review Git Diff or reload before saving.")
                return True
            if draft.edited_preview or (self._dbt_views and not has_query_jinja(draft.authored, dbt_file=True)
                    and has_query_jinja(project.read(link["path"], missing=True).text, dbt_file=True)):
                raise DbtError(f"Switch {link['path']} back to dbt to autosave without losing its template.")
            saved = project.save(link["path"], draft.authored, link["revision"])
        except (DbtError, OSError) as exc:
            if not self._closing:
                self._set_status(f"dbt file not saved · {exc}")
            return False
        new = not link["revision"]
        self._dbt_file = {**link, "revision": saved.revision}
        self._mark_dbt_compile_stale(link["project_dir"])
        if not self._closing:
            self.git_badge.request_status()
            self._sync_dbt_controls()
            self.dbt_authoring.saved(link["project_dir"], link["path"], saved.text, new=new)
            self.ai_panel.target_changed()
            if new or link["path"] == "dbt_project.yml":
                self._dbt_query_one("DbtExplorer").refresh_project(force=True)
            if Path(link["path"]).name.casefold() in REPO_FORMAT_CONFIG_NAMES:
                self.session.invalidate_repo_formatting(link["project_dir"])
                self._refresh_repo_formatting()
            self._set_status(f"Autosaved {link['path']} · nothing executed")
        return True

    def reload_dbt_file(self) -> None:
        if not self.session.dbt_enabled or self._dbt_file is None or self.function_mode or not self._finish_yaml_edit():
            return
        try:
            disk = self._read_dbt_page(self._dbt_file)
        except (DbtError, OSError) as exc:
            self._set_status(str(exc))
            return
        self._replace_dbt_draft(self.editor, disk.text)
        self._dbt_file["revision"] = disk.revision
        self._remember_dbt_load(disk.text)
        self._sync_dbt_controls()
        self.dbt_authoring.invalidate()
        self._flush_workspace()
        self._set_status(f"Reloaded {self._dbt_file['path']} · undo to restore the draft")

    def _unsaved_dbt_draft_paths(self) -> tuple[str, ...]:
        """Return project-relative paths of open dbt drafts whose editor text differs from disk revision."""
        home = self._dbt_home
        if not home or not self.session.dbt_enabled:
            return ()
        dirty = {
            str(link["path"])
            for _, link, draft in self._dbt_page_drafts(home)
            if draft.dirty and link.get("path")
        }
        return tuple(sorted(dirty))

    @on(Button.Pressed, "#git-status")
    def action_git_status(self) -> None:
        if not self._modal_open():
            self.git_badge.open_status(
                reconcile=lambda root, git_changed: self.reconcile_workspace(
                    self._dbt_home,
                    repo_root=root,
                    git_changed=git_changed,
                    check_repo_kind=True,
                    refresh_destination=True,
                ),
                open_terminal=lambda root, cmd: self.action_run_terminal_command(
                    initial_command=cmd,
                    initial_mode="interactive",
                    cwd_override=root,
                ),
                unsaved_drafts=self._unsaved_dbt_draft_paths,
            )

    def _enclosing_git_root(self, home: str | Path | None = None) -> Path | None:
        status = self.git_badge._snapshot[0]
        if status is not None and (not home or str(status.home or "") == str(home)):
            return status.root
        candidate = home or self._dbt_home or self.session.dbt_project_dir
        if not candidate:
            return None
        try:
            start = Path(candidate).expanduser().resolve()
        except OSError:
            return None
        for parent in (start, *start.parents):
            if (parent / ".git").exists():
                return parent
        return None

    def schedule_reconcile_workspace(
        self,
        home: str | None = None,
        *,
        paths: Iterable[str] | None = None,
        repo_root: Path | None = None,
        git_changed: bool = False,
        check_repo_kind: bool = False,
        reload_clean_pages: bool = True,
        refresh_explorer: bool = True,
        invalidate_index: bool = True,
        refresh_destination: bool = False,
        status_prefix: str = "",
        delay: float = 0.12,
    ) -> None:
        """Debounced, coalescing scheduler for cascading external file events (e.g. git checkout, dbt deps)."""
        if not self.is_mounted or self._closing or not self._workspace_ready:
            return
        pending = self._pending_reconcile
        incoming_paths = None if paths is None else {p.replace("\\", "/").lstrip("./") for p in paths}
        if pending is None:
            self._pending_reconcile = {
                "home": home,
                "paths": incoming_paths,
                "repo_root": repo_root,
                "git_changed": git_changed,
                "check_repo_kind": check_repo_kind,
                "reload_clean_pages": reload_clean_pages,
                "refresh_explorer": refresh_explorer,
                "invalidate_index": invalidate_index,
                "refresh_destination": refresh_destination,
                "status_prefix": status_prefix,
            }
        else:
            if home:
                pending["home"] = home
            if repo_root is not None:
                pending["repo_root"] = repo_root
            if pending["paths"] is None or incoming_paths is None:
                pending["paths"] = None
            else:
                pending["paths"].update(incoming_paths)
            pending["git_changed"] = pending["git_changed"] or git_changed
            pending["check_repo_kind"] = pending["check_repo_kind"] or check_repo_kind
            pending["reload_clean_pages"] = pending["reload_clean_pages"] or reload_clean_pages
            pending["refresh_explorer"] = pending["refresh_explorer"] or refresh_explorer
            pending["invalidate_index"] = pending["invalidate_index"] or invalidate_index
            pending["refresh_destination"] = pending["refresh_destination"] or refresh_destination
            if status_prefix:
                pending["status_prefix"] = status_prefix

        if self._reconcile_timer is not None:
            self._reconcile_timer.stop()
        self._reconcile_timer = self.set_timer(delay, self._flush_scheduled_reconcile)

    def _flush_scheduled_reconcile(self) -> None:
        self._reconcile_timer = None
        pending = self._pending_reconcile
        self._pending_reconcile = None
        if pending is None or not self.is_mounted or self._closing or not self._workspace_ready:
            return
        self.reconcile_workspace(
            pending["home"],
            paths=pending["paths"],
            repo_root=pending["repo_root"],
            git_changed=pending["git_changed"],
            check_repo_kind=pending["check_repo_kind"],
            reload_clean_pages=pending["reload_clean_pages"],
            refresh_explorer=pending["refresh_explorer"],
            invalidate_index=pending["invalidate_index"],
            refresh_destination=pending["refresh_destination"],
            status_prefix=pending["status_prefix"],
        )

    def reconcile_workspace(
        self,
        home: str | None = None,
        *,
        paths: Iterable[str] | None = None,
        repo_root: Path | None = None,
        git_changed: bool = False,
        check_repo_kind: bool = False,
        reload_clean_pages: bool = True,
        refresh_explorer: bool = True,
        invalidate_index: bool = True,
        refresh_destination: bool = False,
        status_prefix: str = "",
    ) -> ReconcileReport:
        """Shared Workspace Reconciliation Hook across enclosing repo, open drafts, AI reviews, Git, and Lineage."""
        if not self.is_mounted or self._closing or not self._workspace_ready:
            return ReconcileReport()
        active_home = home or self._dbt_home or (self.session.dbt_project_dir if self.session.dbt_enabled else "")
        resolved_repo = repo_root.expanduser().resolve() if repo_root is not None else self._enclosing_git_root(active_home)
        filter_paths = {p.replace("\\", "/").lstrip("./") for p in paths} if paths is not None else None

        def _home_in_scope(project_dir: str) -> bool:
            if not project_dir:
                return False
            if active_home and project_dir == active_home:
                return True
            if resolved_repo is not None:
                try:
                    return Path(project_dir).expanduser().resolve().is_relative_to(resolved_repo)
                except OSError:
                    return False
            return False

        reloaded_pages: list[str] = []
        missing_pages: list[str] = []
        conflicting_dirty: list[str] = []
        affected_homes: set[str] = set()
        if active_home:
            affected_homes.add(active_home)

        pages: list[dict] = []
        pages_changed = False
        projects_cache: dict[str, Any] = {}
        active_id = self._document_identity
        pending_yaml = self._dbt_ext is not None and self._yaml_form_page == active_id and self._dbt_query_one("YamlForm").dirty

        def _get_project(project_dir: str) -> Any:
            if project_dir not in projects_cache:
                try:
                    projects_cache[project_dir] = open_project_files(project_dir)
                except (DbtError, OSError):
                    projects_cache[project_dir] = None
            return projects_cache[project_dir]

        def _path_in_filter(project_dir: str, rel_path: str) -> bool:
            if filter_paths is None:
                return True
            norm_rel = rel_path.replace("\\", "/").lstrip("./")
            if norm_rel in filter_paths:
                return True
            if resolved_repo is not None:
                try:
                    full = (Path(project_dir).expanduser().resolve() / norm_rel).resolve()
                    if full.is_relative_to(resolved_repo) and full.relative_to(resolved_repo).as_posix() in filter_paths:
                        return True
                except (OSError, ValueError):
                    pass
            return False

        for item in self.session.workspace["pages"]:
            page = dict(item)
            link = page.get("dbt_file")
            if not link or not _home_in_scope(link.get("project_dir", "")):
                pages.append(page)
                continue
            project_dir = link["project_dir"]
            rel = link["path"]
            affected_homes.add(project_dir)
            if not _path_in_filter(project_dir, rel):
                views = page.get("dbt_views")
                if views and views.get("project_dir") == project_dir and views.get("artifact_key") != "stale":
                    page["dbt_views"] = {**views, "artifact_key": "stale"}
                    pages_changed = True
                pages.append(page)
                continue

            # Compute dirty state against the live buffer when this is the active page.
            if page["id"] == active_id and self._dbt_file and self._dbt_file.get("path") == rel:
                doc_text = self._page_document(self.editor.text)
                views = self._dbt_views or page.get("dbt_views") or {}
                cur_link = self._dbt_file
            else:
                doc_text = page.get("document", "")
                views = page.get("dbt_views") or {}
                cur_link = link
            draft_state = _DbtDraftText.from_page(cur_link, doc_text, views)
            project = _get_project(project_dir)
            if project is None:
                pages.append(page)
                continue
            try:
                disk = project.read(rel, missing=True)
            except (DbtError, OSError):
                pages.append(page)
                continue

            if disk.revision == cur_link.get("revision", ""):
                if git_changed and (v := page.get("dbt_views")) and v.get("artifact_key") != "stale":
                    page["dbt_views"] = {**v, "artifact_key": "stale"}
                    pages_changed = True
                pages.append(page)
                continue

            if draft_state.dirty or (page["id"] == active_id and pending_yaml):
                # Never overwrite dirty drafts; flag divergence and mark stale views.
                conflicting_dirty.append(rel)
                if (v := page.get("dbt_views")) and v.get("artifact_key") != "stale":
                    page["dbt_views"] = {**v, "artifact_key": "stale"}
                    pages_changed = True
                pages.append(page)
                continue

            if not reload_clean_pages:
                pages.append(page)
                continue

            if not disk.revision:
                # Clean linked file was removed on disk (e.g. branch switch / pull / command).
                missing_pages.append(rel)
                page.pop("dbt_views", None)
                page.pop("dbt_file", None)
                page["title"] = page.get("title") or rel
                page["pinned"] = False
                pages_changed = True
                if page["id"] == active_id:
                    self._dbt_file = None
                    self._yaml_form_page = None
                    self._sync_yaml_view()
                pages.append(page)
                continue

            # Clean linked file changed on disk: reload silently preserving cursor.
            reloaded_pages.append(rel)
            page.pop("dbt_views", None)
            new_link = {**cur_link, "revision": disk.revision}
            page.update(document=disk.text, dbt_file=new_link)
            pages_changed = True
            if page["id"] == active_id:
                self.palette.close()
                self._dbt_file = dict(new_link)
                caret = self.editor.cursor_location
                self.editor.load_text(disk.text)
                max_row = max(0, self.editor.document.line_count - 1)
                self.editor.move_cursor((min(caret[0], max_row), caret[1]))
                self._remember_dbt_load(disk.text)
                if self._yaml_form_page == active_id:
                    try:
                        self._dbt_query_one("YamlForm").open_document(disk.text, Path(rel).name)
                    except _dbt_sym("YamlFormError"):
                        self._yaml_form_page = None
                        self._sync_yaml_view()
            pages.append(page)

        if pages_changed:
            self._capture_workspace()
            self.save_workspace(pages=pages, **self._workspace_snapshot)

        for project_dir in affected_homes:
            self._mark_dbt_compile_stale(project_dir)
            if git_changed or reloaded_pages or missing_pages:
                self.runs.invalidate(project_dir)

        repo_changed, ai_flagged = self.diff_controller.reconcile_external(
            active_home or None,
            check_repo_kind=check_repo_kind or git_changed,
            repo_root=resolved_repo,
        )
        if self.inline_git:
            self.inline_git.sync(force=True)
        self.ai_panel.target_changed()
        self._sync_dbt_controls()
        self.git_badge.request_status()

        if self.session.dbt_enabled and active_home:
            if refresh_explorer:
                try:
                    self._dbt_query_one("DbtExplorer").refresh_project(force=True)
                except Exception:
                    pass
            if invalidate_index:
                self.dbt_authoring.invalidate()
            if refresh_destination or git_changed or (filter_paths and "dbt_project.yml" in filter_paths):
                self._refresh_dbt_destination()
            self.session.invalidate_repo_formatting(active_home)
            self._refresh_repo_formatting()

        self.refresh_model_badges()

        report = ReconcileReport(
            reloaded_pages=tuple(reloaded_pages),
            missing_pages=tuple(missing_pages),
            conflicting_dirty_pages=tuple(conflicting_dirty),
            repo_changed=repo_changed,
            git_head_changed=git_changed,
            ai_reviews_flagged=ai_flagged,
        )

        notes: list[str] = []
        if status_prefix:
            notes.append(status_prefix)
        if report.reloaded_pages:
            notes.append(f"reloaded {len(report.reloaded_pages)} clean file(s)")
        if report.missing_pages:
            notes.append(f"{len(report.missing_pages)} deleted file(s) detached")
        if report.conflicting_dirty_pages:
            notes.append(f"kept {len(report.conflicting_dirty_pages)} dirty draft(s) — review Git Diff")
        if report.ai_reviews_flagged:
            notes.append(f"{report.ai_reviews_flagged} AI review file(s) externally modified")
        if notes:
            self._set_status(" · ".join(notes))
        return report

    @on(Button.Pressed, "#header-command")
    def _header_command_pressed(self) -> None:
        self.action_run_terminal_command()

    def _record_command_history(self, raw_command: str, parsed_dbt: Any | None) -> None:
        """Keep recent session commands per workspace without retaining sensitive --vars/--args."""
        clean = raw_command.strip()
        if not clean:
            return
        if parsed_dbt is not None and (parsed_dbt.vars_override or parsed_dbt.macro_args):
            return
        bucket = self._command_history.setdefault(self._workspace_key, [])
        if clean in bucket:
            bucket.remove(clean)
        bucket.insert(0, clean)
        del bucket[20:]

    @staticmethod
    def _format_cli_run_label(parsed: Any) -> str:
        verb = "source freshness" if parsed.subcommand == "source-freshness" else parsed.subcommand
        parts = [f"dbt {verb}"]
        if parsed.target_override:
            parts.append(f"-t {parsed.target_override}")
        if parsed.named_selector:
            parts.append(f"--selector {parsed.named_selector}")
        elif parsed.select:
            parts.append(f"-s {' '.join(parsed.select)}")
        if parsed.exclude:
            parts.append(f"--exclude {' '.join(parsed.exclude)}")
        if parsed.macro_name:
            parts.append(parsed.macro_name)
        if parsed.full_refresh:
            parts.append("--full-refresh")
        label = " ".join(parts)
        return label if len(label) <= 64 else label[:61] + "…"

    def _execute_parsed_dbt_command(self, home: str, parsed: Any) -> None:
        """Dispatch a structured dbt CLI command through the rich Runs sidebar with target protection."""
        assert parsed.dbt_command is not None
        if not self._dbt_action_allowed(f"dbt {parsed.subcommand}"):
            return
        if not self.session.dbt_enabled or self.session.dbt_project_dir != home:
            self._set_status("The dbt project changed. Reopen Command to run.")
            return
        self._flush_workspace()
        settings = self.session.dbt_target_settings(home)
        runtime = _dbt_sym("UV_RUN_DBT_RUNTIME") if parsed.use_uv_runtime else self.session.dbt_runtime_path
        selection_settings = _dbt_sym("DbtTargetSettings")(
            profiles_path=parsed.profiles_dir or settings.profiles_path,
            override=parsed.target_override or settings.override,
        )
        try:
            project = _dbt_sym("DbtFiles")(home)
            resolved_target = selection_settings.resolve(project.root, project.config)
            if resolved_target is None and parsed.dbt_command != "debug":
                raise DbtError("No dbt profile found. Check profile: in dbt_project.yml and Path to dbt Profiles.")
            self.session.check_dbt_dispatch(resolved_target)
        except (DbtError, OSError) as exc:
            self._set_status(str(exc) if isinstance(exc, DbtError) else "Cannot resolve dbt project or target.")
            return

        once: Any | None = (
            resolved_target
            if resolved_target is not None and (not self._destination_resolved or resolved_target != self._destination_target)
            else None
        )
        select_str = " ".join(parsed.select)
        exclude_str = " ".join(parsed.exclude)
        dbt_cmd = parsed.dbt_command

        def prepare(values: str) -> Any:
            return _dbt_sym("prepare_dbt_run")(
                home, "", "", selection_settings, dbt_cmd,
                runtime_path=runtime,
                named_selector=parsed.named_selector,
                state_path=parsed.state_path,
                defer=parsed.defer,
                vars_override=values,
                select=select_str,
                exclude=exclude_str,
                compile_report=(dbt_cmd == "compile"),
                full_refresh=parsed.full_refresh,
                threads=parsed.threads,
                fail_fast=parsed.fail_fast,
                store_failures=parsed.store_failures,
                indirect_selection=parsed.indirect_selection,
                macro_name=parsed.macro_name,
                macro_args=parsed.macro_args,
                allow_unselected=True,
            )

        self._launch_dbt(
            prepare,
            label=self._format_cli_run_label(parsed),
            vars_override=parsed.vars_override,
            once=once,
        )

    def action_run_terminal_command(
        self,
        *,
        initial_command: str = "",
        initial_mode: CommandMode = "non_interactive",
        cwd_override: Path | None = None,
    ) -> None:
        """Open the command runner modal with workspace dbt IntelliSense and terminal execution."""
        if not self._workspace_ready or self._modal_open() or self._closing:
            return
        if self.runs.busy:
            self._set_status("Wait for or cancel the active run before starting another command.")
            return
        home = self._dbt_home or (self.session.dbt_project_dir if self.session.dbt_enabled else "")
        project_root = cwd_override or (Path(home) if home else None)
        repo_root = self._enclosing_git_root(home) if home else cwd_override
        history = tuple(self._command_history.get(self._workspace_key, ()))
        origin_workspace = self._workspace_key

        def chosen(launch: CommandLaunch | None) -> None:
            if launch is None or self._closing or self._workspace_key != origin_workspace:
                return
            self._record_command_history(launch.raw_command, launch.parsed_dbt)
            dbt_dir = self.session.dbt_project_dir if self.session.dbt_enabled else ""
            if (
                launch.spec.mode == "non_interactive"
                and launch.parsed_dbt is not None
                and launch.parsed_dbt.structured
                and dbt_dir
                and launch.spec.cwd.resolve() == Path(dbt_dir).resolve()
            ):
                self._execute_parsed_dbt_command(dbt_dir, launch.parsed_dbt)
            else:
                self.execute_command_spec(launch.spec)

        self.push_screen(
            CommandRunnerScreen(
                self,
                project_root=project_root,
                repo_root=repo_root,
                initial_command=initial_command,
                initial_mode=initial_mode,
                history=history,
            ),
            chosen,
        )

    def execute_command_spec(
        self,
        spec: CommandSpec,
        *,
        trusted: bool = False,
        suspend_factory: Callable[[], AbstractContextManager[object]] | None = None,
        interactive_runner: Callable[[CommandSpec], int] | None = None,
    ) -> None:
        """Gate project-defined tasks behind trust, then run in non-interactive or interactive mode."""
        if self._closing:
            return
        # Flush pending editor drafts before fingerprinting task definitions or launching processes,
        # so an unsaved edit to a Makefile/task file cannot slip in after trust verification.
        self._flush_workspace()
        try:
            self.ai_panel._flush_chat()
        except Exception:
            pass

        intent_spec = spec
        fingerprint_changed = False
        if spec.project_defined:
            try:
                refreshed = refresh_command_spec_trust(spec)
                fingerprint_changed = bool(spec.trust_fingerprint and refreshed.trust_fingerprint != spec.trust_fingerprint)
                spec = refreshed
                intent_spec = spec
            except CommandRunnerError as exc:
                self._set_status(str(exc))
                return
        is_trusted = (trusted and not fingerprint_changed) or not spec.project_defined or (
            bool(spec.trust_fingerprint) and self.session.is_task_trusted(spec.trust_fingerprint)
        )
        if not is_trusted:
            def trust_decision(choice: str | None) -> None:
                if choice not in {"once", "workspace"}:
                    self._set_status("Project task cancelled (not trusted).")
                    return
                if choice == "workspace" and spec.trust_fingerprint:
                    try:
                        self.session.trust_task(spec.trust_fingerprint)
                    except ValueError as exc:
                        self._set_status(str(exc))
                        return
                self.execute_command_spec(
                    spec,
                    trusted=True,
                    suspend_factory=suspend_factory,
                    interactive_runner=interactive_runner,
                )

            self.push_screen(TaskTrustScreen(spec), trust_decision)
            return

        home = self._dbt_home or (self.session.dbt_project_dir if self.session.dbt_enabled else "")
        repo_root = self._enclosing_git_root(home) if home else None
        if self._dbt_ext is not None and (home or self.session.dbt_runtime_path):
            settings = self.session.dbt_target_settings(home) if home else None
            ctx = _dbt_sym("resolve_dbt_command_context")(
                Path(home) if home else None,
                runtime_override=self.session.dbt_runtime_path,
                target_settings=settings,
            )
            try:
                spec = _dbt_sym("apply_dbt_runtime_to_spec")(spec, ctx, guard=self.session.check_dbt_dispatch)
            except CommandRunnerError as exc:
                self._set_status(str(exc))
                return

        def rerun_intent() -> None:
            # Always re-verify project task fingerprints and current dbt runtime/target on rerun.
            self.execute_command_spec(
                intent_spec,
                trusted=False,
                suspend_factory=suspend_factory,
                interactive_runner=interactive_runner,
            )

        def on_reconcile(changes: FingerprintDiff) -> None:
            if changes.changed:
                self.reconcile_workspace(
                    home or None,
                    paths=None if changes.git_changed else changes.changed_paths,
                    repo_root=repo_root,
                    git_changed=changes.git_changed,
                    check_repo_kind=changes.repo_kind_changed,
                    refresh_destination=changes.git_changed or any(
                        p in {"dbt_project.yml", "profiles.yml"} for p in changes.changed_paths
                    ),
                    status_prefix=f"Reconciled after {spec.display_label}",
                )

        if spec.mode == "non_interactive":
            self.runs.start_command(spec, trusted=True, on_reconcile=on_reconcile, rerun=rerun_intent)
            return

        # Interactive mode: suspend TUI, hand over active terminal session, resume cleanly.
        project_root = Path(home) if home else spec.cwd
        suspend_cm = suspend_factory or self.suspend
        try:
            with duckdb_handoff_guard(self.session.source):
                result = run_command_interactive(
                    spec,
                    suspend_cm,
                    project_root=project_root,
                    repo_root=repo_root,
                    trusted=True,
                    runner=interactive_runner,
                )
        except CommandRunnerError as exc:
            self._set_status(str(exc))
            return

        self.show_runs()
        self.runs.record_command_result(spec, result, rerun=rerun_intent)
        if result.changes.changed:
            on_reconcile(result.changes)
        else:
            self._set_status(f"{spec.display_label} · {result.status} (exit {result.exit_code})")

    def action_dbt_diff(self) -> None:
        if not self.session.dbt_enabled or self._dbt_file is None or self.function_mode:
            return
        explorer = self._dbt_query_one("DbtExplorer")
        explorer.run_worker(explorer.show_diff(self._dbt_home, self._dbt_file["path"], self.editor.text,
                                               self._document_identity), group="dbt-diff", exclusive=True, exit_on_error=False)

    def _replace_dbt_draft(self, editor: TextArea, text: str, *, keep_cursor: bool = False) -> None:
        cursor = editor.cursor_location if keep_cursor else (0, 0)
        editor.history.checkpoint()
        doc = editor.document
        assert isinstance(doc, Document)
        end = doc.get_location_from_index(len(editor.text))
        editor.replace(text, (0, 0), end, maintain_selection_offset=False)
        editor.move_cursor(cursor)
        editor.history.checkpoint()
        for palette in self.query(CommandPalette):
            palette.close()
        self.ai_panel.target_changed()

    def action_query_to_fn(self) -> None:
        """Open a new function draft without saving or rewriting the document."""
        if self.editor.file_format != "sql" or self.editor.read_only:
            return
        self._open_fn(new_body=self.editor.text, restore_draft=False)

    @on(Button.Pressed, "#query-to-fn")
    def _query_to_fn_clicked(self) -> None:
        self.action_query_to_fn()

    @on(Button.Pressed, "#results-copy")
    def _copy_results_clicked(self) -> None:
        self._active_results_table().action_copy_selection()

    @on(Button.Pressed, "#results-export")
    def _export_results_clicked(self) -> None:
        self.action_export_results()

    def action_export_results(self) -> None:
        if self._modal_open():
            return
        if self.query_one("#result-tabs", TabbedContent).active == "tab-plan":
            self._set_status("A query plan has no rows to export.")
            return
        self.palette.close()
        self._active_results_table().action_export()

    def start_dbt_model_chat(self, folder: Any | None) -> None:
        if self.function_mode:
            self.action_workspace()
        self.ai_panel.new_chat(self.dbt_model_chat_target(folder.path.as_posix() if folder else ""))

    def action_ai(self) -> None:
        """Open the in-layout assistant without changing the document."""
        if self._modal_open():
            return
        self.palette.close()
        self.ai_panel.open(editor=True)

    def _return_from_ai(self) -> None:
        """Fix C08: closing/hiding AI from Function mode keeps Function mode and focuses FnEditor."""
        if self.function_mode:
            self.workspace_layout.show_editor()
            self.function_editor.query_one("#fn-body").focus()
            return
        self.action_workspace()

    def fix_problem(self, message: str, *, advice_only: bool = False) -> None:
        """Start a fresh request on the verified target, without steering its existing chat."""
        if self._modal_open():
            return
        config = self.session.ai_config
        if not config.base_url or not config.model or self.session.ai_credentials_missing:
            self.notify("Configure or unlock the AI provider in Settings, then retry the request. Nothing was sent.")
            self.push_screen(AIProviderScreen(self))
            return
        self.palette.close()
        self.ai_panel.fix_problem(message, advice_only=advice_only)

    def action_open_chat_model(self) -> None:
        target = self._ai_target()
        if not target.dbt_home or self._modal_open() or self._navigation_busy("Open dbt model"):
            return
        paths = self._dbt_query_one("DbtExplorer").model_paths
        if not paths:
            self.ai_panel._status("No indexed models in this project. Refresh its Files list.")
            return

        def selected(path: str | None) -> None:
            if path and target == self._ai_target() and self.is_dbt_model(path):
                self.open_dbt_file(target.dbt_home, path)
                if self._dbt_file and self._dbt_file["path"] == path:
                    self.action_ai()

        self.push_screen(_dbt_sym("DbtModelScreen")(tuple(sorted(paths, key=str.casefold))), selected)

    @on(Button.Pressed, "#nav-ai")
    def action_conversations(self) -> None:
        """Reveal recent conversations without changing the query document."""
        if self._modal_open():
            return
        self.palette.close()
        self.ai_panel.open()
        tabs = self.query_one(ConversationTabs)
        if self.ai_panel.display and tabs.has_choices and not self.ai_panel.busy:
            tabs.focus()

    @on(ConversationTabs.Selected)
    def _conversation_selected(self, event: ConversationTabs.Selected) -> None:
        event.stop()
        self.open_ai_chat(event.chat_id)

    @on(ConversationTabs.NewChatRequested)
    def _new_conversation(self, event: ConversationTabs.NewChatRequested) -> None:
        event.stop()
        self.ai_panel.action_clear()

    def open_ai_chat(self, chat_id: str | None, *, reveal: bool = True) -> None:
        chat = self.ai_chats.chats.get(chat_id) if chat_id else None
        if chat is None:
            return
        try:
            function_mode = json.loads(chat.target_key)[0] == "function"
        except (ValueError, TypeError, IndexError):
            function_mode = False
        if self._modal_open():
            return
        if chat.source_key != self._workspace_key:
            return
        if function_mode:
            self._open_fn(reveal_list=False)
        elif self.function_mode:
            self.action_workspace()
        self.ai_panel.select_chat(chat.id, reveal=reveal)

    def _open_fn(self, focus: str = "", new_name: str = "", new_body: str = "", *,
                 restore_draft: bool = True, reveal_list: bool = True) -> None:
        """Open the function editor while keeping the workspace mounted."""
        if self._modal_open() or self._navigation_busy("Function library") or not self._finish_yaml_edit():
            return
        if reveal_list and not self.session.pane_visibility["schema"]:
            if not self.update_settings(panes={"schema": True}):
                return
        self.query_one(FindBar).close(restore_focus=False)
        self.palette.close()
        self.ai_panel._flush_chat()
        self._flush_workspace()
        if not self._function_started or not restore_draft or focus or new_name or new_body:
            self.function_editor.start_draft(focus=focus, new_name=new_name, new_body=new_body)
        self._function_started = True
        self.function_editor._queue_draft_save()
        self.function_editor._draw_list()
        self.function_mode = True
        self._sync_layout()
        if reveal_list:
            self.query_one("#explorer-tabs", TabbedContent).active = "tab-functions"
        self.ai_panel.target_changed()
        self.save_workspace(active_view="function")
        self.function_editor.query_one("#fn-name").focus()

    def action_workspace(self) -> None:
        """Return to the unchanged query, preserving draft, chat and pane sizes."""
        if self._modal_open():
            return
        self.query_one(FindBar).close(restore_focus=False)
        self.function_editor.flush_draft()
        self.function_editor.query_one(CommandPalette).close()
        self.ai_panel._flush_chat()
        was_function = self.function_mode
        self.function_mode = False
        self._sync_layout()
        self.ai_panel.target_changed()
        self.save_workspace(active_view="workspace")
        if not was_function and self.lineage.visible and not self.lineage.editor_visible:
            self.lineage.canvas.focus_view()
            return
        self._focus_editor()
        self.palette.sync()

    def _function_pick_snapshot(self) -> tuple:
        editor = self.active_sql_editor()
        source_id = self.function_editor.source_id if self.function_mode else self.session.active_id
        # Local insertion belongs to a saved source and document, not a live
        # connection instance or the other editor's inactive draft.
        identity = self.function_editor._draft_identity if self.function_mode else self._document_identity
        return (editor, editor.text, editor.cursor_location, getattr(editor, "document_load_serial", 0),
                self.session.source_key(source_id), identity, self.function_mode)

    def return_to_query(self) -> None:
        self._function_pick = None
        tabs = self.query_one("#explorer-tabs", TabbedContent)
        if tabs.active == "tab-functions":
            tabs.active = self._last_explorer_tab
        if self.function_mode:
            self.action_workspace()
        else:
            self._focus_editor()

    @on(FnExplorer.InsertRequested)
    def _insert_function(self, event: FnExplorer.InsertRequested) -> None:
        event.stop()
        if self.active_sql_editor().read_only:
            return
        current = self._function_pick_snapshot()
        if self._function_pick is not None and self._function_pick != current:
            self._set_status("The editor target changed; reopen Functions before inserting.")
            return
        editor, document, caret, *_ = current
        source_id = self.function_editor.source_id if self.function_mode else self.session.active_id
        source = self.session.sources[source_id]
        fn = self.session.functions_for(source.id).get(event.name)
        if fn is None:
            return
        self._function_pick = None
        offset = editor.document.get_index_from_location(caret)
        with self.session.target_source(source.id):
            edit = function_insertion(document, offset, fn, self.session.schema, dialect=source.dialect)
        if edit is None or edit.start is None or edit.end is None:
            self._set_status("Local functions return tables; insert at a new statement or after FROM/JOIN, or use Run preview.")
            return
        editor.history.checkpoint()
        editor.replace(edit.insert, editor.document.get_location_from_index(edit.start),
                       editor.document.get_location_from_index(edit.end), maintain_selection_offset=False)
        editor.cursor_location = editor.document.get_location_from_index(edit.start + len(edit.insert) - edit.cursor_back)
        editor.history.checkpoint()
        editor.focus()
        self._set_status(f"Inserted {fn.name} · nothing executed")

    @on(FnExplorer.EditRequested)
    def _edit_function(self, event: FnExplorer.EditRequested) -> None:
        event.stop()
        self._function_pick = None
        self._open_fn(focus=event.name, restore_draft=bool(event.name))

    @on(FnExplorer.InstallQualityRequested)
    def _install_quality_functions(self, event: FnExplorer.InstallQualityRequested) -> None:
        event.stop()
        if self.refuse_busy("Install quality library"):
            return
        source_id = self.function_editor.source_id if self.function_mode else self.session.active_id
        try:
            with self.session.target_source(source_id):
                count = self.session.install_quality_functions()
        except ValueError as exc:
            self._set_status(str(exc))
            return
        self.refresh_functions()
        self._set_status(f"Installed {count} data-quality functions · nothing executed")

    def _render_results(self, outcome: RunOutcome | None) -> None:
        self._main_outcome = outcome
        self.query_one("#tab-results").set_class(outcome is None, "awaiting-result")
        self.query_one("#results-status", Static).update(outcome.status if outcome is not None else _EMPTY_RESULTS)
        outcome = outcome or RunOutcome()
        self._set_error(outcome.error)
        self.query_one("#results-table", ResultsTable).show_result(outcome)
        self._sync_result_controls()

    # -- data tabs ------------------------------------------------------------

    def _open_data_tabs(self, outcomes: list[RunOutcome], *, select_error: bool) -> None:
        """Replace this source's unpinned extras, keeping a tab for every statement."""
        for tab_id in [key for key, tab in self._data_tabs.items()
                       if tab["source"] == self._workspace_key and not tab["pinned"]]:
            self._remove_data_tab(tab_id)
        for outcome in outcomes:
            tab_id = self._append_data_tab(outcome)
            if select_error and outcome.error:
                self.query_one("#result-tabs", TabbedContent).active = tab_id
        self._sync_data_tabs()
        self._fit_result_tabs()

    def _append_data_tab(self, outcome: RunOutcome, *, pinned: bool = False) -> str:
        """Use a stable widget ID independent of the source's visible numbering."""
        self._data_tab_seq += 1
        tab_id = f"tab-data-{self._data_tab_seq}"
        table = ResultsTable(id=f"data-{tab_id}", classes="data-table", session=self.session, zebra_stripes=True, cursor_type="cell")
        table.pinned = pinned
        pane = TabPane(
            "Results",
            *([Static(outcome.error, classes="data-error", markup=False)] if outcome.error else []),
            table,
            Static(outcome.status, classes="data-status", markup=False),
            id=tab_id,
        )
        tabs = self.query_one("#result-tabs", TabbedContent)
        self._data_tabs[tab_id] = {"pinned": pinned, "source": self._workspace_key, "outcome": outcome}
        tabs.add_pane(pane, before="tab-sql")
        self.call_after_refresh(table.show_result, outcome)
        return tab_id

    def _sync_data_tabs(self) -> None:
        tabs = self.query_one("#result-tabs", TabbedContent)
        number = 1  # The live result is always Results 1.
        for tab_id, tab in self._data_tabs.items():
            button = tabs.get_tab(tab_id)
            if tab["source"] != self._workspace_key:
                if button.display:
                    tabs.hide_tab(tab_id)
                continue
            number += 1
            label = f"Results {number}" + (" ◆" if tab["pinned"] else "")
            if button.label_text != label:
                button.label = label
            if not button.display:
                tabs.show_tab(tab_id)
            if not tabs.active:
                tabs.active = tab_id

    @on(ResultsTable.SelectionChanged)
    def _result_selection(self, event: ResultsTable.SelectionChanged) -> None:
        if self.is_running and not self._closing and event.control.is_on_screen:
            self._sync_result_controls()

    @on(TabbedContent.TabActivated, "#result-tabs")
    def _focus_selected_problem(self, event: TabbedContent.TabActivated) -> None:
        if not self.is_running or not self.screen_stack:
            return  # A queued activation can outlive the workspace screen.
        if (event.pane.id == "tab-problems" and isinstance(self.focused, Tabs)
                and event.tabbed_content.has_focus_within and not self._modal_open()):
            event.pane.query_one("#problems-output-list", OptionList).focus()

    def _sync_error_jump(self) -> None:
        active = self.query_one("#result-tabs", TabbedContent).active
        result = self._result_for_tab(active)
        self.query_one("#query-jump").display = bool(result and result.error and not self.function_mode
                                                    and not self._workspace_query and self.editor.has_run_highlight)

    @on(TabbedContent.TabActivated, "#result-tabs")
    @on(TabbedContent.Cleared, "#result-tabs")
    def _sync_result_controls(self) -> None:
        if not self.is_running:
            return  # A queued tab change may arrive while the screen is being removed.
        active = self.query_one("#result-tabs", TabbedContent).active
        tab = self._data_tabs.get(active)
        plan = active == "tab-plan"
        self.query_one("#results-actions").display = active == "tab-results" or tab is not None or plan
        outcome = tab["outcome"] if tab else self._main_outcome if active == "tab-results" else None
        error = bool(outcome and outcome.error)
        columns = bool(outcome and outcome.columns)
        grid = self.query_one_optional(f"#data-{active}" if tab else "#results-table", ResultsTable)
        rows, fields = grid.selection_size if columns and grid else (0, 0)
        title = self.query_one(ActivityOutput)
        if self._workspace_query is not None and outcome:
            title.update("Previous result")
        elif rows:
            title.update(f"{rows:,} rows × {fields:,} fields")
        elif columns and outcome:
            source = f" · {outcome.source_label}" if outcome.source_label else ""
            title.update(f"{len(outcome.rows):,} buffered{source}")
        else:
            title.update("Query error" if error else "Output")
        copy = self.query_one("#results-copy", Button)
        copy.display = error or bool(outcome and outcome.rows)
        controls = self.query_one(OutputControls)
        controls.copy_label = "Copy error" if error else "Copy cells" if rows else "Copy"
        self.query_one("#results-export").display = columns
        self._sync_error_jump()
        self.query_one("#query-jump").tooltip = f"Go to query error\n{shortcut(self, 'go_to_run_error')}"
        pin = self.query_one("#results-pin", Button)
        pinned = tab is not None and tab["pinned"]
        pin.display = columns or pinned
        pin.set_class(pinned, "pinned")
        pin.tooltip = "Replace this result on the next run" if pinned else "Keep this result across runs"
        controls.sync_grip()
        self._sync_result_pager()

    def _result_for_tab(self, tab_id: str) -> RunOutcome | None:
        if tab_id == "tab-results":
            return self._main_outcome
        tab = self._data_tabs.get(tab_id)
        if tab and not tab["pinned"] and tab["source"] == self._workspace_key:
            return tab["outcome"]
        return None

    def _sync_result_pager(self) -> None:
        tabs = self.query_one("#result-tabs", TabbedContent)
        outcome = self._result_for_tab(tabs.active)
        page = outcome.page if outcome else None
        pager = self.query_one("#result-pager")
        show = bool(tabs.display and page is not None and page.source is self.session.source)
        pager.display = bool(show and page and outcome and (page.offset or outcome.capped))
        if show and outcome is not None and page is not None:
            self.query_one("#result-page-number", Static).update(f"Page {page.offset // page.size + 1:,}")
            self.query_one("#result-prev", Button).disabled = not page.offset
            self.query_one("#result-next", Button).disabled = not outcome.capped

    @on(Button.Pressed, "#result-prev")
    def _previous_result_page(self) -> None:
        self.action_result_page(-1)

    @on(Button.Pressed, "#result-next")
    def _next_result_page(self) -> None:
        self.action_result_page(1)

    def action_result_page(self, direction: int) -> None:
        tab_id = self.query_one("#result-tabs", TabbedContent).active
        previous = self._result_for_tab(tab_id)
        if (self._modal_open() or not previous or not (page := previous.page) or page.source is not self.session.source
                or (direction < 0 and not page.offset) or (direction > 0 and not previous.capped)
                or self.refuse_busy("Result page")):
            return

        def publish(source: DataSource, outcome: RunOutcome) -> None:
            # A closed/pinned/replaced tab must never receive a late page.
            if self._result_for_tab(tab_id) is not previous or self.session.source is not page.source:
                self._set_status("Page discarded · result changed")
                return
            if outcome.error:
                self._set_status(outcome.status)  # Keep the last good buffer and selection.
                return
            if tab_id == "tab-results":
                self._render_results(outcome)
            else:
                tab = self.query_one("#result-tabs", TabbedContent).get_pane(tab_id)
                self._data_tabs[tab_id]["outcome"] = outcome
                tab.query_one(ResultsTable).show_result(outcome)
                tab.query_one(".data-status", Static).update(outcome.status)
                self._sync_result_controls()
            self._set_status("Ready")

        self.submit_sql(page.source, "Result page", lambda source, stop: self.session.result_page(previous, direction),
                        publish, reconnect=False)

    @on(Button.Pressed, "#results-pin")
    def _toggle_result_pin(self) -> None:
        tabs = self.query_one("#result-tabs", TabbedContent)
        if (tab := self._data_tabs.get(tabs.active)) is not None:
            tab["pinned"] = not tab["pinned"]
            tabs.get_pane(tabs.active).query_one(ResultsTable).pinned = tab["pinned"]
            self._sync_data_tabs()
            self._sync_result_controls()
            return
        if tabs.active != "tab-results":
            return
        outcome = self._main_outcome
        if outcome is None or not outcome.columns:
            self.notify("Nothing to pin yet", severity="warning")
            return
        tab_id = self._append_data_tab(outcome, pinned=True)
        self._sync_data_tabs()
        tabs.active = tab_id
        self._set_status("Result pinned · it survives the next run")

    def _remove_data_tab(self, tab_id: str) -> None:
        self._data_tabs.pop(tab_id, None)
        self._remove_result_pane(tab_id)

    def _remove_plan_tab(self) -> None:
        if self._plan_tree is not None:
            self._plan_tree.clear_plans()
            self._plan_tree = None
            self._remove_result_pane("tab-plan")

    def _remove_result_pane(self, tab_id: str) -> None:
        tabs = self.query_one("#result-tabs", TabbedContent)
        if tabs.active == tab_id:
            # Move off the tab before unmounting; a batch can remove several neighbours.
            plan_tabs = ("tab-plan",) if self._plan_tree is not None else ()
            tabs.active = next((key for key in (*self.TAB_PANES.values(), *self._data_tabs, *plan_tabs)
                                if tabs.get_tab(key).display), "")
        tabs.remove_pane(tab_id)

    @on(Button.Pressed, "#results-close")
    def action_close_result_tab(self) -> None:
        tabs = self.query_one("#result-tabs", TabbedContent)
        active = tabs.active
        if active == "tab-results":
            # Keep the live widget mounted for the next run, not its buffer.
            self._render_results(None)
            self.set_pane("results", False)
        elif active in self._data_tabs:
            self._remove_data_tab(active)
            self._sync_data_tabs()
            self._fit_result_tabs()
        elif active == "tab-plan":
            self._remove_plan_tab()
            self._fit_result_tabs()
        else:
            return
        if tabs.display:
            tabs.query_one(Tabs).focus()
        else:
            self._focus_editor()

    def _active_results_table(self) -> ResultsTable:
        """The grid the active tab shows: the run's own, or a pinned data tab."""
        tabs = self.query_one("#result-tabs", TabbedContent)
        if tabs.active in self._data_tabs:
            return self.query_one(f"#data-{tabs.active}", ResultsTable)
        return self.query_one("#results-table", ResultsTable)


    def _source_added(self, source, *, activate: bool = True) -> None:
        """Register a built source; function targets need not switch the workspace."""
        if source is None:
            return
        function_key = self.session.source_key(self.function_editor.source_id)
        self.session.register(source, activate=False)
        self._show_registered_source(source, function_key, activate=activate)

    def _source_edited(self, source: DataSource | None) -> None:
        if source is None:
            return
        # The form committed and registered the replacement. Old result buffers
        # belong to its predecessor, which may have used a different database or role.
        key = self.session.source_key(source.id)
        self._workspace_outputs.pop(key, None)
        for tab_id in [name for name, tab in self._data_tabs.items() if tab["source"] == key]:
            self._remove_data_tab(tab_id)
        if key == self._workspace_key:
            self.dreams.revoke()
            self._remove_plan_tab()
            self._render_results(None)
            self._set_sql("")
            self.dbt_authoring.request()
        self._show_registered_source(source, self.session.source_key(self.function_editor.source_id), activate=False)
        self._set_status(f"Connection updated · {source.display}")

    def _show_registered_source(self, source: DataSource, function_key: str, *, activate: bool) -> None:
        if self.session.source is source:
            self._clear_run_error()
        self.function_editor.retarget(source, function_key)
        with self.prevent(Select.Changed):
            self.query_one("#source-select", Select).set_options(self._source_options())
        self._sync_source_select()
        self._refresh_header()
        self._refresh_tree()
        self.ai_panel.target_changed()
        self._queue_workspace_save()
        if activate and self.select_source(source.id):
            detail = f"{len(source.datasets)} tables · {source.server_version}"
            self._set_status(f"{source.id} added · {detail}")
        if self.session.metadata_cache_warning:
            self.notify(self.session.metadata_cache_warning, title="Metadata cache", severity="warning", timeout=15)
        if isinstance(self.screen, SettingsScreen):
            self.screen._draw(self.screen.query_one("#settings-menu", OptionList).highlighted or 0)

    # -- messages -----------------------------------------------------------


    @on(Select.Changed, "#source-select")
    def _source_changed(self, event: Select.Changed) -> None:
        if not self._workspace_ready or event.value != event.select.value:
            return
        if isinstance(event.value, _SourceAction):
            self._sync_source_select()
            if not self._modal_open():
                if event.value is _SourceAction.RECONNECT:
                    self.reconnect_source(self.session.active_id, self._source_added)
                elif event.value is _SourceAction.LINK_PROJECT:
                    self.action_project_connection()
                elif event.value is _SourceAction.PROTECTION:
                    self._edit_target_protection()
                elif event.value is _SourceAction.EXAMPLE:
                    self.action_example_project()
                elif event.value is _SourceAction.REMOVE_PROJECT:
                    self.action_remove_project()
                else:
                    self.open_source_form(event.value)
        elif isinstance(event.value, str) and event.value != self.session.active_id:
            self.select_source(event.value)

    def select_source(self, source_id: str, *, open_function: bool = False) -> bool:
        """Select the offline workspace first; reconnect without delaying navigation."""
        key = self.session.source_key(source_id)
        if key != self._workspace_key:
            if self.refuse_busy("Change data source") or not self._finish_yaml_edit():
                self._sync_source_select()
                return False
            self._cancel_connection()
            self._prepare_workspace_switch()
            source_id = self.session.restore_source(key, activate=False)
            if not self.update_settings(source=source_id):
                self._sync_source_select()
                return False
            self._load_source_workspace()
            label = self.session.source.display if key.startswith("dbt:") else self.session.active_id
            self._set_status(f"{label} workspace restored · nothing executed")
        if open_function:
            self._open_fn()
        if key.startswith("dbt:"):
            self._cancel_connection()
            self.show_dbt_explorer()
            return True
        if not self.session.source_connected(source_id):
            self.reconnect_source(source_id, self._source_added)
        else:
            self._cancel_connection()
        return True

    def reveal_catalog_relation(self, name: str) -> bool:
        """Reveal a bound table in the cached tree without selecting/inserting it or reading rows."""
        source = self.session.source
        if (self._closing or self._modal_open() or name not in source.datasets
                or self.function_mode and self.function_editor.source_id != self.session.active_id):
            return False
        parents = []
        seen = {name}
        relation = name
        while (parent := source.datasets[relation].get("partition_parent")) in source.datasets:
            if parent in seen:
                return False
            parents.append(parent)
            seen.add(parent)
            relation = parent

        tree = self.query_one("#schema-tree", Tree)
        root = tree.root
        branch = root
        node = None
        for relation in (*reversed(parents), name):
            node = next((n for n in branch.children if n.data and n.data.get("kind") == "dataset"
                         and n.data["name"] == relation), None)
            if node is None:
                return False
            self._populate_dataset(node)
            if not node.is_expanded:
                node.expand()
            if relation != name:
                branch = next((n for n in node.children if n.data and n.data.get("kind") == "schema_group"
                               and n.data["name"] == "Partitions"), None)
                if branch is None:
                    return False
                branch.expand()
        if node is None:
            return False
        if not self.pane_visible("schema"):
            if not self.update_settings(panes={"schema": True}):
                return False
            self.set_pane("schema", True)
        tabs = self.query_one(ExplorerTabs)
        tabs.active = "tab-schema"
        root.expand()
        editor = self.active_sql_editor()
        revision = editor.draft_revision

        def focus_relation() -> None:
            if (not self._closing and not self._modal_open() and tabs.active == "tab-schema" and tree.root is root
                    and self.session.source is source and self.active_sql_editor() is editor and editor.draft_revision == revision):
                tree.move_cursor(node)
                tree.focus()

        self.call_after_refresh(focus_relation)
        return True

    @on(Tree.NodeExpanded, "#schema-tree")
    def _dataset_expanded(self, event: Tree.NodeExpanded) -> None:
        """Populate expanded catalog branches without database I/O."""
        node = event.node
        data = node.data if isinstance(node.data, dict) else {}
        if data.get("kind") == "catalog_group":
            expand_catalog_group(node)
            return
        if data.get("kind") != "dataset":
            if data.get("kind") == "column" and not data.get("loaded"):
                self._inspect_column(node)
            return
        self._populate_dataset(node)

    def _populate_dataset(self, node) -> None:
        data = node.data
        if data.get("loaded"):
            return
        node.remove_children()
        table = self.session.schema.table_by_name(data["name"])
        if table is None:
            node.add_leaf(Text("not in the registry", style="dim"), data={"kind": "note"})
        else:
            for column in table.columns:
                child = node.add(column_label(column), data={"kind": "column", "name": column.name,
                                                           "dataset": data["name"]}, allow_expand=True)
                child.add_leaf(Text("Expand to load distinct values", style="dim"), data={"kind": "placeholder"})
            if table.indexes:
                indexes = node.add(Text(f"Indexes ({len(table.indexes)})"), data={"kind": "schema_group", "name": "Indexes"})
                for index in table.indexes:
                    definition_leaf(indexes, Text.assemble(index.name, ("  " + index.detail, "dim")),
                                    DefinitionLink("index", index.name, index.name))
            if children := self._partition_children.get(table.name):
                partitions = node.add(Text(f"Partitions ({len(children)})"), data={"kind": "schema_group", "name": "Partitions"})
                for child in children:
                    self._add_dataset_node(partitions, child, self.session.source.datasets[child])
            if self.session.source.dialect == "postgres":
                label = "View query" if table.kind in {"view", "materialized view"} else "Definition"
                definition_leaf(node, Text(label), DefinitionLink(table.kind, table.name, table.name))
            if self.session.dbt_enabled and self.session.dbt_project_dir:
                node.add_leaf(Text("Add as source", style="bold"),
                              data={"kind": "dbt_add_source", "dataset": data["name"]})
        data["loaded"] = True

    def _add_schema_table_as_dbt_source(self, dataset: str) -> None:
        """Inject a Schema Explorer table/schema into the dbt project's sources YAML."""
        if not self._dbt_action_allowed("Add as source"):
            return
        home = self.session.dbt_project_dir
        if not home:
            self._set_status("Set a dbt Project Home before adding a source.")
            return
        if self.dbt_authoring._unsafe_source_drafts(home):
            self._set_status("Review conflicting project drafts before adding a source.")
            return
        source = self.session.source
        parts = relation_parts(dataset, dialect=source.dialect)
        match parts:
            case (table,):
                schema = (self.session.schema.default_schema or source.default_schema
                          or ("public" if source.dialect == "postgres" else "main"))
            case (schema, table) | (_, schema, table):
                pass
            case _:
                self._set_status(f"Cannot declare {dataset} as a dbt source.")
                return
        workspace = self._workspace_key
        sources_path = self.session.dbt_sources_path
        read_file, draft_paths = self._dbt_draft_reader(home)
        drafts = self._dbt_project_drafts(home)

        def plan():
            project = _dbt_sym("DbtFiles")(home)
            draft, source_name, table_name = _dbt_sym("plan_source_table")(
                project, lambda p: read_file(project, p), schema, table,
                draft_paths=draft_paths, default=sources_path,
            )
            return project, draft, source_name, table_name

        async def apply() -> None:
            try:
                project, draft, source_name, table_name = await asyncio.to_thread(plan)
                if (self._closing or not self.session.dbt_enabled or self.session.dbt_project_dir != home
                        or self._workspace_key != workspace or self.session.source is not source
                        or not self._dbt_action_allowed("Add as source")):
                    return
                if self.dbt_authoring._unsafe_source_drafts(home) or drafts != self._dbt_project_drafts(home):
                    raise DbtError("Project drafts changed before adding this source. Try again.")
                if draft.before.text == draft.text:
                    self._set_status(f"Source {source_name}.{table_name} is already declared in {draft.path}")
                    return
                self._publish_dbt_edits(project, [draft])
                self._set_status(f"Added source('{source_name}', '{table_name}') to {draft.path} · nothing executed")
            except (DbtError, OSError, RecursionError) as exc:
                if not self._closing and self._workspace_key == workspace:
                    self._set_status(str(exc) or "Unable to add this table as a dbt source.")

        self.run_worker(apply(), group="dbt-add-source", exclusive=True, exit_on_error=False)

    def _open_catalog_definition(self, link: DefinitionLink) -> None:
        source = self.session.source
        if not self.session.source_connected():
            self._set_status("Reconnect to PostgreSQL before opening a definition.")
            return

        def show(target: DataSource, text: str) -> None:
            if target is self.session.source and not self._modal_open():
                self._set_status("Definition loaded · nothing executed from the definition")
                self.push_screen(CatalogDefinitionScreen(link, text))

        self.submit_sql(source, "Catalog definition", lambda target, stop: postgres_definition(
            target, link.kind, link.name, oid=link.oid), show, reconnect=False)

    def _inspect_column(self, node) -> None:
        source = self.session.source
        data = node.data
        cached = self.session.cached_distinct_values(source, data["dataset"], data["name"])
        if cached is not None:
            self._render_distinct_values(node, *cached)
            return
        if not self.session.source_connected():
            self._set_status("Reconnect this source before inspecting values.")
            node.collapse()
            return
        node.remove_children()
        node.add_leaf(Text("Loading distinct values…", style="dim"), data={"kind": "note"})
        self.run_worker(
            self._read_distinct_values(source, node, data, self.session.value_cache_epoch),
            group="schema-values", exit_on_error=False,
        )

    async def _column_values(self, source: DataSource, dataset: str, column: str) -> tuple[list[object], bool]:
        """One in-flight explicit distinct request per source/column."""
        if self._closing or self.session.sources.get(source.id) is not source:
            raise RuntimeError("The value source has changed.")
        cached = self.session.cached_distinct_values(source, dataset, column)
        if cached is not None:
            return cached
        if not self.session.source_connected(source.id):
            raise RuntimeError("Reconnect this source before inspecting values.")
        key = (id(source), dataset, column, self.session.value_cache_epoch)
        task = self._value_reads.get(key)
        if task is None:
            if self.session.busy:
                raise RuntimeError("The connection is busy; try again after it finishes.")
            self.session.busy = "Loading distinct values"
            task = asyncio.create_task(asyncio.to_thread(
                self.session.distinct_values, source, dataset, column, epoch=key[-1],
            ))
            self._value_reads[key] = task
            task.add_done_callback(lambda done: self._value_read_finished(key, done))
        return await asyncio.shield(task)

    def _value_read_finished(self, key, task) -> None:
        if self._value_reads.get(key) is task:
            self._value_reads.pop(key)
        self.session.busy = ""
        if not task.cancelled():
            task.exception()  # Also consume failures after a consumer or the app has closed.

    @on(CommandPalette.ValuesRequested)
    def _completion_values_requested(self, event: CommandPalette.ValuesRequested) -> None:
        event.stop()
        if (self._closing or not event.palette.values_current(event.snapshot)
                or not event.browse and (self.session.busy or not self.session.value_cache_enabled)):
            return
        self.run_worker(self._complete_values(event), group="completion-values", exit_on_error=False)

    async def _complete_values(self, request: CommandPalette.ValuesRequested) -> None:
        if not request.palette.values_current(request.snapshot):
            return
        epoch = request.snapshot.target.value_epoch
        try:
            result = await self._column_values(request.source, request.table, request.column)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Driver exceptions may contain connection credentials.
            if not self._closing and request.palette.values_current(request.snapshot):
                if request.browse:
                    request.palette.show_distinct(request, None)
                else:
                    self._set_status("Could not load column values; Ctrl+Space retries when the connection is available.")
            return
        if (not self._closing and epoch == self.session.value_cache_epoch
                and self.session.sources.get(request.source.id) is request.source
                and self.session.source_connected(request.source.id)):
            if request.browse:
                request.palette.show_distinct(request, result)
            else:
                request.palette.values_ready(request.snapshot, request.source, request.table, request.column)

    @on(CommandPalette.HistoryPreviewChanged)
    def _history_preview_changed(self, event: CommandPalette.HistoryPreviewChanged) -> None:
        if event.palette is not self.palette:
            return
        event.stop()
        preview = self.query_one("#history-preview", HistoryPreview)
        preview.document = event.document
        if event.document is None:
            preview.display = False
        else:
            self._place_history_preview()

    def _place_history_preview(self) -> None:
        preview = self.query_one("#history-preview", HistoryPreview)
        palette = self.palette
        pane = palette.parent
        preview_parent = preview.parent
        if (preview.document is None or self.function_mode or not palette.is_open
                or not palette.visible or not isinstance(pane, Widget) or not isinstance(preview_parent, Widget)):
            preview.display = False
            return
        bounds = preview_parent.content_region.intersection(self.screen.region)
        offset = palette.styles.offset
        left = pane.content_region.x + int(offset.x.value)
        top = pane.content_region.y + int(offset.y.value)
        width_scalar, height_scalar = palette.styles.width, palette.styles.height
        if width_scalar is None or height_scalar is None:
            preview.display = False
            return
        palette_width = int(width_scalar.value)
        palette_height = int(height_scalar.value)
        right = left + palette_width
        bottom = top + palette_height
        right_space = bounds.right - right - 1
        left_space = left - bounds.x - 1
        if max(right_space, left_space) >= 26:
            on_right = right_space >= left_space
            width = min(68, right_space if on_right else left_space)
            height = min(12, bounds.height)
            x = right + 1 if on_right else left - width - 1
            y = max(bounds.y, min(top, bounds.bottom - height))
        else:
            # The workbench overlay can extend over results on small terminals;
            # keeping it outside the offer list preserves both reading surfaces.
            caret_y = self.editor.cursor_screen_offset.y
            below_top = max(bottom, caret_y + 1)
            above_bottom = min(top, caret_y)
            below = bounds.bottom - below_top
            above = above_bottom - bounds.y
            place_below = below >= above
            width = min(68, bounds.width)
            height = min(10, below if place_below else above)
            x = max(bounds.x, min(left, bounds.right - width))
            y = below_top if place_below else above_bottom - height
        if width < 8 or height < 4:
            preview.display = False
            return
        preview.styles.offset = (x - preview_parent.content_region.x,
                                 y - preview_parent.content_region.y)
        preview.styles.width = width
        preview.styles.height = height
        preview.show_document(preview.document, width, height)
        preview.display = True

    async def _read_distinct_values(self, source, node, data: dict, epoch: int) -> None:
        try:
            values, capped = await self._column_values(source, data["dataset"], data["name"])
        except asyncio.CancelledError:
            raise
        except Exception:
            if (not self._closing and self.session.source is source
                    and epoch == self.session.value_cache_epoch):
                node.remove_children()
                node.add_leaf(Text("Could not load values; collapse and expand to retry", style="dim"),
                              data={"kind": "note"})
            return
        if (self._closing or self.session.source is not source
                or epoch != self.session.value_cache_epoch):
            return
        self._render_distinct_values(node, values, capped)

    def _render_distinct_values(self, node, values: list[object], capped: bool) -> None:
        node.remove_children()
        for value in values:
            label = Text("NULL", style="dim italic") if value is None else Text(repr(value) if isinstance(value, str) else str(value))
            node.add_leaf(label, data={"kind": "value"})
        note = f"{len(values)} distinct values" + (" shown · more available" if capped else "")
        node.add_leaf(Text(note, style="dim"), data={"kind": "note"})
        node.data["loaded"] = self.session.value_cache_enabled

    @on(Tree.NodeSelected, "#schema-tree")
    def _schema_selected(self, event: Tree.NodeSelected) -> None:
        """Select a catalog action or insert a relation/column at the caret."""
        data = event.node.data if isinstance(event.node.data, dict) else {}
        if data.get("kind") == "definition":
            root = event.node
            while root.parent is not None:
                root = root.parent
            if root is self.query_one("#schema-tree", Tree).root:
                self._open_catalog_definition(data["link"])
            return
        if data.get("kind") == "dbt_add_source":
            root = event.node
            while root.parent is not None:
                root = root.parent
            if root is self.query_one("#schema-tree", Tree).root:
                self._add_schema_table_as_dbt_source(data["dataset"])
            return
        if data.get("kind") in {"schema_group", "catalog_group"} or event.node.is_root:
            event.node.toggle()
            return
        editor = self.active_sql_editor()
        palette = self.function_editor.query_one(CommandPalette) if self.function_mode else self.palette
        if data.get("kind") == "dataset":
            if self.lineage.visible and not self.function_mode:
                self.lineage.focus_schema_target(data["name"])
                event.node.toggle()
                return
            if palette.accept_table(data["name"]):
                self._set_status(f"inserted {data['name']}")
                return
            event.node.toggle()
            return
        if data.get("kind") != "column":
            return
        if self.lineage.visible and not self.function_mode:
            self.lineage.focus_schema_target(data["dataset"], data["name"])
            return
        if editor.read_only:
            return
        with self.session.target_source(palette.source_id):
            reference = self.session.column_reference(
                editor.text, data["dataset"], data["name"],
                offset=editor._doc().get_index_from_location(editor.cursor_location))
        editor.insert(reference)
        editor.focus()
        palette.sync()
        self._set_status(f"inserted {reference}")

    @on(DataTable.RowSelected, "#history-table")
    def _history_selected(self, event: DataTable.RowSelected) -> None:
        """Restore the recorded document and target without executing or connecting."""
        if 0 <= event.cursor_row < len(self.session.history):
            if self.refuse_busy("Load history") or not self._finish_yaml_edit():
                return
            entry = self.session.history[event.cursor_row]
            self._prepare_workspace_switch()
            self._cancel_connection()
            self.session.restore_source(entry.target or entry.source)
            if self.session.source_key() != self._workspace_key:
                self._load_source_workspace()
            with self.prevent(Select.Changed):
                self.query_one("#source-select", Select).set_options(self._source_options())
            self._sync_source_select()
            self._refresh_header()
            self._refresh_tree()
            self._load_document(entry.doc)

    def _load_document(self, document: str) -> None:
        self._restore_page({"id": str(uuid4()), "source": self._workspace_key, "document": document, "cursor": [0, 0]})
        self._focus_editor()
        self._set_status("Query page opened · nothing executed")
        self._flush_workspace()


    @on(CommandPalette.ActionPerformed)
    def _palette_action(self, event: CommandPalette.ActionPerformed) -> None:
        self._dispatch_command(event.action)

    def _dispatch_command(self, command: str) -> None:
        actions = {
            "run": self.action_run,
            "run-statement": self.action_run_statement,
            "compile": self.action_compile,
            "explain": self.action_explain,
            "dbt": self.action_dbt,
            "dbt-new-file": self.action_new_dbt_file,
            "dbt-new-model": lambda: self.action_new_dbt_file(model=True),
            "dbt-delete-file": self.action_dbt_delete_file,
            "dbt-move-model": self.action_dbt_move_model,
            "dbt-run": lambda: self._run_dbt_model("run"),
            "dbt-run-with-deps": lambda: self._run_dbt_model("run-with-deps"),
            "dbt-build": lambda: self._run_dbt_model("build"),
            "dbt-test": lambda: self._run_dbt_model("test"),
            "dbt-run-full-refresh": lambda: self.action_dbt_full_refresh("run"),
            "dbt-build-full-refresh": lambda: self.action_dbt_full_refresh("build"),
            "dbt-seed": self.action_dbt_seed,
            "dbt-snapshot": self.action_dbt_snapshot,
            "dbt-source-freshness": self.action_dbt_source_freshness,
            "dbt-run-operation": self.action_dbt_run_operation,
            "dbt-exposures": self.action_dbt_exposures,
            "dbt-new-exposure": self.action_dbt_new_exposure,
            "dbt-debug": self.action_dbt_debug,
            "dbt-compile": self.action_dbt_compile,
            "dbt-compile-project": self.action_dbt_compile_project,
            "dbt-preview": self.action_dbt_preview_model,
            "dbt-preview-cte": self.action_dbt_preview_cte,
            "dbt-selection": self.action_dbt_selection,
            "dbt-target": self.action_dbt_target,
            "dbt-deps": self.action_dbt_deps,
            "dbt-vars": self.action_dbt_vars,
            "dbt-results": self.action_dbt_results,
            "dbt-lineage": self.action_dbt_lineage,
            "dbt-problems": self.action_dbt_problems,
            "dbt-references": self.action_dbt_references,
            "dbt-rename-column": self.action_dbt_rename_column,
            "add-source": self.action_add_source,
            "history": self.action_toggle_history,
            "toggle-results": self.action_toggle_results,
            "toggle-sql": self.action_toggle_sql,
            "toggle-schema": self.action_toggle_schema,
            "toggle_pages": self.action_toggle_pages,
            "settings": self.action_settings,
            "setup": self.action_setup_guide,
            "fn": self.action_fn,
            "query-to-fn": self.action_query_to_fn,
            "export-results": self.action_export_results,
            "ai": self.action_ai,
            "close-all-tabs": self.action_close_all_tabs,
            "run-command": self.action_run_terminal_command,
            "dbt-search": self.action_project_search,
        }
        if command.startswith("fn-new:"):
            self._open_fn(new_name=command[len("fn-new:") :])
            return
        action = actions.get(command)
        if action is not None:
            action()
        else:
            for key, _, enabled, invoke in self._analysis_actions():
                if key == command and enabled:
                    invoke()
                    break


__all__ = ["DataPugApp"]
