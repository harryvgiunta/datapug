"""Compact workspace controls and anchored command menus."""
from __future__ import annotations

from bisect import bisect_right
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
from datapug.sql import SqlError, lex_sql, statement_spans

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
    "sql": "RUNSQL", "dbt-compile": "Compile model", "dbt-run": "Run model", "dbt-build": "Build + tests",
    "dbt-run-with-deps": "Run + ancestors", "dbt-run-with-descendants": "Run + descendants",
    "dbt-run-with-both": "Run + both", "dbt-selection": "Run selection…", "dbt-query": "RUNSQL",
    "dbt-run-full-refresh": "Run full refresh…", "dbt-build-full-refresh": "Build full refresh…",
    "dbt-source-freshness": "Source freshness", "dbt-run-operation": "Run operation…",
    "dbt-compile-project": "Compile project", "dbt-debug": "Debug connection",
}


def shortcut(app: DataPugApp, action: str) -> str:
    """Use the effective key, including unsaved-session remaps, on every new hint."""
    for binding in app.BINDINGS:
        if isinstance(binding, Binding) and binding.action == action:
            return key_label(app.session.keybindings.get(binding.id or "", binding.key))
    return ""


def execution_destinations(app: DataPugApp) -> None:
    """Render action, guard and live driver state without querying either target."""
    session = app.session
    source = session.source
    native = app.query_one("#native-destination", Static)
    native.display = not app._sqlite_project
    split = app.query_one(RunSplitButton)
    mode = split.selection
    project_only = app._workspace_key.startswith("dbt:")
    query_mode = mode in {"sql", "dbt-query"}
    link = app._project_link_available
    split.main.label = ("Connect to run" if mode == "sql" and link else
                        _SHORT_LABELS.get(mode, RUN_LABELS[mode]) if mode else "Run")
    split.sql.label = "Connect to run" if link else "RUNSQL"
    split.sql.display = bool(mode and not query_mode and app._can_query_workspace()
                             and (not project_only or link or app._sqlite_project))
    split.route.set_class(not project_only and (split.sql.display or mode == "sql"), "routed")
    split.arrow.label = "dbt ▾" if mode in {"sql", "dbt-query", "explain"} and app._dbt_home else "▾"
    split.arrow.tooltip = Content(f"Choose and invoke an action\n{shortcut(app, 'run_choices')}")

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
    destination = session.native_destination()
    details = f"{'PROTECTED READ ONLY · ' if protected else ''}{tx} · {destination}"
    native.tooltip = split.route.tooltip = Content(details)
    split.route.update(Content(f"SQL: {destination.removeprefix('database ')}"))
    alert = tx in {"TX FAILED", "TX open", "TX unknown"}
    status = Content.assemble((tx, "bold $text-error" if tx == "TX FAILED" else "bold $text-warning"),
                              " · ", destination) if alert else Content(
        "Native SQL · Offline" if project_only else f"Native SQL · {destination}")
    native.update(status)
    native.set_class(alert, "guarded-destination")
    native.set_class(not alert, "quiet")
    dbt = app.query_one("#dbt-destination", Static)
    dbt.display = session.dbt_enabled and bool(session.dbt_project_dir)
    blocked = False
    target_details = "No dbt target resolved"
    if dbt.display:
        target = app._destination_target
        blocked = target is not None and target.protection_key in session.workspace["protected_dbt_outputs"]
        target_details = (target.destination if target else "Not resolved" if app._destination_resolved
                          else "Checking profile…")
        content = Content.assemble(("PROTECTED BLOCKED · " if blocked else "", "bold $text-warning"),
                                   "dbt ▾ ", "SQLite · " if app._sqlite_project else "", (target_details, "$text"))
        tooltip = Content(f"{content.plain}\nClick or press {shortcut(app, 'dbt_target')} to switch dbt target")
        for strip in (dbt, app.query_one("#compact-dbt-target", Static)):
            strip.update(content)
            strip.set_class(blocked, "guarded-destination")
            strip.tooltip = tooltip

    sql_details = (f"SQLite · dbt show · {target_details}" if app._sqlite_project else details)
    if link:
        description = "Link / open PostgreSQL to run native SQL"
    elif not app.editor.selection.is_empty:
        description = "Runs the selected SQL"
    elif app._sqlite_project or split.single_select:
        description = "Runs the SQL as a SELECT statement"
    else:
        description = "Runs the SQL draft as written, including any writes"
    split.sql.tooltip = Content(f"{description}\n{shortcut(app, 'run_or_chat')}\n{sql_details}")
    if query_mode:
        split.main.tooltip = split.sql.tooltip
    elif mode == "explain":
        split.main.tooltip = Content(f"Estimate PostgreSQL plan (no ANALYZE)\n{shortcut(app, 'run_selected')}\n{details}")
    elif mode:
        warning = "PROTECTED BLOCKED · " if blocked else ""
        split.main.tooltip = Content(f"Run dbt command: {RUN_LABELS[mode]}\n{shortcut(app, 'run_selected')}\n"
                                     f"{warning}{target_details}")
    else:
        split.main.tooltip = Content(target_details)
    split.sql.variant = "warning" if (blocked if app._sqlite_project else protected) else "default"
    split.main.variant = split.arrow.variant = (
        "warning" if (blocked if mode.startswith("dbt-") else protected) else "default")
    split.set_class(split.sql.display, "separate-sql")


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
        self.sql = Button("RUNSQL", id="run-sql", compact=True)
        self.route = Static("", id="run-native-label", markup=False)
        self.sql.display = False
        super().__init__(self.sql, self.main, self.arrow, self.route, id="run-split")
        self._statement_key: tuple | None = None
        self._bounds: list[tuple[int, int]] = []
        self.single_select = False
        self.empty_selection = True
        self.modes: tuple[str, ...] = ()
        self.context: tuple | None = None
        self.choice = ""

    @property
    def selection(self) -> str:
        return (self.choice or self.modes[0]) if self.modes else ""

    def label(self, mode: str, connect: bool) -> str:
        if mode == "sql" and connect:
            return "Connect to run"
        return RUN_LABELS[mode]

    def statement_available(self, app: DataPugApp) -> bool:
        """Cache only offsets; dispatch still checks the live statement with statement_at."""
        editor = app.editor
        dialect = app.session.dialect
        key = (editor.draft_revision, editor.dbt_template, dialect, app._document_identity)
        if key != self._statement_key:
            self._statement_key = key
            self._bounds.clear()
            self.single_select = False
            if editor.file_format == "sql" and not editor.dbt_template:
                text = editor.text
                # Large scripts retain the explicit Actions command without a second full lex while typing.
                if len(text) <= 128_000:
                    if ";" not in text:
                        head = text.lstrip()[:7]
                        self.single_select = head[:6].upper() == "SELECT" and (len(head) == 6 or head[-1].isspace())
                    else:
                        try:
                            tokens = lex_sql(text, dialect=dialect)
                        except SqlError:
                            return False
                        for span in statement_spans(tokens, dialect=dialect):
                            end = tokens[span.terminator if span.terminator is not None else span.stop - 1].end
                            self._bounds.append((tokens[span.start].start, end))
                            self.single_select = len(self._bounds) == 1 and tokens[span.head].text.upper() == "SELECT"
        if len(self._bounds) < 2 or not editor.selection.is_empty:
            return False
        caret = editor._doc().get_index_from_location(editor.cursor_location)
        index = bisect_right(self._bounds, (caret, float('inf'))) - 1
        return index >= 0 and (caret < self._bounds[index][1] or caret == self._bounds[index][1] == len(editor.text))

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
    QueryToolbar #run-tools { width: 1fr; height: 1; }
    QueryToolbar #query-tools { width: auto; height: 1; }
    QueryToolbar #document-tools { width: auto; height: 1; }
    QueryToolbar #editor-actions { width: auto; height: 1; align-horizontal: right; }
    QueryToolbar #editor-actions Button {
        width: 3; min-width: 0; height: 1; padding: 0; line-pad: initial;
    }
    QueryToolbar #run-native-label {
        display: none; width: 1fr; height: 1; padding-left: 1; color: $text-muted;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    QueryToolbar #run-native-label.routed { display: block; }
    QueryToolbar #run-split { width: 1fr; height: 1; margin-right: 1; }
    QueryToolbar #run-split Button { width: auto; min-width: 0; height: 1; padding: 0 1; text-style: bold; line-pad: initial; }
    QueryToolbar #run-split Button.-default { background: $primary 18%; color: $text-accent; }
    QueryToolbar #run-split Button:focus { text-style: bold underline; }
    QueryToolbar #run-split #run-arrow { padding: 0 1; }
    QueryToolbar #run-split #run-sql { margin-right: 1; }
    QueryToolbar #run-split.separate-sql { min-width: 40; }
    QueryToolbar.stacked #editor-actions { width: 1fr; }
    QueryToolbar.narrow #run-split #run-arrow { padding: 0; min-width: 3; }
    QueryToolbar.narrow #run-split #run-sql { padding: 0; }
    QueryToolbar.narrow #format-query { display: none; }
    QueryToolbar.small.stacked #run-tools { layout: vertical; height: auto; }
    QueryToolbar.small #run-split.separate-sql { min-width: 0; }
    QueryToolbar.split-tools #run-split.separate-sql { layout: grid; grid-size: 2 2; grid-rows: 1 1; grid-columns: 1fr auto; height: 2; }
    QueryToolbar.split-tools #run-split.separate-sql #run-sql { column-span: 2; }
    QueryToolbar.split-tools #run-native-label.routed { display: none; }
    QueryToolbar.small #run-split { width: 100%; }
    QueryToolbar.small #run-tools #dbt-destination { width: 100%; }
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
        self.set_class(width < 92, "stacked")
        self.set_class(width < 60, "small")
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

    def __init__(self, options: list[Option], anchor: Button, *, selected: str = "",
                 title: str = "", aliases: dict[str, str] | None = None) -> None:
        super().__init__()
        self._choices = options
        self._anchor = anchor
        self._selected = selected
        self._title = title or self.MENU_TITLE
        self._aliases = aliases or {}
        self._filter = ""
        self._groups: dict[str, tuple[str, list[Option]]] = {}
        self._group = ""

    def _visible(self) -> list[Option]:
        if self._filter:
            terms = self._filter.casefold().split()
            matches = []
            for option in self._choices:
                key = option.id or ""
                text = f"{option.prompt} {key} {key.replace('-', ' ')} {self._aliases.get(key, '')}".casefold()
                if all(word in text for word in terms):
                    matches.append(option)
            if matches:
                return matches
            reason = "No matching commands"
            if self._aliases and "investigat" in self._filter.casefold():
                reason = "Investigate requires an eligible failed data test in Runs."
            return [Option(reason, disabled=True)]
        if self._group:
            return [Option("‹ Back", id="back"), *self._groups[self._group][1]]
        if not self._groups:
            return self._choices
        nested = {item.id for _, choices in self._groups.values() for item in choices}
        return [item for item in self._choices if item.id not in nested] + [
            Option(f"{name} ›", id=key, disabled=all(item.disabled for item in children))
            for key, (name, children) in self._groups.items()]

    def compose(self) -> ComposeResult:
        listing = OptionList(*self._visible(), id=self.LIST_ID, markup=False)
        listing.border_title = self._groups[self._group][0] if self._group else self._title
        listing.border_subtitle = "Type to filter · Esc back"
        yield listing

    def on_resize(self) -> None:
        self._place_menu()

    def _place_menu(self) -> None:
        menu = self.query_one(OptionList)
        anchor = self._anchor.region
        width = min(49, self.app.size.width)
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
            self.dismiss(None)

    def on_mount(self) -> None:
        self._place_menu()
        menu = self.query_one(OptionList)
        self._highlight(menu, self._selected)
        menu.focus()

    def _highlight(self, menu: OptionList, selected: str) -> None:
        available = [(i, item.id) for i, item in enumerate(menu.options) if not item.disabled and item.id != "back"]
        menu.highlighted = next((i for i, key in available if key == selected), available[0][0] if available else None)
        self.call_after_refresh(menu.scroll_to_highlight)

    def _refresh_choices(self, selected: str = "") -> None:
        menu = self.query_one(OptionList)
        menu.set_options(self._visible())
        title = self._groups[self._group][0] if self._group else self._title
        menu.border_title = Content(f"Find: {self._filter}│" if self._filter else title)
        self._highlight(menu, selected)
        self._place_menu()

    def on_key(self, event: events.Key) -> None:
        if event.key in {"backspace", "ctrl+u"} and self._filter:
            self._filter = "" if event.key == "ctrl+u" else self._filter[:-1]
        elif event.key == "left" and self._group:
            self.action_cancel()
            event.stop()
            return
        elif event.is_printable and event.character and (self._filter or not event.character.isspace()):
            self._filter += event.character
        else:
            return
        event.stop()
        event.prevent_default()
        self._refresh_choices()

    @on(OptionList.OptionSelected)
    def _choose(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if self.app.screen is not self or not event.option_id or event.option.disabled:
            return
        if event.option_list.highlighted_option is not event.option:
            return
        if event.option_id == "back" and self._group:
            self.action_cancel()
        elif event.option_id in self._groups:
            self._group = event.option_id
            self._refresh_choices(self._selected)
        else:
            self.dismiss(event.option_id)

    def action_cancel(self) -> None:
        if self._group:
            group, self._group, self._filter = self._group, "", ""
            self._refresh_choices(group)
        elif self.app.screen is self:
            self.dismiss(None)


class RunActions(QueryActions):
    LIST_ID = "run-action-list"
    MENU_TITLE = "Run"

    def __init__(self, options: list[Option], anchor: Button, *, selected: str, title: str) -> None:
        super().__init__(options, anchor, selected=selected, title=title)
        for key, name, modes in (
            ("model-scopes", "Other model scopes", {"dbt-run-with-deps", "dbt-run-with-descendants",
                                                 "dbt-run-with-both", "dbt-run-full-refresh", "dbt-build-full-refresh"}),
            ("project-operations", "Project operations", PROJECT_MODES),
        ):
            children = [item for item in options if item.id in modes]
            if children:
                self._groups[key] = (name, children)
                if any(item.id == selected for item in children):
                    self._group = key
