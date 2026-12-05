"""A skippable walkthrough of the native workspace; navigation never applies settings."""
from __future__ import annotations

from typing import TYPE_CHECKING

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Static, Switch

from datapug.themes import theme_label
from .session import PREVIEW_ROW_CAP
from .setup_parade import ParadeStage
from .setup_soundcheck import KeyRehearsal

if TYPE_CHECKING:
    from .app import DataPugApp


# All actions open the same controls used by the IDE. The guide owns no draft.
_STEPS = (
    ("Data source", (
        ("postgres", "Connect PostgreSQL"), ("d1", "Connect Cloudflare D1"),
        ("parquet", "Open local Parquet"),
    )),
    ("Workspace", (("page-name", "Name current query page"), ("rows", "Result page size"),
                   ("panes", "Show or hide panes"), ("theme", "Choose theme"))),
    ("dbt project", (
        ("dbt-home", "Open existing project settings"),
        ("dbt-new", "Preview a new project scaffold"),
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


class SetupGuide(ModalScreen[str]):
    """Six optional steps over the running IDE's state, with a single exit result."""

    BINDINGS = [Binding("escape", "skip", "Skip guide", priority=True)]
    DEFAULT_CSS = """
    SetupGuide { align: center middle; background: $background; }
    SetupGuide #guide-panel {
        width: 82; max-width: 100%; height: 31; max-height: 100%; padding: 0 1;
        border: round $accent; background: $surface;
    }
    SetupGuide #guide-title { height: auto; color: $text-accent; text-style: bold; }
    SetupGuide #guide-stage { height: 5; width: 100%; }
    SetupGuide #guide-show-controls { height: 1; align-vertical: middle; }
    SetupGuide #guide-encore { width: 1fr; min-width: 0; }
    SetupGuide #guide-fanfare { width: auto; margin-left: 1; }
    SetupGuide.small-stage #guide-stage { height: 2; }
    SetupGuide.small-stage #guide-description, SetupGuide.small-stage #guide-state,
    SetupGuide.small-stage .guide-action { margin: 0; }
    SetupGuide #guide-body { height: 1fr; scrollbar-size-vertical: 1; }
    SetupGuide #guide-body Static { height: auto; }
    SetupGuide #guide-description { margin: 1 0; }
    SetupGuide #guide-state { color: $text; margin-bottom: 1; }
    SetupGuide .guide-action { width: 100%; max-width: 45; min-width: 0; margin-bottom: 1; }
    SetupGuide #guide-rehearsal { background: $panel; padding: 0 1; margin-bottom: 1; }
    SetupGuide #guide-rehearsal:focus { background: $primary 25%; text-style: bold; }
    SetupGuide #guide-nav { height: auto; }
    SetupGuide #guide-nav Button { width: auto; min-width: 0; margin-right: 1; padding: 0 1; }
    SetupGuide #guide-dbt-choice { height: auto; margin-bottom: 1; align-vertical: middle; }
    SetupGuide #guide-dbt-choice Static { width: auto; margin-right: 1; }
    """

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__()
        self.ide = ide
        self._step = 0
        self._stage = ParadeStage(id="guide-stage")
        self._band = KeyRehearsal()
        self._fanfare = Checkbox("Fanfare", value=True, compact=True, id="guide-fanfare",
                                 tooltip="Show or hide the Biscuit Bureau for this visit")

    @property
    def step(self) -> int:
        return self._step

    def compose(self) -> ComposeResult:
        with Vertical(id="guide-panel") as panel:
            panel.border_title = "DataPug setup"
            yield Static(id="guide-title", markup=False)
            yield self._stage
            with Horizontal(id="guide-show-controls"):
                yield Button(id="guide-encore", compact=True, tooltip="Play this act for a biscuit passport stamp")
                yield self._fanfare
            with VerticalScroll(id="guide-body"):
                yield Static(id="guide-description", markup=False)
                yield Static(id="guide-state", markup=False)
                yield self._band
                with Horizontal(id="guide-dbt-choice"):
                    yield Static("Enable dbt for this workspace")
                    yield Switch(self.ide.session.dbt_enabled, animate=False, id="guide-dbt-enable")
                for _, actions in _STEPS:
                    for action, label in actions:
                        yield Button(label, id=f"guide-{action}", classes="guide-action", compact=True)
            with Horizontal(id="guide-nav"):
                yield Button("Back", id="guide-back", compact=True)
                yield Button("Next", id="guide-next", variant="primary", compact=True)
                yield Button("Skip guide", id="guide-skip", compact=True, tooltip="Skip setup (Escape)")

    def on_mount(self) -> None:
        for button in self.query("#guide-nav Button, #guide-encore").results(Button):
            button.active_effect_duration = 0
        self._enter_step()

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 74 or event.size.height < 24, "small-stage")

    def on_screen_suspend(self) -> None:
        self._stage.rest()

    def _cue_stage(self) -> None:
        fanfare = self._fanfare.value
        self._stage.display = fanfare
        self._stage.present(self.step, fanfare=fanfare, virtuoso=self._band.virtuoso)
        encore = self.query_one("#guide-encore", Button)
        encore.display = fanfare
        encore.label = self._stage.encore_label
        self.query_one("#guide-panel").border_title = "DataPug / Luna's Biscuit Bureau" if fanfare else "DataPug setup"

    @on(Checkbox.Changed, "#guide-fanfare")
    def _toggle_fanfare(self, event: Checkbox.Changed) -> None:
        event.stop()
        self._draw()

    @on(KeyRehearsal.EnsembleReady)
    def _band_ready(self, event: KeyRehearsal.EnsembleReady) -> None:
        event.stop()
        self._cue_stage()

    def _source_state(self) -> str:
        session = self.ide.session
        if not session.source_connected():
            return "Disconnected"
        return {"postgres-live": "PostgreSQL connected", "d1-live": "Cloudflare D1 connected",
                "parquet": "Local Parquet open"}.get(session.source.kind, "Native source connected")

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
        return (f"dbt: {_on_off(session.dbt_enabled)}  |  Project home: {'set' if home else 'not set'}\n"
                f"Target: {'override set' if options.override else 'profile default'}  |  "
                f"Runtime: {'override set' if session.dbt_runtime_path else 'auto-detect'}")

    def _ai_state(self) -> str:
        session = self.ide.session
        provider = "configured" if session.active_ai_provider else "not configured"
        if session.ai_credentials_missing:
            provider += " (remembered credentials unavailable)"
        return (f"Provider: {provider}\nSample data: {_on_off(session.ai_allow_sample_data)}  |  "
                f"Schema refreshes: {_on_off(session.ai_allow_schema_refreshes)}\n"
                f"Automatic edits: {_on_off(session.ai_auto_accept)}  |  "
                f"Completion while typing: {_on_off(session.ai_completion)}\n"
                f"AI query checks: {_on_off(session.ai_test_queries)}  |  "
                f"Read-only test execution: {_on_off(session.ai_allow_query_execution)}")

    def _draw(self) -> None:
        step = self.step
        session = self.ide.session
        title, actions = _STEPS[step]
        self.query_one("#guide-title", Static).update(f"Step {step + 1} of {len(_STEPS)}  /  {title}")
        self._band.display = step == 3
        self.query_one("#guide-dbt-choice").display = step == 2
        if step == 0:
            description = "Credentials: this session or the OS keyring."
            state = "Current source: " + self._source_state()
        elif step == 1:
            description = "Query pages belong to the current source. Row count, panes and theme are application-wide."
            self.query_one("#guide-page-name", Button).disabled = self.ide.function_mode or self.ide._dbt_file is not None
            state = self._workspace_state()
        elif step == 2:
            description = ("Project home: the local directory containing dbt_project.yml. The dbt target is a profile "
                           "output, independent of the native SQL connection. A new scaffold requires review before writing.")
            state = self._dbt_state()
        elif step == 3:
            description = "Workspace, SQL editor and results grid bindings"
            state = self._band.load_keys(self.ide, fanfare=self._fanfare.value)
        elif step == 4:
            description = ("A provider can receive SQL literals and permitted schema details. Remembered secrets use the "
                           "OS keyring; drafts and chats are local plaintext.")
            state = self._ai_state()
        else:
            description = "Current configuration"
            state = f"{self._workspace_state()}\n\n{self._dbt_state()}\n\n{self._ai_state()}"
        self.query_one("#guide-description", Static).update(description)
        self.query_one("#guide-state", Static).update(state)
        visible = {f"guide-{action}" for action, _ in actions}
        for button in self.query(".guide-action").results(Button):
            button.display = button.id in visible
        if step == 2:
            switch = self.query_one("#guide-dbt-enable", Switch)
            with switch.prevent(Switch.Changed):
                switch.value = session.dbt_enabled
            self.query_one("#guide-dbt-home", Button).disabled = not session.dbt_enabled
        self.query_one("#guide-back", Button).display = step > 0
        self.query_one("#guide-next", Button).label = (
            "Finish" if step == len(_STEPS) - 1 else
            "Continue offline" if step == 0 and not session.source_connected() else "Next"
        )
        self._cue_stage()

    def _enter_step(self, *, backward: bool = False) -> None:
        self._draw()
        if self.step == 3 and not backward:
            self._band.focus()
        else:
            target = "#guide-back" if backward and self.step else "#guide-next"
            self.query_one(target).focus(scroll_visible=False)
            self.query_one("#guide-body", VerticalScroll).scroll_home(animate=False)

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
        elif button_id == "guide-encore" and self._fanfare.value:
            self._stage.encore()
        elif button_id == "guide-back" and self.step:
            self._step -= 1
            self._enter_step(backward=True)
        elif button_id == "guide-next":
            if self.step == len(_STEPS) - 1:
                self.dismiss("completed")
            else:
                self._step += 1
                self._enter_step()
        elif button_id in {f"guide-{action}" for action, _ in _STEPS[self.step][1]}:
            assert button_id is not None
            self.open_step_action(button_id.removeprefix("guide-"))

    def action_skip(self) -> None:
        self.dismiss("skipped")
