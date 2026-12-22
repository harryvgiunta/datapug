"""Open a local checkout or create an empty dbt project or Pagila example."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from os.path import lexists
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.content import Content
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, Select, Static

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_run import discover_dbt_project
from datapug_dbt.dbt_setup import TARGETS, plan_scaffold, setup_directory, write_scaffold
from datapug.engine import DataSource
from datapug_dbt.pagila_project import PAGILA_PROJECT, PAGILA_REPOSITORY, PagilaProject, load_pagila
from datapug.sql import relation_name
from datapug.tui.add_source import AddSourceModal
from datapug.tui.connection import release_source
from datapug.tui.query_toolbar import shortcut

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


@dataclass(frozen=True)
class CreatedProject:
    source_id: str
    home: str
    example: bool
    offer_git: bool = False
    draft_exercise: str = ""
    trial: bool = False


@dataclass(frozen=True)
class _ProjectLink:
    source: DataSource
    source_key: str
    previous_home: str


def _example_directory(folder: str) -> str:
    home = Path.home()
    name = folder
    number = 2
    while lexists(home / name):
        name = f"{folder}_{number}"
        number += 1
    return f"~/{name}"


class OpenDbtProject(ModalScreen[Path | None]):
    """Use the same directory discovery and link restrictions as datapug <directory>."""

    BINDINGS = [Binding("escape", "cancel", "Back")]
    AUTO_FOCUS = "#dbt-project-dir"
    DEFAULT_CSS = """
    OpenDbtProject { align: center middle; background: $background; }
    OpenDbtProject > Vertical { width: 68; max-width: 100%; height: auto; max-height: 100%;
                                padding: 0 1; border: round $accent; background: $surface; }
    OpenDbtProject VerticalScroll { height: auto; max-height: 1fr; scrollbar-size-vertical: 1; }
    OpenDbtProject #dbt-message { height: auto; color: $text-warning; }
    OpenDbtProject Horizontal { height: auto; margin-top: 1; }
    """

    def compose(self) -> ComposeResult:
        with Vertical() as panel:
            panel.border_title = "Open a dbt project"
            with VerticalScroll(can_focus=False):
                yield Static("Choose the directory containing dbt_project.yml or a subdirectory. "
                             "Open files without connecting or running dbt.")
                yield Input(placeholder="Local project directory", id="dbt-project-dir")
                yield Static("", id="dbt-message", markup=False)
            with Horizontal():
                yield Button("Open", id="dbt-open", variant="primary", compact=True)
                yield Button("Back", id="dbt-close", compact=True)

    @on(Button.Pressed, "#dbt-open")
    @on(Input.Submitted, "#dbt-project-dir")
    def _open(self) -> None:
        field = self.query_one("#dbt-project-dir", Input)
        try:
            root = discover_dbt_project(field.value.strip())
        except (DbtError, OSError, ValueError) as exc:
            message = self.query_one("#dbt-message", Static)
            message.update(str(exc) if isinstance(exc, DbtError) else
                           "Cannot access this directory. Check the path and permissions.")
            field.focus()
            self.call_after_refresh(message.scroll_visible)
        else:
            self.dismiss(root)

    @on(Button.Pressed, "#dbt-close")
    def action_cancel(self) -> None:
        self.dismiss(None)


class FirstQueryHint(Static):
    """Keep the first query visible while typing, outside the editable, saved SQL."""

    DEFAULT_CSS = """
    FirstQueryHint { display: none; height: auto; background: $surface; color: $text-accent; }
    """

    def __init__(self) -> None:
        super().__init__(id="first-query-hint", markup=False)
        self._scratch_id = ""

    def start(self, ide: DataPugApp) -> None:
        self._scratch_id = ide._document_identity
        self.update(f"Type this · {shortcut(ide, 'run_or_chat')} to run:\nselect count(*) as films from main.film")
        self.display = True

    def sync_page(self, page: str) -> None:
        if self._scratch_id:
            self.display = page == self._scratch_id

    def previewed(self, page: str) -> None:
        if self._scratch_id and page == self._scratch_id:
            self._scratch_id = ""
            self.display = False
            self.notify("Browse Schema, open models/stg_film.sql in dbt → Files, or return to README.md "
                        "to preview the package build.", title="Explore Pagila", timeout=12)


class DbtSetupScreen(ModalScreen[CreatedProject | None]):
    BINDINGS = [Binding("escape", "cancel", "Close setup")]
    DEFAULT_CSS = """
    DbtSetupScreen { align: center middle; background: $background 65%; }
    #dbt-setup { width: 100; max-width: 98%; height: 28; max-height: 95%; border: round $primary;
                 background: $surface; padding: 0 1; }
    #dbt-setup-title { text-style: bold; margin-bottom: 1; }
    #dbt-setup-questions { height: 1fr; }
    #dbt-setup Static, #dbt-setup Label { height: auto; }
    #dbt-setup Label { margin-top: 1; }
    #dbt-setup Button { margin-right: 1; }
    #dbt-setup-create-info { color: $text-muted; }
    #dbt-setup-message { color: $text-warning; }
    #dbt-setup-actions Button { width: auto; min-width: 0; padding: 0 1; }
    #dbt-setup-actions { height: auto; }
    #dbt-setup.trial { width: 66; height: auto; max-height: 100%; }
    #dbt-setup.trial #dbt-setup-questions { height: auto; max-height: 1fr; scrollbar-size-vertical: 1; }
    #dbt-setup.trial #dbt-setup-actions { margin-top: 1; }
    """

    def __init__(self, ide: DataPugApp, *, example: Literal["postgres", "sqlite"] | None = None,
                 trial: bool = False) -> None:
        super().__init__()
        self.ide = ide
        self.session = ide.session
        self.example: Literal["postgres", "sqlite"] | None = example
        self.trial = trial
        self._link = self._project_link(self.session.source) if example or self.session.source_connected() else None
        self._exercise = ""
        self._creating = False
        self.target = "d1" if self.session.dialect == "sqlite" else self.session.dialect
        self._written_home: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="dbt-setup") as panel:
            title = (f"Pagila · {'SQLite' if self.example == 'sqlite' else 'PostgreSQL'} dbt project" if self.example
                     else "New dbt project")
            if self.trial:
                panel.add_class("trial")
                panel.border_title = title
            else:
                yield Static(title, id="dbt-setup-title")
            yield from self._questions()
            yield Static("", id="dbt-setup-message", markup=False)
            with Horizontal(id="dbt-setup-actions"):
                yield Button("Esc Back" if self.trial else "Cancel", id="dbt-setup-cancel", compact=self.trial)
                yield Button("Create", id="dbt-setup-create", variant="success", compact=self.trial)

    def _questions(self) -> ComposeResult:
        with VerticalScroll(id="dbt-setup-questions"):
            if self.example:
                sqlite = self.example == "sqlite"
                assert self._link is not None
                source = "SQLite · private copy of Pagila" if sqlite else self._link.source.display
                if self.trial:
                    yield Static("Create downloads Pagila from GitHub. Nothing runs automatically. "
                                 "First query: uv may download Python and dbt-sqlite.",
                                 id="dbt-setup-create-info", markup=False)
                else:
                    yield Static(f"Project: {PAGILA_PROJECT}\nSource: {source}", markup=False)
                    yield Static(f"Download {PAGILA_REPOSITORY} from GitHub, including its README and exercise.")
                    yield Static(self._create_info(), id="dbt-setup-create-info", markup=False)
                yield Label("Project directory (empty or new)" if self.trial else
                            "Project directory (empty or new, with an existing parent)")
                folder = f"{PAGILA_PROJECT}_sqlite" if sqlite else PAGILA_PROJECT
                yield Input(_example_directory(folder), id="dbt-setup-directory", compact=self.trial)
                yield Checkbox("Set up local Git (ask later)", compact=True, id="dbt-setup-git")
                yield Checkbox("Open AI exercise (draft only)", compact=True, id="dbt-setup-exercise")
            else:
                yield Label("Which target should dbt use?")
                yield Select(self._targets(), value=self._selection(), allow_blank=False, id="dbt-setup-target")
                yield Static(self._create_info(), id="dbt-setup-create-info", markup=False)
                yield Label("Project directory (empty or new, with an existing parent)")
                yield Input(placeholder="Local project directory", id="dbt-setup-directory")
                yield Label("Project name (lowercase letters, digits and underscores)")
                yield Input(placeholder="e.g. sales_analytics", id="dbt-setup-name", max_length=48)

    def on_mount(self) -> None:
        self.query_one("#dbt-setup-directory" if self.example else "#dbt-setup-target").focus()
        self._message("")

    def _message(self, text: str) -> None:
        widget = self.query_one("#dbt-setup-message", Static)
        widget.update(text)
        widget.display = bool(text)

    def _input(self, field: str) -> str:
        return self.query_one(f"#dbt-setup-{field}", Input).value.strip()

    def _targets(self) -> list[tuple[Content, str]]:
        options = [(Content(label), key) for key, label in TARGETS.items()]
        options.append((Content("Add target…"), "add"))
        for source_id, label in self.session.setup_source_options().items():
            options.append((Content(f"Connection · {label}"), f"source:{source_id}"))
        return options

    def _selection(self) -> str:
        return f"source:{self._link.source.id}" if self._link else self.target

    @on(Select.Changed, "#dbt-setup-target")
    def _target_changed(self, event: Select.Changed) -> None:
        value = event.value
        if not isinstance(value, str) or value != event.select.value or value == self._selection():
            return
        if value in TARGETS:
            self._link = None
            self.target = value
            self._show_target()
            return
        # Adding or reconnecting is an action, not a new selection until it succeeds.
        picker = self.query_one("#dbt-setup-target", Select)
        with picker.prevent(Select.Changed):
            picker.value = self._selection()
        if value == "add":
            if self.ide.refuse_busy("Add a dbt target"):
                return
            backend = "parquet" if self.target == "duckdb" else self.target
            self.app.push_screen(AddSourceModal(self.session, initial_backend=backend), self._added)
        else:
            self.ide.use_setup_source(value.removeprefix("source:"), self._source_ready)

    def _added(self, source: DataSource | None) -> None:
        if source is None:
            return
        if self.ide._closing or not self.is_mounted:
            release_source(source)
            return
        self.ide._source_added(source, activate=False)
        self._source_ready(source)

    def _source_ready(self, source: DataSource) -> None:
        self._link = self._project_link(source)
        self.target = "d1" if source.dialect == "sqlite" else source.dialect
        picker = self.query_one("#dbt-setup-target", Select)
        with picker.prevent(Select.Changed):
            picker.set_options(self._targets())
            picker.value = self._selection()
        self._show_target()

    def _show_target(self) -> None:
        self.query_one("#dbt-setup-create-info", Static).update(self._create_info())
        self._message("")

    def _current_home(self, source_key: str) -> str:
        return self.session.workspace["source_workspaces"].get(source_key, {}).get("dbt_project_dir", "")

    def _project_link(self, source: DataSource) -> _ProjectLink:
        key = self.session.source_key(source.id)
        return _ProjectLink(source, key, self._current_home(key))

    def _create_info(self) -> str:
        if self.example == "sqlite":
            note = "Open a private copy in a separate dbt workspace."
        elif self._link is None:
            return "Create an empty project offline, or choose Add target… to connect now."
        else:
            note = f"Link project to {self._link.source.display}."
            if self._link.previous_home:
                note += f" This replaces the link to {self._link.previous_home}, not its files."
        return f"{note} No SQL or dbt commands will run."

    def _check_pagila(self, source: DataSource, project: PagilaProject) -> None:
        if source.kind != "postgres-live":
            raise DbtError("Pagila setup needs a live PostgreSQL connection.")
        for name, required in project.inputs.items():
            table = source.datasets.get(relation_name("public", name), {})
            columns = {col.name for col in table.get("columns", ())}
            missing = [column for column in required if column not in columns]
            if missing:
                raise DbtError(f"Pagila setup needs public.{name} with columns: {', '.join(missing)}. "
                               "Check the Pagila import and refresh the PostgreSQL catalog before continuing.")

    async def _create_files(self) -> str:
        folder = self._input("directory")
        if self.example is None:
            plan = plan_scaffold(folder, self._input("name"), self.target)
            write_scaffold(plan)
            return str(plan.directory.path)

        directory = setup_directory(folder)
        self._message("Downloading and verifying the Pagila project from GitHub…")
        project = await asyncio.to_thread(load_pagila, directory, self.example)
        self._check_link()
        if self.example == "postgres":
            assert self._link is not None
            self._check_pagila(self._link.source, project)
        await asyncio.to_thread(project.write)
        if self.query_one("#dbt-setup-exercise", Checkbox).value:
            self._exercise = project.exercise
        return str(directory.path)

    def _check_link(self) -> None:
        link = self._link
        if link is None:
            return
        source_id = link.source.id
        if (self.session.sources.get(source_id) is not link.source
                or self.example and self.session.source is not link.source
                or self.example != "sqlite" and not self.session.source_connected(source_id)
                or self.session.source_key(source_id) != link.source_key
                or self._current_home(link.source_key) not in (link.previous_home, self._written_home)):
            raise DbtError("The selected source or project link changed. Reopen setup to select the target.")

    @on(Button.Pressed, "#dbt-setup-create")
    def _create(self) -> None:
        if self._creating or self.ide.refuse_busy("Create dbt project"):
            return
        self._creating = True
        self.query_one("#dbt-setup-actions").disabled = True
        self.query_one("#dbt-setup-questions").disabled = True
        self.run_worker(self._publish(), name="create dbt project")

    async def _publish(self) -> None:
        try:
            self._check_link()
            if self._written_home is None:
                self._written_home = await self._create_files()
            if self.ide._closing or not self.is_mounted:
                return
            self._check_link()
            home = self._written_home
            source = self._link.source if self._link and self.example != "sqlite" else None
            source_id = self.ide.link_new_dbt_project(source, home, target=self.example or self.target)
            if source_id is None:
                raise DbtError(f"Project files were created in {home}, but the workspace link was not saved. "
                               "Retry Link or open the project manually after fixing workspace storage.")
            example = self.example is not None
            self.dismiss(CreatedProject(
                source_id, home, example,
                offer_git=example and self.query_one("#dbt-setup-git", Checkbox).value,
                draft_exercise=self._exercise,
                trial=self.trial,
            ))
        except (DbtError, OSError) as exc:
            if self.is_mounted and not self.ide._closing:
                self._creating = False
                self._message(str(exc))
                self.query_one("#dbt-setup-actions").disabled = False
                if self._written_home is None:
                    self.query_one("#dbt-setup-questions").disabled = False
                    field = "directory" if self.example or not self._input("directory") else "name"
                    self.query_one(f"#dbt-setup-{field}", Input).focus()
                else:
                    create = self.query_one("#dbt-setup-create", Button)
                    create.label = "Retry Link"
                    create.focus()
                    self.query_one("#dbt-setup-cancel", Button).label = "Close"

    @on(Input.Submitted, "#dbt-setup-directory")
    @on(Input.Submitted, "#dbt-setup-name")
    def _submit(self, event: Input.Submitted) -> None:
        event.stop()
        if self.trial:
            # Editing the path is not consent to download. Require activation of Create.
            self.query_one("#dbt-setup-create", Button).focus()
        elif not self.example and event.input.id == "dbt-setup-directory":
            self.query_one("#dbt-setup-name", Input).focus()
        else:
            self._create()

    @on(Button.Pressed, "#dbt-setup-cancel")
    def action_cancel(self) -> None:
        if not self._creating:
            self.dismiss(None)
