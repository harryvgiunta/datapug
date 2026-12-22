"""Select a dbt output independently of the active native SQL connection."""
from __future__ import annotations

import os
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar
from uuid import uuid4

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.content import Content
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_profiles import (
    DbtProfile, DbtTarget, DbtTargetSettings, postgres_connection, postgres_password, postgres_password_hint,
)
from datapug.engine import DataSource, EngineError
from datapug.source_keys import profile_key, split_workspace_key

from datapug.tui.connection import ConnectionProgress, build_saved_source, release_source
from .dbt import DBTScreen
from datapug.tui.destinations import DestinationScreen, ProjectConnectionScreen
from datapug.tui.session import Session

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


class TargetPicker(DestinationScreen):
    """Highlighting a row is local; only Enter or a button accepts it."""

    AUTO_FOCUS = "#dbt-target-list"
    DEFAULT_CSS = "TargetPicker OptionList { height: auto; max-height: 12; }"

    def __init__(self, session: Session, profile: DbtProfile, override: str) -> None:
        super().__init__()
        self.session = session
        self.profile = profile
        self.override = override
        self.names = ["", *profile.outputs]
        self.targets: list[DbtTarget | None] = []

    def compose(self) -> ComposeResult:
        rows = []
        for name in self.names:
            try:
                target = self.profile.select(name)
            except DbtError as exc:
                self.targets.append(None)
                rows.append(Option(Content(str(exc)), disabled=True))
                continue
            self.targets.append(target)
            prefix = "Follow dbt default → " if not name else ""
            blocked = target.protection_key in self.session.workspace["protected_dbt_outputs"]
            linked = self.session.dbt_link(self.session.dbt_project_dir, target.protection_key)
            parts = [prefix + target.name, target.adapter or "unknown adapter"]
            if blocked:
                parts.insert(1, "PROTECTED")
            if linked:
                parts.append("SQL linked")
            parts.extend(value for value in (target.database, target.schema) if value)
            rows.append(Option(Content(" · ".join(parts))))
        active = self.targets[self.names.index(self.override)] if self.override in self.names else None
        origin = self.profile.target_origin(self.override)
        with VerticalScroll():
            yield Static(f"Switch dbt target · {self.profile.name}\n{self.profile.directory / 'profiles.yml'}", markup=False)
            yield Static(f"Current: {active.name if active else 'unresolved'} ({origin})\n"
                         f"Native SQL: {self.session.native_destination()}", markup=False)
            yield OptionList(*rows, id="dbt-target-list", markup=False)
            yield Button("Switch dbt only (Enter)", id="target-only", compact=True, variant="primary")
            yield Button("Switch dbt and SQL workspace…", id="target-both", compact=True)
            yield Button("Use once in Run selection…", id="target-once", compact=True)
            yield Button("Project Home…", id="target-home", compact=True)
            yield Button("Cancel", id="dest-cancel", compact=True)

    def on_mount(self) -> None:
        if self.override in self.names:
            index = self.names.index(self.override)
            if self.targets[index]:
                self.query_one(OptionList).highlighted = index
        self._available()

    @on(OptionList.OptionHighlighted)
    def _available(self) -> None:
        index = self.query_one(OptionList).highlighted
        target = self.targets[index] if index is not None else None
        self.query_one("#target-only", Button).disabled = target is None
        self.query_one("#target-both", Button).disabled = not target or target.adapter != "postgres"
        self.query_one("#target-once", Button).disabled = (not target or
            target.protection_key in self.session.workspace["protected_dbt_outputs"])

    @on(OptionList.OptionSelected)
    def _select(self) -> None:
        self.query_one("#target-only", Button).press()

    @on(Button.Pressed, "#target-only, #target-both, #target-once, #target-home")
    def _accept(self, event: Button.Pressed) -> None:
        if event.button.id == "target-home":
            self.dismiss((event.button.id, "", None))
        elif (index := self.query_one(OptionList).highlighted) is not None and self.targets[index]:
            self.dismiss((event.button.id, self.names[index], self.targets[index]))


def _reference(target: DbtTarget) -> dict[str, str]:
    return {"profiles_dir": str(target.profiles_dir), "profile": target.profile, "target": target.name}


class ProfileLogin(DestinationScreen):
    """Only the explicit Connect gesture can look up the profile password."""

    BINDINGS: ClassVar = [Binding("f8", "cancel", "Cancel connection", show=False)]
    AUTO_FOCUS = "#profile-connect"

    def __init__(self, session: Session, target: DbtTarget, key: str = "") -> None:
        super().__init__()
        self.session = session
        self.target = target
        self.fields = postgres_connection(target, os.environ)
        self.hint = postgres_password_hint(target)
        self.scope = uuid4().hex
        if key:
            self.restore_scope(key)
        self._source = session.source
        self._progress: ConnectionProgress | None = None

    @property
    def key(self) -> str:
        return profile_key({**self.fields, "workspace_id": self.scope})

    def restore_scope(self, key: str) -> None:
        endpoint, scope = split_workspace_key(key)
        if not scope or endpoint != profile_key(self.fields):
            raise DbtError("This profile now points elsewhere. Connect from the target picker to open a new workspace.")
        self.scope = scope

    def compose(self) -> ComposeResult:
        fields = self.fields
        with VerticalScroll():
            yield Static(f"Connect native PostgreSQL · {self.target.profile} / {self.target.name}\n"
                         f"{self.target.profiles_dir / 'profiles.yml'}", markup=False)
            yield Static(f"Server: {fields['host']}:{fields['port']} · SSL: {fields['sslmode']}\n"
                         f"{self.session.postgres_destination(fields)}\nPassword: {self.hint}", markup=False)
            yield Static("Only connect if you trust this profile and server. DataPug remembers the profile reference, "
                         "not the password. Native SQL can write independently of dbt protection.")
            yield Input(placeholder="Session password (leave blank to use profile)", password=True,
                        id="profile-password", compact=True)
            yield Static("", id="profile-error", markup=False)
            yield Button("Connect PostgreSQL", id="profile-connect", variant="primary", compact=True)
            yield Button("Cancel", id="dest-cancel", compact=True)

    @on(Input.Submitted, "#profile-password")
    @on(Button.Pressed, "#profile-connect")
    def _connect(self) -> None:
        if self._progress is not None or self.session.source is not self._source or self.session.busy:
            return
        entry = self.query_one(Input)
        error = self.query_one("#profile-error", Static)
        try:
            if postgres_connection(self.target, os.environ) != self.fields:
                raise DbtError("PostgreSQL settings changed. Reopen the connection to review them.")
            password = entry.value or postgres_password(self.target, os.environ)
        except DbtError as exc:
            error.update(str(exc))
            entry.focus()
            return
        entry.value = ""
        entry.disabled = True
        error.update("")
        button = self.query_one("#profile-connect", Button)
        button.disabled = True
        label = f"{self.target.profile} / {self.target.name}"

        def build() -> DataSource:
            try:
                return build_saved_source(self.session, profile={**self.fields, "password": password,
                    "kind": "postgres-live", "workspace_id": self.scope, "display": label})
            except EngineError:
                raise EngineError("Cannot connect to PostgreSQL. Check the login, server and schema access.") from None

        def valid() -> bool:
            return self.is_mounted and self.app.screen is self and self.session.source is self._source

        def failed(message: str) -> None:
            self._progress = None
            entry.disabled = button.disabled = False
            error.update(message)
            entry.focus()

        def opened(source: DataSource) -> None:
            try:
                unchanged = (postgres_connection(self.target, os.environ) == self.fields
                             and self.session._source_identity(source) == self.key and not self.session.busy)
            except DbtError:
                unchanged = False
            if not unchanged:
                release_source(source)
                failed("Connection or profile changed. Close and reopen to review it.")
                return
            self.dismiss(source)

        self._progress = ConnectionProgress(label, build, opened, valid=valid, failed=failed)
        self.query_one(VerticalScroll).mount(self._progress)


def reconnect_profile(app: DataPugApp, source_id: str, connected: Callable[[DataSource | None], None], *,
                      prompt: bool) -> bool:
    """A native connection edit supersedes the reference. Never use a profile on startup."""
    session = app.session
    key = session.source_key(source_id)
    state = session.workspace["source_workspaces"].get(key, {})
    ref = state.get("dbt_postgres")
    if not ref or not state.get("dbt_enabled") or any(profile_key(p) == key for p in session.postgres_profiles):
        return False
    if not prompt:
        app._set_status("Reconnect to review the PostgreSQL profile before using it.")
        return True
    try:
        settings = DbtTargetSettings(ref["profiles_dir"], ref["target"])
        target = settings.resolve(Path(ref["profiles_dir"]), {"profile": ref["profile"]})
        if target is None:
            raise DbtError("The saved PostgreSQL profile is no longer available.")
        login = ProfileLogin(session, target, key)
    except DbtError as exc:
        app.notify(str(exc), severity="warning", markup=False)
    else:
        app.push_screen(login, connected)
    return True


class ProjectTargets:
    """One captured source/project across choice, optional connection and publication."""

    def __init__(self, app: DataPugApp) -> None:
        self.app = app
        self.session = app.session
        self.origin = app._workspace_key
        self.source = self.session.source
        self.home = self.session.dbt_project_dir
        self.settings = self.session.dbt_target_settings(self.home)
        self.override = self.settings.override

    def _current(self, target: DbtTarget | None) -> bool:
        session = self.session
        if (self.app._closing or self.app.runs.busy or session.busy or self.source is not session.source
                or self.origin != self.app._workspace_key or not session.dbt_enabled
                or self.home != session.dbt_project_dir or self.settings != session.dbt_target_settings(self.home)):
            return False
        try:
            project = DbtFiles(self.home)
            return replace(self.settings, override=self.override).resolve(project.root, project.config) == target
        except (DbtError, OSError):
            return False

    def choose(self) -> None:
        try:
            project = DbtFiles(self.home)
            profile = self.settings.profile(project.root, project.config)
        except (DbtError, OSError):
            profile = None
        if profile is None:
            self.app.push_screen(DBTScreen(self.app))
        else:
            self.app.push_screen(TargetPicker(self.session, profile, self.override), self._selected)

    def _selected(self, choice: tuple[str, str, DbtTarget | None] | None) -> None:
        if not choice:
            return
        action, self.override, target = choice
        if action == "target-home":
            self.app.push_screen(DBTScreen(self.app))
        elif not target or not self._current(target):
            self.app._set_status("The dbt workspace changed. Reopen the target picker.")
        elif action == "target-both":
            self.link(target)
        elif action == "target-once":
            self.app.action_dbt_selection(once=target)
        else:
            self.app._capture_workspace()
            if self.app._dbt_workspace_settings(dbt_target_override=self.override):
                self.app._dbt_settings_changed()
                self.app._set_status(f"dbt: {target.profile} / {target.name} · native SQL unchanged")

    def link(self, target: DbtTarget | None) -> None:
        session = self.session
        choices = session.project_postgres_choices()
        linked = (session.dbt_link(self.home, target.protection_key) if target else "")
        if not linked and not target:
            linked = session.workspace["source_workspaces"].get(self.origin, {}).get("linked_postgres", "")

        def choose(key: str | None) -> None:
            if not key:
                return
            if not self._current(target):
                self.app._set_status("The project or target changed. Reopen the connection picker.")
                return
            if key == ProjectConnectionScreen.FROM_TARGET and target:
                self._from_target(target)
                return
            current = session.project_postgres_choices()
            if key not in current or current[key] != choices.get(key):
                self.app._set_status("Connection choices changed. Choose the connection again.")
                return
            assigned = session.workspace["source_workspaces"].get(key, {}).get("dbt_project_dir")
            same_home = (bool(assigned) and os.path.normcase(session._dbt_root(assigned))
                         == os.path.normcase(session._dbt_root(self.home)))
            if assigned and not same_home:
                self.app._set_status("This connection belongs to another project. Clone its workspace or choose another connection.")
                return
            if assigned and session.dbt_project_config(assigned, key) != session.dbt_project_config(self.home):
                self.app._set_status("Project settings differ. Save the shared settings in Project Home first.")
                return
            source_id = current[key][1]
            if session.source_connected(source_id):
                self._publish(session.sources[source_id], key, target)
            else:
                self.app.reconnect_source(source_id, lambda source: self._publish(source, key, target))

        screen = ProjectConnectionScreen([(label, key) for key, (label, _) in choices.items()], linked, target)
        self.app.push_screen(screen, choose)

    def _from_target(self, target: DbtTarget) -> None:
        session = self.session
        ref = _reference(target)
        try:
            login = ProfileLogin(session, target)
        except DbtError as exc:
            self.app.notify(str(exc), severity="warning", markup=False)
            return
        # Reuse the same drafts only for the original public endpoint and named output.
        home_key = os.path.normcase(session._dbt_root(self.home))
        for key, state in session.workspace["source_workspaces"].items():
            endpoint, scope = split_workspace_key(key)
            saved_ref = state.get("dbt_postgres")
            same_ref = (isinstance(saved_ref, dict)
                        and os.path.normcase(saved_ref.get("profiles_dir", "")) == os.path.normcase(ref["profiles_dir"])
                        and saved_ref.get("profile") == ref["profile"]
                        and saved_ref.get("target") == ref["target"])
            same_home = (bool(state.get("dbt_project_dir"))
                         and os.path.normcase(session._dbt_root(state["dbt_project_dir"])) == home_key)
            if (scope and same_home and same_ref
                    and endpoint == profile_key(login.fields)
                    and not any(profile_key(p) == key for p in session.postgres_profiles)):
                source = next((s for s in session.sources.values() if session._source_identity(s) == key
                               and session.source_connected(s.id)), None)
                if source is not None:
                    self._publish(source, key, target)
                    return
                login.restore_scope(key)
                break
        self.app.push_screen(login, lambda source: self._publish(source, login.key, target, ref))

    def _publish(self, source: DataSource | None, key: str, target: DbtTarget | None,
                 ref: dict[str, str] | None = None) -> None:
        if source is None:
            return
        session, app = self.session, self.app
        registered = session.sources.get(source.id) is source
        try:
            if (not self._current(target) or session._source_identity(source) != key or not app._finish_yaml_edit()):
                app._set_status("The workspace or connection changed; project link not saved.")
                return
            app._capture_workspace()
            states = deepcopy(session.workspace["source_workspaces"])
            if self.origin.startswith("dbt:"):
                states[self.origin]["linked_postgres"] = key
            dest = states.setdefault(key, {"document_id": "", "function_draft": None, "active_view": "workspace"})
            dest.update(dbt_enabled=True, dbt_project_dir=self.home, dbt_target_override=self.override)
            if ref:
                dest["dbt_postgres"] = ref
            updates = session.dbt_project_updates(states, key, self.home, link=target.protection_key if target else "")
            if not registered:
                updates["sources"] = {
                    **session.workspace["sources"],
                    key: {"id": source.id, "display": source.display, "kind": source.kind, "path": ""},
                }
            if not app._save_dbt_settings(**updates):
                return
            if not registered:
                app._source_added(source, activate=False)
                registered = True
            if key == self.origin:
                app._dbt_settings_changed()
            else:
                app.select_source(source.id)
        finally:
            if not registered:
                release_source(source)
