"""Compact workspace controls and anchored command menus."""
from __future__ import annotations

from typing import TYPE_CHECKING

from psycopg.pq import TransactionStatus
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static
from textual.widgets._select import SelectOverlay
from textual.widgets.option_list import Option

from datapug.dbt_run import MODEL_RUN_SCOPES, DbtModelCommand
from datapug.keybindings import key_label

from .query_activity import QueryRunButton

if TYPE_CHECKING:
    from .app import DataPugApp


DBT_TARGET_BINDING = Binding("alt+e", "dbt_target", "Switch dbt target", show=False, id="app_dbt_target")
_PG_TRANSACTION = {
    TransactionStatus.IDLE: "TX idle", TransactionStatus.INTRANS: "TX open",
    TransactionStatus.INERROR: "TX FAILED", TransactionStatus.ACTIVE: "TX active",
    TransactionStatus.UNKNOWN: "TX unknown",
}
MODEL_COMMANDS: dict[DbtModelCommand, str] = {
    **MODEL_RUN_SCOPES, "build": "Build model and tests", "test": "Test model",
}
MODEL_MODES: dict[str, DbtModelCommand] = {f"dbt-{command}": command for command in MODEL_COMMANDS}
PROJECT_MODES = ("dbt-seed", "dbt-snapshot", "dbt-source-freshness", "dbt-run-operation",
                 "dbt-compile-project", "dbt-debug")

# Full menu names and, only where needed, a distinct compact button face.
RUN_LABELS = {
    "sql": "Run SQL", "explain": "Explain", "dbt-compile": "Compile dbt model",
    "dbt-preview": "Preview model", "dbt-preview-cte": "Preview CTE", "dbt-query": "Preview SQLite SQL",
    "dbt-selection": "Run dbt selection…", "dbt-build-test": "Build & test", "dbt-test-file": "Test file",
    **{mode: MODEL_COMMANDS[command] for mode, command in MODEL_MODES.items()},
    "dbt-run": "Run dbt model (this model only)",
    "dbt-run-full-refresh": "Run model (--full-refresh)…",
    "dbt-build-full-refresh": "Build model (--full-refresh)…",
    "dbt-seed": "dbt seed", "dbt-snapshot": "dbt snapshot", "dbt-source-freshness": "dbt source freshness",
    "dbt-run-operation": "dbt run-operation…", "dbt-compile-project": "Compile dbt project",
    "dbt-debug": "Debug dbt connection",
}
_SHORT_LABELS = {
    "dbt-compile": "Compile model", "dbt-run": "Run model", "dbt-build": "Build model",
    "dbt-run-with-deps": "Run + ancestors", "dbt-run-with-descendants": "Run + descendants",
    "dbt-run-with-both": "Run + both", "dbt-selection": "Run selection…", "dbt-query": "Preview SQL",
    "dbt-run-full-refresh": "Run full refresh…", "dbt-build-full-refresh": "Build full refresh…",
    "dbt-source-freshness": "Source freshness", "dbt-run-operation": "Run operation…",
    "dbt-compile-project": "Compile project", "dbt-debug": "Debug connection",
}


def execution_destinations(app: DataPugApp) -> None:
    """Render action, guard and live driver state without querying either target."""
    session = app.session
    source = session.source
    native = app.query_one("#native-destination", Static)
    native.display = not app._sqlite_project
    split = app.query_one(RunSplitButton)
    mode = split.selection
    project_only = app._workspace_key.startswith("dbt:")
    label = split.label(mode, app._project_link_available) if mode else "Run"
    split.main.label = _SHORT_LABELS.get(mode, label)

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
        command = str(split.main.label) if target and mode.startswith("dbt-") else None
        destination = (target.destination if target else "Not resolved" if app._destination_resolved
                       else "Checking profile…")
        content = Content.assemble(
            ("PROTECTED BLOCKED · " if blocked else "", "bold $text-warning"),
            "dbt target ▾ · ", "SQLite · " if target and target.adapter == "sqlite" else "",
            (f"{command} · " if command else "", "bold"), (destination, "$text"),
        )
        shortcut = key_label(session.keybindings.get("app_dbt_target", DBT_TARGET_BINDING.key))
        tooltip = Content(f"{content.plain}\nClick or press {shortcut} to switch dbt target")
        for strip in (dbt, app.query_one("#compact-dbt-target", Static)):
            strip.update(content)
            strip.set_class(blocked, "guarded-destination")
            strip.tooltip = tooltip


class WorkspaceSelectOverlay(SelectOverlay):
    def suppress_click(self) -> None:
        # Suppress only a click back on the trigger. A click elsewhere must reach
        # the intended command or editor even when it dismisses the open menu.
        if self.screen.focused is self.parent:
            super().suppress_click()


class RunSplitButton(Horizontal):
    """An explicit choice sticks on this page; otherwise follow the editor's default."""

    BINDINGS = [Binding("down,alt+down", "app.run_choices", "Run choices", show=False)]

    def __init__(self, tooltip: str) -> None:
        self.main = QueryRunButton("Run", id="run-query", compact=True)
        self.arrow = Button("▾", id="run-arrow", name="Run choices", compact=True, tooltip=tooltip)
        self.arrow.active_effect_duration = 0
        super().__init__(self.main, self.arrow, id="run-split")
        self.modes: tuple[str, ...] = ()
        self.context: tuple | None = None
        self.choice = ""

    @property
    def selection(self) -> str:
        return (self.choice or self.modes[0]) if self.modes else ""

    def label(self, mode: str, connect: bool) -> str:
        if mode == "sql":
            if connect:
                return "Connect to run"
            if len(self.modes) == 1:
                return "Run"
        return RUN_LABELS[mode]

    def sync(self, modes: tuple[str, ...], context: tuple, *, resolving: bool) -> None:
        # A SQLite run re-reads the same profile. Suspend dispatch while it is
        # unresolved, but don't mistake that transient gap for a page switch.
        if context != self.context or (not resolving and self.choice not in modes):
            self.choice = ""
        self.context = context
        self.modes = modes
        self.arrow.display = len(modes) > 1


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
    QueryToolbar #run-split { width: auto; height: 1; margin-right: 1; }
    QueryToolbar #run-split Button { width: auto; min-width: 0; height: 1; padding: 0 1; text-style: bold; line-pad: initial; }
    QueryToolbar #run-split Button.-default { background: $primary 18%; color: $text-accent; }
    QueryToolbar #run-split Button:focus { text-style: bold underline; }
    QueryToolbar #run-split #run-arrow { width: 3; padding: 0; }
    QueryToolbar.narrow #run-split #run-query { padding: 0; }
    QueryToolbar.stacked { layout: vertical; height: auto; }
    QueryToolbar.stacked #run-tools, QueryToolbar.stacked #query-tools { width: 100%; }
    QueryToolbar.tiny #run-split { width: 1fr; margin: 0; }
    QueryToolbar.tiny #run-split #run-query { width: 1fr; max-width: 19; }
    QueryToolbar.split-tools #query-tools { layout: vertical; height: auto; }
    QueryToolbar.stack-document-tools #document-tools { layout: vertical; height: auto; }
    """

    def on_resize(self, event: events.Resize) -> None:
        width = event.size.width
        # Size to the actual editor column, including when either side pane moves.
        self.set_class(width < 70, "stacked")
        self.set_class(width < 26, "tiny")
        self.set_class(width < 72, "narrow")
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

    LIST_ID = "query-action-list"
    MENU_TITLE = "Actions"

    def __init__(self, options: list[Option], anchor: Button, *, selected: str = "") -> None:
        super().__init__()
        self._choices = options
        self._anchor = anchor
        self._selected = selected

    def compose(self) -> ComposeResult:
        listing = OptionList(*self._choices, id=self.LIST_ID, markup=False)
        listing.border_title = self.MENU_TITLE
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
        # A screen-relative click can still select an option. Only the backdrop cancels.
        if event.screen_offset not in self.query_one(OptionList).region:
            self.action_cancel()

    def on_mount(self) -> None:
        self._place_menu()
        menu = self.query_one(OptionList)
        if self._selected and not menu.get_option(self._selected).disabled:
            menu.highlighted = menu.get_option_index(self._selected)
            self.call_after_refresh(menu.scroll_to_highlight)
        menu.focus()

    @on(OptionList.OptionSelected)
    def _choose(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if self.app.screen is self:
            self.dismiss(event.option_id)

    def action_cancel(self) -> None:
        if self.app.screen is self:
            self.dismiss(None)


class RunActions(QueryActions):
    LIST_ID = "run-action-list"
    MENU_TITLE = "Run"
