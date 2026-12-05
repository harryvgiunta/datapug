"""Compact workspace controls; a mode change is never a command invocation."""
from __future__ import annotations

from typing import TYPE_CHECKING

from psycopg.pq import TransactionStatus
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import HorizontalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Select, Static
from textual.widgets._select import SelectCurrent, SelectOverlay
from textual.widgets.option_list import Option

if TYPE_CHECKING:
    from .app import DataPugApp


_PG_TRANSACTION = {
    TransactionStatus.IDLE: "TX idle", TransactionStatus.INTRANS: "TX open",
    TransactionStatus.INERROR: "TX FAILED", TransactionStatus.ACTIVE: "TX active",
    TransactionStatus.UNKNOWN: "TX unknown",
}
_DBT_ACTION = {"dbt-compile": "Compile", "dbt-run": "Run model", "dbt-preview": "Preview model",
               "dbt-preview-cte": "Preview CTE"}


def execution_destinations(app: DataPugApp) -> None:
    """Render action, guard and live driver state without querying either target."""
    session = app.session
    source = session.source
    native = app.query_one("#native-destination", Static)
    mode = app.query_one(RunMode).selection
    tx = ""
    if source.dialect == "postgres":
        connection = source.con
        if connection is None or connection.closed:
            tx = "offline"
        else:
            tx = _PG_TRANSACTION.get(connection.info.transaction_status, "TX unknown")
    elif source.kind == "parquet":
        tx = "TX open" if source._transaction else "TX idle"
    protected = session.native_protected()
    guard = " · PROTECTED READ ONLY" if protected else ""
    action = "Run SQL / Explain" if mode == "explain" else "Run SQL"
    native.update(f"Native {action}{guard}" + (f" · {tx}" if tx else "") + f" · {session.native_destination()}")
    native.set_class(protected or tx == "TX FAILED", "guarded-destination")
    native.tooltip = str(native.content)
    dbt = app.query_one("#dbt-destination", Static)
    dbt.display = session.dbt_enabled and bool(session.dbt_project_dir)
    if dbt.display:
        target = app._destination_target
        blocked = target is not None and target.protection_key in session.workspace["protected_dbt_outputs"]
        guard = " · PROTECTED BLOCKED" if blocked else ""
        action = _DBT_ACTION.get(mode, "Run / Preview")
        dbt.update(f"dbt {action}{guard} · {target.destination if target else 'target unknown · schema unknown'}")
        dbt.set_class(blocked, "guarded-destination")
        dbt.tooltip = str(dbt.content)


class WorkspaceSelectOverlay(SelectOverlay):
    def suppress_click(self) -> None:
        # Suppress only a click back on the trigger. A click elsewhere must reach
        # the intended command or editor even when it dismisses the open menu.
        if self.screen.focused is self.parent:
            super().suppress_click()


class _ModeCurrent(SelectCurrent):
    # Keep the resting label legible beside the explorer; the menu uses full names.
    def update(self, label) -> None:
        short = {"Run SQL": "SQL", "Explain": "Explain", "dbt Compile": "Compile", "Run dbt model": "Model",
                 "Preview Model": "Preview", "Preview CTE": "CTE"}
        super().update(short.get(label, label))


class RunMode(Select[str]):
    LABELS = {"sql": "Run SQL", "explain": "Explain", "dbt-compile": "dbt Compile", "dbt-run": "Run dbt model",
              "dbt-preview": "Preview Model", "dbt-preview-cte": "Preview CTE"}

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
        previous = self.selection if context == self.context else None
        self.context = context
        self.expanded = False
        with self.prevent(Select.Changed):
            if modes != self.modes:
                self.modes = modes
                self.set_options([(self.LABELS[key], key) for key in modes])
            self.value = previous if previous in modes else modes[0]


class QueryToolbar(HorizontalScroll):
    can_focus = False

    def on_resize(self, event: events.Resize) -> None:
        narrow = event.size.width < 43
        self.set_class(narrow, "narrow")
        self.query_one("#query-actions", Button).label = "⋯" if narrow else "Actions…"
        self.query_one("#format-query", Button).label = "Fmt" if narrow else "Format"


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
