"""First-run choices and a skippable walkthrough; navigation never applies settings."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Literal

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Static, Switch

from datapug.themes import theme_label
from .session import PREVIEW_ROW_CAP
from .settings import binding_tooltip
from .setup_soundcheck import KeyRehearsal

if TYPE_CHECKING:
    from .app import DataPugApp


_MENU_ARROWS = [
    Binding("down,right", "app.focus_next", "Next choice", show=False, priority=True),
    Binding("up,left", "app.focus_previous", "Previous choice", show=False, priority=True),
]
_GUIDE_COMMANDS = [
    Binding("escape", "skip", "Skip guide", priority=True),
    Binding("ctrl+q", "exit_app", "Exit DataPug", priority=True),
]


# All actions open the same controls used by the IDE. The guide owns no draft.
_CONNECTIONS = (
    ("postgres", "Connect PostgreSQL"), ("d1", "Connect Cloudflare D1"),
    ("parquet", "Open local Parquet"),
)
_STEPS = (
    ("Data source", (
        ("existing-source", "Use existing data source"),
        *_CONNECTIONS,
        ("example", "Choose example project"),
    )),
    ("Workspace", (("page-name", "Name current query page"), ("rows", "Result page size"),
                   ("panes", "Show or hide panes"), ("theme", "Choose theme"))),
    ("dbt project", (
        ("dbt-new", "New dbt project"),
        ("dbt-home", "Open existing project settings"),
    )),
    ("Controls", (("keys", "All shortcuts and IntelliSense keys"),)),
    ("Optional AI and privacy", (("provider", "Configure provider"), ("ai-permissions", "Review AI permissions"))),
    ("Review", ()),
)


def _on_off(value: bool) -> str:
    return "on" if value else "off"


class GuidePageName(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    GuidePageName { align: center middle; background: $background; }
    GuidePageName > Vertical { width: 54; max-width: 100%; height: auto; padding: 1;
                               border: round $accent; background: $surface; }
    GuidePageName Horizontal { height: auto; margin-top: 1; }
    """

    def __init__(self, name: str) -> None:
        super().__init__()
        self._initial_name = name

    def compose(self) -> ComposeResult:
        with Vertical() as panel:
            panel.border_title = "Query page name"
            yield Input(self._initial_name, placeholder="Untitled query", id="guide-name-input")
            with Horizontal():
                yield Button("Save", id="guide-name-save", variant="primary", compact=True)
                yield Button("Cancel", id="guide-name-cancel", compact=True)

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    @on(Input.Submitted)
    @on(Button.Pressed, "#guide-name-save")
    def _save(self) -> None:
        self.dismiss(self.query_one(Input).value.strip())

    @on(Button.Pressed, "#guide-name-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ExampleProject(ModalScreen[tuple[Literal["postgres", "sqlite"], bool] | None]):
    """Choose a native Pagila connection or a standalone dbt project."""

    AUTO_FOCUS = "#example-dbt"
    BINDINGS = [*_MENU_ARROWS, Binding("escape", "cancel", "Back")]
    DEFAULT_CSS = """
    ExampleProject { align: center middle; background: $background; }
    ExampleProject > Vertical { width: 54; max-width: 100%; height: auto; max-height: 100%;
                                padding: 0 1; border: round $accent; background: $surface; }
    ExampleProject VerticalScroll { height: auto; max-height: 1fr; scrollbar-size-vertical: 1; }
    ExampleProject .example-section { height: auto; color: $text-accent; text-style: bold; }
    ExampleProject #example-local-heading { margin-top: 1; }
    ExampleProject Button { width: 100%; min-width: 0; }
    ExampleProject #example-back { width: auto; margin-top: 1; }
    """

    def compose(self) -> ComposeResult:
        with Vertical() as panel:
            panel.border_title = "Pagila DVD rentals / Examples"
            yield Checkbox("make with example dbt project", compact=True, id="example-dbt",
                           tooltip="Include the dbt project with PostgreSQL. The SQLite example already includes it.")
            with VerticalScroll(can_focus=False):
                yield Static("Connect to imported Pagila", classes="example-section")
                yield Button("Docker (PostgreSQL)", id="example-postgres", variant="primary")
                yield Static("Create a local dbt project", id="example-local-heading", classes="example-section")
                yield Button("sqlite (no docker required)", id="example-sqlite", variant="success")
            yield Button("Back", id="example-back", compact=True)

    @on(Button.Pressed, "#example-postgres")
    def _postgres(self) -> None:
        self.dismiss(("postgres", self.query_one("#example-dbt", Checkbox).value))

    @on(Button.Pressed, "#example-sqlite")
    def _sqlite(self) -> None:
        self.dismiss(("sqlite", True))

    @on(Button.Pressed, "#example-back")
    def action_cancel(self) -> None:
        self.dismiss(None)


class SetupGuide(ModalScreen[str]):
    """Offer direct workspace entry on first launch, or walk through six optional steps."""

    BINDINGS = [*_MENU_ARROWS, *_GUIDE_COMMANDS]
    DEFAULT_CSS = """
    SetupGuide { align: center middle; background: $background; }
    SetupGuide #guide-panel {
        width: 88; max-width: 100%; height: 25; max-height: 100%;
        border: solid $border-blurred; background: $background; color: $foreground;
    }
    SetupGuide.welcome #guide-panel { width: 64; height: 20; }
    SetupGuide.welcome.compact #guide-panel { height: 14; }
    SetupGuide.welcome #guide-parquet { margin-bottom: 0; }
    SetupGuide #guide-heading, SetupGuide #guide-nav {
        height: auto; padding: 0 1; background: $panel;
    }
    SetupGuide #guide-brand { width: auto; margin-right: 2; color: $text-accent; text-style: bold; }
    SetupGuide #guide-session { width: 1fr; color: $text-muted; }
    SetupGuide #guide-exit { width: auto; min-width: 0; padding: 0 1; }
    SetupGuide #guide-step-strip {
        height: auto; padding: 0 1; border-bottom: solid $border-blurred; background: $surface;
    }
    SetupGuide #guide-title { width: 1fr; height: auto; text-style: bold; }
    SetupGuide #guide-progress { width: auto; margin-left: 1; color: $text-muted; }
    SetupGuide #guide-body { height: 1fr; padding: 1 2; scrollbar-size-vertical: 1; }
    SetupGuide #guide-body Static { height: auto; }
    SetupGuide .guide-section { color: $text-muted; text-style: bold; }
    SetupGuide #guide-sample-heading { margin-top: 1; }
    SetupGuide .guide-action {
        width: 100%; min-width: 0; padding: 0 1; margin-bottom: 1;
        content-align: left middle; text-align: left;
    }
    SetupGuide #guide-try, SetupGuide #guide-project { margin-bottom: 0; }
    SetupGuide.welcome #guide-project { margin-bottom: 1; }
    SetupGuide #guide-try-note { color: $text-muted; margin: 0 0 1 1; }
    SetupGuide #guide-description { color: $text-muted; margin-top: 1; }
    SetupGuide #guide-state { margin-top: 1; padding: 0 1; background: $surface; }
    SetupGuide #guide-rehearsal { background: $surface; padding: 0 1; margin-bottom: 1; }
    SetupGuide Button:focus, SetupGuide #guide-rehearsal:focus, SetupGuide #guide-dbt-enable:focus,
    SetupGuide #guide-body:focus #guide-state { outline-left: thick $primary; }
    SetupGuide #guide-nav { border-top: solid $border-blurred; }
    SetupGuide #guide-nav Button { width: auto; min-width: 0; margin-right: 1; padding: 0 1; }
    SetupGuide #guide-dbt-choice { height: auto; margin-bottom: 1; align-vertical: middle; }
    SetupGuide #guide-dbt-choice Static { width: auto; margin-right: 1; }
    SetupGuide.compact #guide-body { padding: 0 1; }
    SetupGuide.compact .guide-action, SetupGuide.welcome.compact #guide-project { margin-bottom: 0; }
    SetupGuide.compact #guide-try-note { margin-bottom: 0; }
    SetupGuide.compact #guide-sample-heading { margin-top: 0; }
    """

    def __init__(self, ide: DataPugApp, *, welcome: bool = False) -> None:
        super().__init__()
        self.ide = ide
        self.welcome = welcome
        self._from_welcome = welcome
        self._step = 0
        self._rehearsal = KeyRehearsal()

    @property
    def step(self) -> int:
        return self._step

    def compose(self) -> ComposeResult:
        with Vertical(id="guide-panel"):
            with Horizontal(id="guide-heading"):
                yield Static("DataPug", id="guide-brand")
                yield Static("Setup guide", id="guide-session")
                yield Button("Exit", id="guide-exit", compact=True,
                             tooltip=binding_tooltip(_GUIDE_COMMANDS, "exit_app"))
            with Horizontal(id="guide-step-strip"):
                yield Static(id="guide-title", markup=False)
                yield Static(id="guide-progress")
            with VerticalScroll(id="guide-body", can_focus=False):
                yield Button("Try DataPug", id="guide-try", classes="guide-action", compact=True, variant="success")
                yield Static(id="guide-try-note")
                yield Button("Open a dbt project…", id="guide-project", classes="guide-action", compact=True)
                yield Static("Native connection", id="guide-source-heading", classes="guide-section")
                yield self._rehearsal
                with Horizontal(id="guide-dbt-choice"):
                    yield Static("Enable dbt for this workspace")
                    yield Switch(self.ide.session.dbt_enabled, animate=False, id="guide-dbt-enable")
                for _, actions in _STEPS:
                    for action, label in actions:
                        if action == "example":
                            yield Static("Pagila DVD rentals", id="guide-sample-heading", classes="guide-section")
                        yield Button(label, id=f"guide-{action}", classes="guide-action", compact=True)
                yield Static(id="guide-description", markup=False)
                yield Static(id="guide-state", markup=False)
            with Horizontal(id="guide-nav"):
                yield Button("Back", id="guide-back", compact=True)
                yield Button("Next", id="guide-next", variant="primary", compact=True)
                yield Button("Skip guide", id="guide-skip", compact=True, tooltip=binding_tooltip(_GUIDE_COMMANDS, "skip"))

    def on_mount(self) -> None:
        for button in self.query("#guide-nav Button, #guide-try, #guide-project").results(Button):
            button.active_effect_duration = 0
        self._enter_step()

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 74 or event.size.height <= 24, "compact")

    def _source_state(self) -> str:
        session = self.ide.session
        if session.source_key().startswith("dbt:"):
            return f"{session.source.display} (no native source)"
        if not session.source_connected():
            return "Disconnected"
        state = {"postgres-live": "PostgreSQL connected", "d1-live": "Cloudflare D1 connected",
                 "parquet": "Local Parquet open"}[session.source.kind]
        return f"{session.source.display} · {state}"

    def _workspace_state(self) -> str:
        session = self.ide.session
        rows = session.default_rows
        effective = min(rows or PREVIEW_ROW_CAP, PREVIEW_ROW_CAP)
        panes = ", ".join(name for name in self.ide.PANES if session.pane_visibility.get(name)) or "none"
        key = session.source_key()
        pages = sum(page["source"] == key for page in session.workspace["pages"])
        return (f"Workspace: {self._source_state()}  |  Query pages: {pages}\n"
                f"Result page size: {rows:,}" + (f" ({effective:,}-row preview cap)" if rows != effective else "")
                + f"\nEnabled panes: {panes}\nTheme: {theme_label(session.theme)}")

    def _dbt_state(self) -> str:
        session = self.ide.session
        home = session.dbt_project_dir
        options = session.dbt_target_settings(home)
        project = (Path(home).name or home) if home else "not set"
        return (f"dbt: {_on_off(session.dbt_enabled)}  |  Project home: {project}\n"
                f"Target: {'override set' if options.override else 'profile default'}  |  "
                f"Runtime: {'override set' if session.dbt_runtime_path else 'auto-detect'}")

    def _ai_state(self) -> str:
        session = self.ide.session
        provider = "configured" if session.active_ai_provider else "not configured"
        if session.ai_credentials_missing:
            provider += " (remembered credentials unavailable)"
        mode_labels = {
            "trusted_host": "Trusted host (default · host shell)",
            "overlay": "Confined overlay (no shell)",
            "sandbox": "Container sandbox",
        }
        mode = mode_labels.get(session.ai_execution_mode(), "Trusted host (default · host shell)")
        hooks = " → ".join(session.ai_post_hooks) if session.ai_post_hooks else "none"
        hooks_auth = _on_off(session.ai_dbt_hooks_authorized)
        history = _on_off(session.chat_history_grant() is not None)
        return (
            f"Provider: {provider}  |  Execution tier: {mode}\n"
            f"Schema sharing: {_on_off(session.ai_allow_schema_refreshes)}  |  "
            f"Sample data: {_on_off(session.ai_allow_sample_data)}  |  "
            f"Query history: {history}\n"
            f"Validate proposed SQL: {_on_off(session.ai_test_queries)}  |  "
            f"Read-only SQL execution: {_on_off(session.ai_allow_query_execution)}\n"
            f"Post AI dbt hooks: {hooks} (authorized: {hooks_auth})\n"
            f"Automatic edits: {_on_off(session.ai_auto_accept)}  |  "
            f"Completion while typing: {_on_off(session.ai_completion)}  |  "
            f"Auto-document pages: {_on_off(session.ai_auto_document_pages)}"
        )

    def _draw(self) -> None:
        step = self.step
        session = self.ide.session
        title, actions = ("What would you like to do?", _CONNECTIONS) if self.welcome else _STEPS[step]
        project_only = session.source_key().startswith("dbt:")
        self.set_class(self.welcome, "welcome")
        self.query_one("#guide-session", Static).update("Welcome" if self.welcome else "Setup guide")
        progress = self.query_one("#guide-progress", Static)
        progress.display = not self.welcome
        progress.update(f"Step {step + 1} of {len(_STEPS)}")
        self.query_one("#guide-title", Static).update(title)
        trial_note = self.query_one("#guide-try-note", Static)
        trial_note.display = step == 0
        if step == 0:
            trial_note.update("Download Pagila · SQLite dbt\nNo Docker or database login." if self.welcome else
                              "Pagila · SQLite dbt · No login")
        self.query_one("#guide-source-heading").display = step == 0 and not self.welcome
        self.query_one("#guide-sample-heading").display = step == 0 and not self.welcome
        self.query_one("#guide-body").can_focus = step == len(_STEPS) - 1
        self._rehearsal.display = step == 3
        self.query_one("#guide-dbt-choice").display = step == 2
        if self.welcome:
            description = state = ""
        elif step == 0:
            description = "" if project_only else "Credentials: this session or the OS keyring."
            state = "Workspace: " + self._source_state()
        elif step == 1:
            description = "Query pages belong to the current source. Row count, panes and theme are application-wide."
            self.query_one("#guide-page-name", Button).disabled = self.ide.function_mode or self.ide._dbt_file is not None
            state = self._workspace_state()
        elif step == 2:
            description = ("Project home: the local directory containing dbt_project.yml. Run SQL queries the native "
                           "connection; dbt run/build/test use your private profiles.yml target.")
            state = self._dbt_state()
        elif step == 3:
            description = "Workspace, SQL editor and results grid bindings"
            state = self._rehearsal.load_keys(self.ide)
        elif step == 4:
            description = ("A provider can receive SQL literals and permitted schema details. Remembered secrets use the "
                           "OS keyring; drafts and chats are local plaintext.")
            state = self._ai_state()
        else:
            description = "Current configuration"
            state = f"{self._workspace_state()}\n\n{self._dbt_state()}\n\n{self._ai_state()}"
        note = self.query_one("#guide-description", Static)
        note.update(description)
        note.display = bool(description)
        summary = self.query_one("#guide-state", Static)
        summary.display = not self.welcome
        summary.update(state)
        visible = {f"guide-{action}" for action, _ in actions}
        if step == 0:
            visible.update(("guide-try", "guide-project"))
        if "guide-existing-source" in visible and not session.setup_source_options():
            visible.remove("guide-existing-source")
        for button in self.query(".guide-action").results(Button):
            button.display = button.id in visible
        if step == 2:
            switch = self.query_one("#guide-dbt-enable", Switch)
            with switch.prevent(Switch.Changed):
                switch.value = session.dbt_enabled
            self.query_one("#guide-dbt-home", Button).disabled = not session.dbt_enabled
        self.query_one("#guide-back", Button).display = step > 0 or (self._from_welcome and not self.welcome)
        skip = self.query_one("#guide-skip", Button)
        skip.label = "Esc Start offline" if self.welcome else "Open workspace" if step == 0 and project_only else "Skip guide"
        skip.tooltip = binding_tooltip(_GUIDE_COMMANDS, "skip", description="Start offline" if self.welcome else "Skip guide")
        self.query_one("#guide-next", Button).variant = "default" if self.welcome else "primary"
        self.query_one("#guide-next", Button).label = (
            "Setup guide" if self.welcome else
            "Finish" if step == len(_STEPS) - 1 else
            "Continue setup" if step == 0 and project_only else
            "Continue offline" if step == 0 and not self._from_welcome and not session.source_connected() else "Next"
        )

    def _enter_step(self, *, backward: bool = False) -> None:
        self._draw()
        body = self.query_one("#guide-body", VerticalScroll)
        body.scroll_home(animate=False)
        if backward and self.step:
            self.query_one("#guide-back").focus()
        elif self.step == len(_STEPS) - 1:
            body.focus()
        else:
            first = next(widget for widget in self.focus_chain if body in widget.ancestors)
            first.focus()

    def open_step_action(self, action: str) -> None:
        self.ide.open_setup_action(action, self._draw)

    @on(Switch.Changed, "#guide-dbt-enable")
    def _dbt_changed(self, event: Switch.Changed) -> None:
        event.stop()
        if self.step == 2 and event.value == event.switch.value and event.value != self.ide.session.dbt_enabled:
            self.open_step_action("dbt-enable")

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id
        if button_id == "guide-skip":
            self.action_skip()
        elif button_id == "guide-exit":
            self.action_exit_app()
        elif button_id == "guide-back":
            if self.step:
                self._step -= 1
            else:
                self.welcome = self._from_welcome
            self._enter_step(backward=True)
        elif button_id == "guide-next":
            if self.welcome:
                self.welcome = False
                self._enter_step()
            elif self.step == len(_STEPS) - 1:
                self.dismiss("completed")
            else:
                self._step += 1
                self._enter_step()
        elif event.button.has_class("guide-action") and event.button.display:
            assert button_id is not None
            self.open_step_action(button_id.removeprefix("guide-"))

    def action_skip(self) -> None:
        self.dismiss("skipped")

    def action_exit_app(self) -> None:
        self.ide.exit()
