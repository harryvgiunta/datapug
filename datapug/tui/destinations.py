"""Explicit workspace connection choices and independent execution protections."""
from __future__ import annotations

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, OptionList, Select, Static
from textual.widgets.option_list import Option

from datapug.dbt_profiles import DbtTarget


class DestinationScreen(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    DestinationScreen { align: center middle; }
    DestinationScreen > VerticalScroll {
        width: 80; max-width: 96%; height: auto; max-height: 95%;
        border: thick $primary; padding: 1 2; background: $surface;
    }
    DestinationScreen Static { height: auto; margin-bottom: 1; }
    DestinationScreen Button { width: 100%; }
    """

    @on(Button.Pressed, "#dest-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class SetupSourceScreen(DestinationScreen):
    AUTO_FOCUS = "OptionList"
    DEFAULT_CSS = "SetupSourceScreen OptionList { height: auto; max-height: 12; }"

    def __init__(self, choices: dict[str, str], active: str) -> None:
        super().__init__()
        self.choices = choices
        self.active = active

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static("Use existing data source")
            yield OptionList(*(Option(label, id=key) for key, label in self.choices.items()), markup=False)
            yield Button("Cancel", id="dest-cancel", compact=True)

    def on_mount(self) -> None:
        if self.active in self.choices:
            picker = self.query_one(OptionList)
            picker.highlighted = picker.get_option_index(self.active)

    @on(OptionList.OptionSelected)
    def _choose(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_id)


class ProjectConnectionScreen(DestinationScreen):
    FROM_TARGET = "from-dbt-target"

    def __init__(self, choices: list[tuple[str, str]], linked: str, target: DbtTarget | None) -> None:
        super().__init__()
        self.choices = choices
        self.linked = linked
        self.target = target

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static("Open this project in a PostgreSQL workspace")
            if self.target:
                yield Static(f"dbt: {self.target.destination}", markup=False)
            yield Static("Opening a workspace restores its own drafts and enables dbt there. "
                         "The selected target and SQL pairing will be remembered. No draft will run.")
            if self.choices:
                yield Select([(Content(label), key) for label, key in self.choices], prompt="Choose a saved connection",
                             value=self.linked if any(key == self.linked for _, key in self.choices) else Select.NULL,
                             id="project-postgres")
                yield Button("Link & open connection", id="dest-open", variant="primary", compact=True)
            if self.target is not None and self.target.adapter == "postgres":
                yield Button("Connect using this dbt target…", id="dest-from-target", compact=True)
            elif not self.choices:
                yield Static("No saved PostgreSQL connections. Use the source menu to add a PostgreSQL connection first.")
            yield Button("Cancel", id="dest-cancel", compact=True)

    @on(Button.Pressed, "#dest-from-target")
    def _from_target(self) -> None:
        self.dismiss(self.FROM_TARGET)

    @on(Button.Pressed, "#dest-open")
    def _open(self) -> None:
        selected = self.query_one(Select).value
        if isinstance(selected, str):
            self.dismiss(selected)


class ProtectionScreen(DestinationScreen):
    def __init__(self, native: str, target: DbtTarget | None, *, native_protected: bool,
                 dbt_protected: bool) -> None:
        super().__init__()
        self.native = native
        self.target = target
        self.native_protected = native_protected
        self.dbt_protected = dbt_protected

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static("Execution protection")
            if self.native:
                yield Static(f"Native PostgreSQL connection: {self.native}", markup=False)
                yield Checkbox("Protect this native workspace", self.native_protected, id="protect-native")
                yield Static("Native Run accepts one guarded read in a PostgreSQL READ ONLY transaction. "
                             "Use a restricted database role: the UI is not a permission boundary.")
            if self.target:
                yield Static(f"dbt profile output: {self.target.destination}", markup=False)
                yield Checkbox("Protect this dbt output", self.dbt_protected, id="protect-dbt")
                yield Static("Blocks commands on this profiles.yml output in every workspace. "
                             "Builds, previews and macros cannot be guaranteed read-only.")
            else:
                yield Static("dbt output unavailable. Choose a literal target in dbt → Project Home to protect it.")
            yield Button("Save protection", id="dest-save", variant="primary", compact=True,
                         disabled=not self.native and self.target is None)
            yield Button("Cancel", id="dest-cancel", compact=True)

    @on(Button.Pressed, "#dest-save")
    def _save(self) -> None:
        self.dismiss((self.query_one("#protect-native", Checkbox).value if self.native else None,
                      self.query_one("#protect-dbt", Checkbox).value if self.target else None))
