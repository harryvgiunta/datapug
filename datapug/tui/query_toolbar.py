"""Compact workspace controls; a mode change is never a command invocation."""
from __future__ import annotations

from typing import TYPE_CHECKING

from psycopg.pq import TransactionStatus
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import HorizontalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Select, Static
from textual.widgets._select import SelectCurrent, SelectOverlay
from textual.widgets.option_list import Option

from datapug.dbt_run import MODEL_RUN_SCOPES, DbtModelCommand

if TYPE_CHECKING:
    from .app import DataPugApp


_PG_TRANSACTION = {
    TransactionStatus.IDLE: "TX idle", TransactionStatus.INTRANS: "TX open",
    TransactionStatus.INERROR: "TX FAILED", TransactionStatus.ACTIVE: "TX active",
    TransactionStatus.UNKNOWN: "TX unknown",
}
_DBT_ACTION = {"dbt-compile": "Compile", "dbt-run": "Run model", "dbt-preview": "Preview model",
               "dbt-preview-cte": "Preview CTE", "dbt-query": "Preview SQL", "dbt-selection": "Run selection",
               "dbt-build": "Build model", "dbt-test": "Test model", "dbt-compile-project": "Compile project",
               "dbt-build-test": "Build & test", "dbt-test-file": "Test file",
               "dbt-debug": "Debug connection"}


def execution_destinations(app: DataPugApp) -> None:
    """Render action, guard and live driver state without querying either target."""
    session = app.session
    source = session.source
    native = app.query_one("#native-destination", Static)
    native.display = not app._sqlite_project
    mode = app.query_one(RunMode).selection
    project_only = app._workspace_key.startswith("dbt:")
    connect = mode == "sql" and app._project_link_available
    run = app.query_one("#run-query", Button)
    run.label = ("Connect to run" if connect else _DBT_ACTION[mode]
                 if mode in {"dbt-build-test", "dbt-test-file"} and not run.disabled else "Run")

    connection = source.con
    if project_only or connection is None or getattr(connection, "closed", False):
        tx = "Offline"
    elif source.dialect == "postgres":
        tx = _PG_TRANSACTION.get(connection.info.transaction_status, "TX unknown")
    elif source.kind == "d1-live":
        tx = "TX stateless"
    else:
        tx = "TX open" if source._transaction else "TX idle"

    protected = session.native_protected()
    failed = tx == "TX FAILED"
    destination = session.native_destination()
    parts: list[str | tuple[str, str]] = []
    if failed:
        parts.extend([("TX FAILED", "bold $text-error"), " · "])
    if protected:
        parts.extend([("PROTECTED READ ONLY", "bold $text-warning"), " · "])
    parts.append("Native SQL / Explain" if mode == "explain" else "Native SQL")
    if not failed:
        parts.extend([" · ", (tx, "$text-warning" if tx == "Offline" else "$text")])
    if not project_only:
        parts.extend([" · ", (destination, "$text")])
    content = Content.assemble(*parts)
    native.update(content)
    native.set_class(protected or failed, "guarded-destination")
    native.tooltip = (Content(f"{content.plain} · Native target: {destination}. Link / open PostgreSQL to run native SQL.")
                      if app._project_link_available else content)
    dbt = app.query_one("#dbt-destination", Static)
    dbt.display = session.dbt_enabled and bool(session.dbt_project_dir)
    if dbt.display:
        target = app._destination_target
        blocked = target is not None and target.protection_key in session.workspace["protected_dbt_outputs"]
        command = _DBT_ACTION.get(mode) if target and mode is not None else None
        destination = (target.destination if target else "Not resolved" if app._destination_resolved
                       else "Checking profile…")
        content = Content.assemble(
            ("PROTECTED BLOCKED · " if blocked else "", "bold $text-warning"),
            "dbt target · ", "SQLite · " if target and target.adapter == "sqlite" else "",
            (f"{command} · " if command else "", "bold"), (destination, "$text"),
        )
        for strip in (dbt, app.query_one("#compact-dbt-target", Static)):
            strip.update(content)
            strip.set_class(blocked, "guarded-destination")
            strip.tooltip = content


class WorkspaceSelectOverlay(SelectOverlay):
    def suppress_click(self) -> None:
        # Suppress only a click back on the trigger. A click elsewhere must reach
        # the intended command or editor even when it dismisses the open menu.
        if self.screen.focused is self.parent:
            super().suppress_click()


class DbtModelRun(Select[str]):
    """One-shot model commands, distinct from the persistent Run mode."""

    COMMANDS: dict[DbtModelCommand, str] = {
        **MODEL_RUN_SCOPES,
        "build": "Build model and tests",
        "test": "Test model",
    }

    def __init__(self) -> None:
        super().__init__(
            [
                *((label, command) for command, label in self.COMMANDS.items()),
                ("Run model (--full-refresh)…", "run-full-refresh"),
                ("Build model (--full-refresh)…", "build-full-refresh"),
                ("dbt seed", "seed"),
                ("dbt snapshot", "snapshot"),
                ("dbt source freshness", "source-freshness"),
                ("dbt run-operation…", "run-operation"),
                ("Custom selection…", "selection"),
            ],
            prompt="Run Model",
            compact=True,
            id="dbt-model-run",
            tooltip="Run a model scope, full refresh, seed, snapshot, source freshness, run-operation, or custom selection",
        )

    def compose(self) -> ComposeResult:
        yield SelectCurrent(self.prompt)
        yield WorkspaceSelectOverlay(type_to_search=self._type_to_search).data_bind(compact=Select.compact)


class _ModeCurrent(SelectCurrent):
    # Keep the resting label legible beside the explorer; the menu uses full names.
    def update(self, label) -> None:
        short = {"Run SQL": "SQL", "Explain": "Explain", "dbt Compile": "Compile", "Run dbt model": "Model",
                 "Preview Model": "Preview", "Preview CTE": "CTE", "Preview SQLite SQL": "SQLite",
                 "Build & test": "Build", "Test file": "Test",
                 "Run dbt selection…": "Select…", "Build dbt model": "Build", "Test dbt model": "Test",
                 "Compile dbt project": "Project", "Debug dbt connection": "Debug"}
        super().update(short.get(label, label) if isinstance(label, str) else label)


class RunMode(Select[str]):
    LABELS = {"sql": "Run SQL", "explain": "Explain", "dbt-compile": "dbt Compile", "dbt-run": "Run dbt model",
              "dbt-preview": "Preview Model", "dbt-preview-cte": "Preview CTE",
              "dbt-query": "Preview SQLite SQL", "dbt-selection": "Run dbt selection…",
              "dbt-build-test": "Build & test", "dbt-test-file": "Test file",
              "dbt-build": "Build dbt model", "dbt-test": "Test dbt model",
              "dbt-compile-project": "Compile dbt project", "dbt-debug": "Debug dbt connection"}

    def __init__(self) -> None:
        self.modes = ("sql",)
        self.context: tuple[str, str] | None = None
        super().__init__([("Run SQL", "sql")], value="sql", allow_blank=False, compact=True,
                         id="run-mode", tooltip="Choose what Run does")

    def compose(self) -> ComposeResult:
        yield _ModeCurrent(self.prompt)
        yield WorkspaceSelectOverlay(type_to_search=self._type_to_search).data_bind(compact=Select.compact)

    def sync(self, modes: tuple[str, ...], context: tuple[str, str]) -> None:
        if modes == self.modes and context == self.context:
            return
        previous = self.selection if context == self.context and self.selection != self.modes[0] else None
        self.context = context
        self.expanded = False
        with self.prevent(Select.Changed):
            if modes != self.modes:
                self.modes = modes
                self.set_options([(self.LABELS[key], key) for key in modes])
            self.value = previous if previous in modes else modes[0]


class QueryToolbar(HorizontalScroll):
    can_focus = False
    DEFAULT_CSS = """
    QueryToolbar {
        width: 1fr; height: 1; background: $panel;
        scrollbar-size-horizontal: 0; overflow-y: hidden;
    }
    QueryToolbar #run-tools { width: auto; height: 1; }
    QueryToolbar #query-tools { width: 1fr; height: 1; }
    QueryToolbar #document-tools { width: auto; height: 1; }
    QueryToolbar #editor-actions { width: 1fr; height: 1; align-horizontal: right; }
    QueryToolbar #toolbar-new-query, QueryToolbar #editor-actions Button, QueryToolbar #page-doc-ai {
        width: 3; min-width: 0; height: 1; padding: 0; line-pad: initial;
    }
    QueryToolbar #page-doc-ai { width: 8; margin-right: 1; }
    QueryToolbar #run-query { width: auto; min-width: 0; height: 1; padding: 0 1; text-style: bold; }
    QueryToolbar #run-query.-default { background: $primary 18%; color: $text-accent; }
    QueryToolbar #run-mode { width: 9; height: 1; margin: 0 1; }
    QueryToolbar #dbt-model-run { width: 12; height: 1; margin-right: 1; }
    QueryToolbar Select SelectCurrent .arrow { padding: 0; }
    QueryToolbar Select SelectOverlay { width: 28; constrain: inside inside; }
    QueryToolbar.narrow #run-query { padding: 0; margin-right: 1; }
    QueryToolbar.narrow #run-mode { margin: 0 1 0 0; }
    QueryToolbar.stacked { layout: vertical; height: auto; }
    QueryToolbar.stacked #run-tools, QueryToolbar.stacked #query-tools { width: 100%; }
    QueryToolbar.tiny #run-tools {
        layout: grid; grid-size: 3; grid-columns: 3 1fr 1fr; grid-rows: 1; height: auto;
    }
    QueryToolbar.tiny #dbt-model-run { column-span: 3; }
    QueryToolbar.tiny #run-query, QueryToolbar.tiny Select { max-width: 100%; margin: 0; }
    QueryToolbar.split-tools #query-tools { layout: vertical; height: auto; }
    QueryToolbar.stack-document-tools #document-tools { layout: vertical; height: auto; }
    """

    def on_resize(self, event: events.Resize) -> None:
        width = event.size.width
        # Size to the actual editor column, including when either side pane moves.
        self.set_class(width < 84, "stacked")
        self.set_class(width < 42, "tiny")
        self.set_class(width < 88, "narrow")
        self.set_class(width < 41, "split-tools")  # View/Diff toggles and three action buttons.
        self.set_class(width < 31, "stack-document-tools")  # Stack View above Diff on ultra-narrow columns.


class QueryActions(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Close")]
    DEFAULT_CSS = """
    QueryActions { align: left top; }
    QueryActions > OptionList {
        position: absolute;
        border: round $primary; background: $surface;
    }
    """

    def __init__(self, options: list[Option], anchor: Button) -> None:
        super().__init__()
        self._choices = options
        self._anchor = anchor

    def compose(self) -> ComposeResult:
        listing = OptionList(*self._choices, id="query-action-list", markup=False)
        listing.border_title = "Actions"
        yield listing

    def on_resize(self) -> None:
        self._place_menu()

    def _place_menu(self) -> None:
        menu = self.query_one(OptionList)
        anchor = self._anchor.region
        width = min(38, self.app.size.width)
        above = max(0, min(anchor.y, self.app.size.height))
        below = max(0, self.app.size.height - anchor.bottom)
        wanted = menu.option_count + 2  # One row per command plus the border.
        opens_down = wanted <= below or below >= above
        height = min(wanted, below if opens_down else above)
        menu.styles.width = width
        menu.styles.height = max(1, height)
        menu.styles.offset = (max(0, min(anchor.x, self.app.size.width - width)),
                              anchor.bottom if opens_down else above - height)

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:
            self.dismiss(None)

    def on_mount(self) -> None:
        self._place_menu()
        self.query_one(OptionList).focus()

    @on(OptionList.OptionSelected, "#query-action-list")
    def _choose(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option_id)

    def action_cancel(self) -> None:
        self.dismiss(None)
