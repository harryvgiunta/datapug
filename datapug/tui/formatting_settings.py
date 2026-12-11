"""Grouped, draft-then-save controls shared by all three SQL formatting profiles."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, cast

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Checkbox, Input, Select, Static

from datapug.formatting import (
    DEFAULT_FORMATTING, FORMAT_GROUPS, FORMATTING_DIALECTS, FormattingProfile,
)
from datapug.repo_formatting import REPO_FORMATTER_MODES, TOOL_LABELS as PROJECT_TOOLS, RepoFormatterMode

from .query_editor import QueryTextArea
from .session import Session
from .sql_layout import format_sql


_PREVIEW_SQL = (
    "with Recent as (select Id, Total from Orders where Total>0), "
    "Active as (select Id,Total from Recent) "
    "select a.Id OrderId,cast(a.Total as integer) Amount, "
    "case when a.Total>10 then 'High' else 'Low' end Band, "
    "coalesce( c.Name,'Guest') Customer,a.Total + 1 Adjusted "
    "from (select Id,Total from Active) a left join Customers c on a.Id=c.Id "
    "where a.Total>=1 and      a.Total<100 or c.Id=1 ORDER BY OrderId;"
)


def _field_id(key: str) -> str:
    return "formatting-" + key.replace("_", "-")

class _FormatLabel(Static):
    def __init__(self, label: str, control: Select[str] | Input | Checkbox) -> None:
        super().__init__(label, classes="format-label")
        self._control = control

    def on_click(self, event: events.Click) -> None:
        if event.button == 1:
            self._control.focus()
            if isinstance(self._control, Checkbox):
                self._control.toggle()



class FormattingSettings(Vertical):
    DEFAULT_CSS = """
    FormattingSettings { height: 1fr; margin-top: 1; }
    FormattingSettings .format-row { height: auto; }
    FormattingSettings .format-label { width: 26; max-width: 52%; height: auto; margin-right: 1; }
    FormattingSettings .format-choice { width: 1fr; max-width: 26; min-width: 0; }
    FormattingSettings .format-field { height: auto; }
    FormattingSettings Input.format-field { width: 7; padding: 0 1; }
    FormattingSettings .format-group { height: 1; margin: 1 0 0 0; color: $accent; text-style: bold; }
    #formatting-body { layout: horizontal; height: 1fr; }
    #formatting-profile, #formatting-options { width: 54; }
    #formatting-profile { padding-right: 2; }
    #formatting-options { height: 1fr; padding-right: 1; scrollbar-size-vertical: 1; scrollbar-gutter: stable; }
    #formatting-preview-pane { width: 1fr; height: 1fr; border-left: solid $border-blurred; padding-left: 1; }
    #formatting-preview-title { height: 1; color: $accent; text-style: bold; }
    #formatting-preview { height: 1fr; scrollbar-size-vertical: 1; }
    FormattingSettings.narrow #formatting-body { layout: vertical; }
    FormattingSettings.narrow #formatting-profile,
    FormattingSettings.narrow #formatting-options { width: 100%; }
    FormattingSettings.narrow #formatting-preview-pane {
        border-left: none;
        border-top: solid $border-blurred;
        padding-left: 0;
    }
    #formatting-buttons { height: 1; margin-top: 1; }
    #formatting-buttons Button { min-width: 0; margin-right: 1; }
    #formatting-status { height: auto; color: $text-muted; }
    #formatting-status.error { color: $error; }
    #repo-format-box { height: auto; border-bottom: solid $border-blurred; padding-bottom: 1; margin-bottom: 1; }
    #repo-format-summary { height: auto; color: $text-muted; }
    #repo-format-controls { height: auto; margin-top: 0; }
    #repo-format-controls Select { width: 28; margin-right: 1; }
    #repo-format-controls Checkbox { width: auto; margin-right: 1; }
    #repo-format-controls Button { min-width: 0; }
    """

    def __init__(self, session: Session, dialect: str, *, on_repo_change: Callable[[], None] | None = None) -> None:
        super().__init__(id="formatting-settings", classes="narrow")
        self.session = session
        self._on_repo_change = on_repo_change
        self._active_dialect = dialect
        self._dialect = dialect if dialect in FORMATTING_DIALECTS else "postgres"
        self._fields: dict[str, Input | Select[str] | Checkbox] = {}
        self._drafts: dict[str, dict[str, str | bool]] = {}
        self._preview_key: tuple[str, FormattingProfile] | None = None
        self._repo_status_busy = False
        self._repo_status_pending = False

    def compose(self) -> ComposeResult:
        profile = self.session.formatting_profile(self._dialect)
        with Vertical(id="repo-format-box"):
            yield Static("", id="repo-format-summary", markup=False)
            with Horizontal(id="repo-format-controls"):
                yield Select(
                    list(REPO_FORMATTER_MODES),
                    value=self.session.repo_formatter_mode,
                    allow_blank=False,
                    compact=True,
                    id="repo-format-mode",
                    tooltip="Choose whether dbt project files defer to .sqlfluff / sqlfmt or use DataPug's built-in profile",
                )
                yield Checkbox(
                    "Auto-format on idle autosave",
                    value=self.session.repo_format_on_autosave,
                    compact=True,
                    id="repo-format-autosave",
                    tooltip="Run trusted sqlfmt / non-dbt SQLFluff automatically after a short typing pause",
                )
                yield Button("Revoke CLI trust", compact=True, id="repo-format-revoke")
        dialect = Select([(label, key) for key, label in FORMATTING_DIALECTS.items()], value=self._dialect,
                         allow_blank=False, compact=True, id="formatting-dialect", classes="format-choice")
        with Horizontal(id="formatting-profile", classes="format-row"):
            yield _FormatLabel("Dialect profile", dialect)
            yield dialect
        with Vertical(id="formatting-body"):
            with VerticalScroll(id="formatting-options", can_focus=False):
                for group, options in FORMAT_GROUPS:
                    yield Static(group, classes="format-group")
                    for option in options:
                        value = getattr(profile, option.key)
                        kwargs = {"id": _field_id(option.key), "compact": True, "tooltip": option.help}
                        if option.choices:
                            field = Select(option.choices, value=value, allow_blank=False,
                                           classes="format-field format-choice", **kwargs)
                        elif option.bounds is not None:
                            field = Input(str(value), type="integer", max_length=3, classes="format-field", **kwargs)
                        else:
                            field = Checkbox(value=value, name=option.label, classes="format-field", **kwargs)
                        self._fields[option.key] = field
                        with Horizontal(classes="format-row"):
                            yield _FormatLabel(option.label, field).with_tooltip(option.help)
                            yield field
            with Vertical(id="formatting-preview-pane"):
                yield Static("SQL preview", id="formatting-preview-title")
                self._preview_key = (self._dialect, profile)
                yield QueryTextArea(format_sql(_PREVIEW_SQL, self._dialect, profile), dialect=self._dialect,
                                    id="formatting-preview", read_only=True, show_cursor=False,
                                    highlight_cursor_line=False, compact=True)
        yield Static("", id="formatting-status", markup=False)
        with Horizontal(id="formatting-buttons"):
            yield Button("Save profile", compact=True, variant="primary", id="formatting-save")
            yield Button("Reset to defaults", compact=True, id="formatting-reset")

    def on_mount(self) -> None:
        self.refresh_repo_status()

    def refresh_repo_status(self) -> None:
        box = self.query_one("#repo-format-box", Vertical)
        show = bool(self.session.dbt_enabled and self.session.dbt_project_dir)
        box.display = show
        if not show:
            return
        mode = self.session.repo_formatter_mode
        cfg = self.session.cached_repo_formatting()
        summary = self.query_one("#repo-format-summary", Static)
        if mode == "native":
            summary.update("Repository formatting: Built-in DataPug profile only (ignoring .sqlfluff / sqlfmt).")
        elif cfg is None:
            summary.update("Checking repository formatting configuration…")
            self._repo_status_pending = True
            if not self._repo_status_busy:
                self._repo_status_busy = True
                self.run_worker(self._load_repo_status, group="settings-repo-format", exit_on_error=False)
        elif cfg.is_repo_managed:
            tool = PROJECT_TOOLS.get(cfg.tool, cfg.tool)
            if cfg.executable is not None and self.session.is_formatter_trusted(cfg.trust_fingerprint):
                cli_note = "CLI trusted (explicit Ctrl+Shift+F/Ctrl+S only — dbt templater)" if cfg.uses_dbt_templater else "CLI trusted"
            elif cfg.executable is not None:
                cli_note = "CLI found · press Ctrl+S or Ctrl+Shift+F to trust"
            else:
                cli_note = f"{tool} CLI not installed · editor style matched offline"
            summary.update(f"Active repo config: {cfg.summary} · {cli_note}")
        else:
            summary.update("No .sqlfluff, [tool.sqlfmt], or pre-commit SQL formatter detected — using built-in profile below.")
        mode_select = self.query_one("#repo-format-mode", Select)
        with mode_select.prevent(Select.Changed):
            mode_select.value = mode
        autosave_cb = self.query_one("#repo-format-autosave", Checkbox)
        with autosave_cb.prevent(Checkbox.Changed):
            autosave_cb.value = self.session.repo_format_on_autosave
        autosave_cb.disabled = mode == "native" or bool(cfg is not None and cfg.uses_dbt_templater)
        revoke_btn = self.query_one("#repo-format-revoke", Button)
        revoke_btn.display = bool(self.session.trusted_formatter_fingerprints())

    async def _load_repo_status(self) -> None:
        try:
            while self._repo_status_pending and self.is_mounted:
                self._repo_status_pending = False
                home = self.session.dbt_project_dir
                if not self.session.dbt_enabled or not home:
                    continue
                await asyncio.to_thread(self.session.refresh_repo_formatting, home)
                if self.is_mounted:
                    self.refresh_repo_status()
        finally:
            self._repo_status_busy = False

    @on(Select.Changed, "#repo-format-mode")
    def _repo_mode_changed(self, event: Select.Changed) -> None:
        if isinstance(event.value, str) and event.value == event.select.value:
            try:
                self.session.set_repo_formatter_settings(mode=cast(RepoFormatterMode, event.value))
            except ValueError as exc:
                self._status(str(exc), error=True)
                return
            if self._on_repo_change is not None:
                self._on_repo_change()
            self.refresh_repo_status()
            self._status("Repository formatting mode saved")

    @on(Checkbox.Changed, "#repo-format-autosave")
    def _repo_autosave_changed(self, event: Checkbox.Changed) -> None:
        try:
            self.session.set_repo_formatter_settings(format_on_autosave=bool(event.value))
        except ValueError as exc:
            self._status(str(exc), error=True)
            return
        if self._on_repo_change is not None:
            self._on_repo_change()
        self.refresh_repo_status()
        self._status("Repository autosave formatting preference saved")

    @on(Button.Pressed, "#repo-format-revoke")
    def _repo_revoke_trust(self) -> None:
        try:
            self.session.revoke_trusted_formatters()
        except ValueError as exc:
            self._status(str(exc), error=True)
            return
        if self._on_repo_change is not None:
            self._on_repo_change()
        self.refresh_repo_status()
        self._status("Revoked trusted repository formatter CLIs for this workspace")

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 86, "narrow")

    def focus_profile(self) -> None:
        self.query_one("#formatting-dialect", Select).focus()

    def follow_active_dialect(self, dialect: str) -> None:
        """Select the new active source on retarget; browsing profiles never retargets SQL."""
        if dialect != self._active_dialect and dialect in FORMATTING_DIALECTS:
            self._active_dialect = dialect
            self.query_one("#formatting-dialect", Select).value = dialect
            self._switch_profile(dialect)

    def _read_fields(self) -> dict[str, str | bool]:
        return {key: cast(str | bool, field.value) for key, field in self._fields.items()}

    def _load_fields(self, values: dict[str, str | bool]) -> None:
        with self.prevent(Input.Changed, Select.Changed, Checkbox.Changed):
            for key, field in self._fields.items():
                value = values[key]
                if isinstance(field, Checkbox):
                    field.value = value is True
                else:
                    field.value = str(value)

    @staticmethod
    def _profile_values(profile: FormattingProfile) -> dict[str, str | bool]:
        return {option.key: str(value) if option.bounds is not None else value
                for _, options in FORMAT_GROUPS for option in options
                for value in (getattr(profile, option.key),)}

    def _switch_profile(self, dialect: str) -> None:
        if dialect == self._dialect:
            return
        self._drafts[self._dialect] = self._read_fields()
        self._dialect = dialect
        draft = self._drafts.get(dialect)
        self._load_fields(draft if draft is not None else self._profile_values(self.session.formatting_profile(dialect)))
        self._status("")
        self._update_preview()

    @on(Select.Changed, "#formatting-dialect")
    def _profile_changed(self, event: Select.Changed) -> None:
        if isinstance(event.value, str) and event.value == event.select.value:
            self._switch_profile(event.value)

    @on(Input.Changed, ".format-field")
    @on(Select.Changed, ".format-field")
    @on(Checkbox.Changed, ".format-field")
    def _edited(self) -> None:
        self._status("")
        self._update_preview()

    def _update_preview(self) -> None:
        profile = self._read_profile(preview=True)
        if profile is None or (self._dialect, profile) == self._preview_key:
            return
        preview = self.query_one("#formatting-preview", QueryTextArea)
        preview.dialect = self._dialect
        text = format_sql(_PREVIEW_SQL, self._dialect, profile)
        if preview.text != text:
            preview.load_text(text)
        self._preview_key = (self._dialect, profile)

    def _status(self, text: str, *, error: bool = False) -> None:
        status = self.query_one("#formatting-status", Static)
        status.display = bool(text)
        status.set_class(error, "error")
        status.update(text)

    @on(Button.Pressed, "#formatting-reset")
    def _reset(self) -> None:
        self._load_fields(self._profile_values(DEFAULT_FORMATTING))
        self._update_preview()
        self._status("Defaults staged")

    def _read_profile(self, *, preview: bool = False) -> FormattingProfile | None:
        saved = None
        fields: dict[str, Any] = {}  # Each value is checked against its option before unpacking.
        for _, options in FORMAT_GROUPS:
            for option in options:
                field = self._fields[option.key]
                value = field.value
                if isinstance(field, Input):
                    try:
                        value = int(field.value)
                    except ValueError:
                        value = None
                try:
                    option.validate(value)
                except ValueError as exc:
                    if not preview:
                        self._status(str(exc), error=True)
                        field.focus()
                        return None
                    # An empty or invalid number while typing must not block the other preview controls.
                    saved = saved or self.session.formatting_profile(self._dialect)
                    value = getattr(saved, option.key)
                fields[option.key] = value
        return FormattingProfile(**fields)

    @on(Button.Pressed, "#formatting-save")
    def _save(self) -> None:
        profile = self._read_profile()
        if profile is None:
            return
        if profile == self.session.formatting_profile(self._dialect):
            self._status("Profile unchanged")
            return
        try:
            self.session.update_settings(formatting={self._dialect: profile})
        except ValueError as exc:
            self._status(str(exc), error=True)
            return
        self._status(f"{FORMATTING_DIALECTS[self._dialect]} profile saved")
