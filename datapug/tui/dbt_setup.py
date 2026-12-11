"""Create a source-bound dbt project from a Pagila example or setup interview."""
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

from datapug.ai.client import AIError
from datapug.ai.dbt_setup import WORKLOADS, SetupAdvice, recommend_setup
from datapug.dbt import DbtError
from datapug.dbt_setup import (
    CHECKS, MATERIALIZATIONS, PAGILA_PROJECT, TARGETS, DbtScaffold, SetupInput,
    plan_pagila_postgres, plan_pagila_sqlite, plan_scaffold, setup_directory, setup_inputs, setup_name, write_scaffold,
)
from datapug.engine import DataSource
from datapug.pagila_sqlite import checkout_replica, replica_source
from datapug.sql import relation_name
from .add_source import AddSourceModal

if TYPE_CHECKING:
    from .app import DataPugApp


@dataclass(frozen=True)
class _ProjectLink:
    source: DataSource
    source_key: str
    previous_home: str


def _write_sqlite_project(plan: DbtScaffold, checkout: Path | None) -> None:
    with replica_source(checkout) as database:
        write_scaffold(plan, binary_sources={"pagila.sqlite3": database})


def _example_directory(folder: str) -> str:
    home = Path.home()
    name = folder
    number = 2
    while lexists(home / name):
        name = f"{folder}_{number}"
        number += 1
    return f"~/{name}"


class DbtSetupScreen(ModalScreen[tuple[str, str] | None]):
    BINDINGS = [Binding("escape", "cancel", "Close setup")]
    DEFAULT_CSS = """
    DbtSetupScreen { align: center middle; background: $background 65%; }
    #dbt-setup { width: 100; max-width: 98%; height: 95%; border: round $primary;
                 background: $surface; padding: 0 1; }
    #dbt-setup-title { text-style: bold; margin-bottom: 1; }
    #dbt-setup-questions { height: 1fr; }
    #dbt-setup-questions Vertical { height: auto; }
    #dbt-setup Static, #dbt-setup Label { height: auto; }
    #dbt-setup Label { margin-top: 1; }
    #dbt-setup Button { margin-right: 1; }
    #dbt-setup-source-help, #dbt-setup-ai-status { margin-bottom: 1; }
    #dbt-setup-connect { margin-top: 1; }
    #dbt-setup-message { color: $text-warning; }
    #dbt-setup-actions Button { width: auto; min-width: 0; padding: 0 1; }
    #dbt-setup-actions { height: auto; }
    #dbt-setup-advice-actions { height: auto; }
    """

    def __init__(self, ide: DataPugApp, *, example: Literal["postgres", "sqlite"] | None = None) -> None:
        super().__init__()
        self.ide = ide
        self.session = ide.session
        self.example = example
        self._link = self._project_link(self.session.source)
        self._checkout = checkout_replica() if example == "sqlite" else None
        self._creating = False
        self.stage = 1
        self.target = "d1" if self.session.dialect == "sqlite" else self.session.dialect
        self._written_home: str | None = None
        self.advice: SetupAdvice | None = None
        self._advice_snapshot: tuple | None = None
        self._advice_source_key: str | None = None
        self._advice_worker = None
        self._advice_generation = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="dbt-setup"):
            title = (f"Pagila · {'SQLite' if self.example == 'sqlite' else 'PostgreSQL'} dbt project" if self.example
                     else "New dbt project · AI setup interview")
            yield Static(title, id="dbt-setup-title")
            yield from self._questions()
            yield Static("", id="dbt-setup-message", markup=False)
            with Horizontal(id="dbt-setup-actions"):
                yield Button("Cancel", id="dbt-setup-cancel")
                if not self.example:
                    yield Button("Back", id="dbt-setup-back")
                    yield Button("Continue", id="dbt-setup-next", variant="primary")
                yield Button("Create", id="dbt-setup-create", variant="success")

    def _questions(self) -> ComposeResult:
        with VerticalScroll(id="dbt-setup-questions"):
            if self.example:
                sqlite = self.example == "sqlite"
                source = "SQLite · private copy of Pagila" if sqlite else self._link.source.display
                schema = "main" if sqlite else "public"
                yield Static(f"Project: {PAGILA_PROJECT}\nSource: {source}", markup=False)
                yield Static(f"Models: stage {schema}.film and count films. Tests: check the count and require "
                             "film_id to be unique and non-null.")
                yield Static(self._create_info(), id="dbt-setup-create-info", markup=False)
                yield Label("Project directory (empty or new, with an existing parent)")
                folder = f"{PAGILA_PROJECT}_sqlite" if sqlite else PAGILA_PROJECT
                yield Input(_example_directory(folder), id="dbt-setup-directory")
            else:
                with Vertical(id="dbt-setup-step-1"):
                    yield Static("1 / 3 · Where should we create your project?")
                    yield Label("Which target should dbt use?")
                    yield Select([(value.label, key) for key, value in TARGETS.items()], value=self.target,
                                 allow_blank=False, id="dbt-setup-target")
                    yield Label("Project directory (empty or new, with an existing parent)")
                    yield Input(placeholder="Local project directory", id="dbt-setup-directory")
                    yield Label("Project name (lowercase letters, digits and underscores)")
                    yield Input(placeholder="e.g. sales_analytics", id="dbt-setup-name", max_length=48)
                with Vertical(id="dbt-setup-step-2"):
                    yield Static("2 / 3 · Which source should the starter models read?")
                    yield Static("", id="dbt-setup-source-help", markup=False)
                    yield Static("Choose an existing source or add a new one. Credentials stay in the secure "
                                 "connection form; its Remember option uses the OS keyring.")
                    yield Label("Link the project to this DataPug source")
                    yield Select([], prompt="Choose a data source", id="dbt-setup-source")
                    yield Button("Connect selected source", id="dbt-setup-reconnect", compact=True)
                    yield Button("Add a new data source", id="dbt-setup-connect", compact=True)
                    yield Label("Upstream table, view or local Parquet input")
                    yield Select([], prompt="Choose the input", id="dbt-setup-relation")
                    with Vertical(id="dbt-setup-custom"):
                        yield Label("Source schema (exact name, no SQL quotes)", id="dbt-setup-schema-label")
                        yield Input("public", id="dbt-setup-schema")
                        yield Label("Source table/view (exact name, no SQL quotes)")
                        yield Input(id="dbt-setup-table")
                    yield Label("What should the starter models prioritize?")
                    yield Select([(label, key) for key, label in WORKLOADS.items()], value="explore",
                                 allow_blank=False, id="dbt-setup-workload")
                    yield Checkbox("My input should always have rows", id="dbt-setup-expects-rows")
                    yield Static("On the next step, you can optionally ask the configured AI provider using only "
                                 "the target type and the last two choices, not your names, paths, connection details or data.")
                with Vertical(id="dbt-setup-step-3"):
                    yield Static("3 / 3 · How should we model and test the input?")
                    yield Static("", id="dbt-setup-create-info", markup=False)
                    yield Static("Choose models and tests below, or click Get AI recommendations to ask the configured AI provider.",
                                 id="dbt-setup-ai-status", markup=False)
                    with Horizontal(id="dbt-setup-advice-actions"):
                        yield Button("Get AI recommendations", id="dbt-setup-get-advice", compact=True)
                        yield Button("Use AI choices", id="dbt-setup-use-advice", compact=True, disabled=True)
                    yield Label("Staging model name (a second model summarizes its row count)")
                    yield Input("stg_records", id="dbt-setup-model", max_length=48)
                    yield Label("Materialize the starter models as")
                    yield Select([(label, key) for key, label in MATERIALIZATIONS.items()], value="view",
                                 allow_blank=False, id="dbt-setup-materialization")
                    yield Label("What should dbt test?")
                    yield Select([(label, key) for key, label in CHECKS.items()], value="summary",
                                 allow_blank=False, id="dbt-setup-check")
                    yield Label("Optional: which column must be unique and non-null?")
                    yield Select([], prompt="No key check", id="dbt-setup-key")

    def on_mount(self) -> None:
        self._show_step(1)

    def _show_step(self, step: int) -> None:
        self.stage = step
        if not self.example:
            for index in (1, 2, 3):
                self.query_one(f"#dbt-setup-step-{index}").display = step == index
            self.query_one("#dbt-setup-back", Button).display = step > 1
            self.query_one("#dbt-setup-next", Button).display = step < 3
            self.query_one("#dbt-setup-create", Button).display = step == 3
            if step == 3:
                self.query_one("#dbt-setup-create-info", Static).update(self._create_info())
        self.query_one("#dbt-setup-questions", VerticalScroll).scroll_home(animate=False)
        self._message("")
        control = "directory" if self.example else ("target", "source", "model")[step - 1]
        self.query_one(f"#dbt-setup-{control}").focus()

    def _message(self, text: str) -> None:
        widget = self.query_one("#dbt-setup-message", Static)
        widget.update(text)
        widget.display = bool(text)

    def _value(self, field: str) -> str:
        value = self.query_one(f"#dbt-setup-{field}", Select).value
        return value if isinstance(value, str) else ""

    def _input(self, field: str) -> str:
        return self.query_one(f"#dbt-setup-{field}", Input).value.strip()

    def _sources(self, preferred: str = "") -> None:
        picker = self.query_one("#dbt-setup-source", Select)
        preferred = preferred or self._value("source") or self.session.active_id
        options = self.session.setup_source_options(TARGETS[self.target].source_kind)
        picker.set_options((Content(label), key) for key, label in options.items())
        picker.value = preferred if preferred in options else next(iter(options), Select.NULL)
        self._refresh_relations()

    def _selected_source(self) -> DataSource:
        source = self.session.sources.get(self._value("source"))
        if (source is None or source.kind != TARGETS[self.target].source_kind
                or not self.session.source_connected(source.id)):
            raise DbtError("Connect the selected source or add a new data source first.")
        return source

    @on(Select.Changed, "#dbt-setup-source")
    def _source_changed(self, event: Select.Changed) -> None:
        if self.stage == 2 and event.value == event.select.value:
            self._refresh_relations()

    def _refresh_relations(self) -> None:
        picker = self.query_one("#dbt-setup-relation", Select)
        previous = picker.value
        source_id = self._value("source")
        offline = bool(source_id) and not self.session.source_connected(source_id)
        self.query_one("#dbt-setup-reconnect", Button).display = offline
        picker.disabled = not source_id or offline
        try:
            source = self._selected_source()
        except DbtError:
            picker.set_options([])
        else:
            options: list[tuple[Content, str | int]] = [(Content(name), name) for name in setup_inputs(source)]
            if self.target != "duckdb":
                options.append((Content("Specify a relation not in the catalog"), -1))
                self.query_one("#dbt-setup-schema", Input).value = source.default_schema or "public"
            picker.set_options(options)
            values = [value for _, value in options]
            picker.value = previous if previous in values else next(iter(values), Select.NULL)
        self._custom_relation()

    @on(Select.Changed, "#dbt-setup-relation")
    def _custom_relation(self) -> None:
        self.query_one("#dbt-setup-custom").display = self.query_one("#dbt-setup-relation", Select).value == -1
        postgres = self.target == "postgres"
        self.query_one("#dbt-setup-schema-label").display = postgres
        self.query_one("#dbt-setup-schema").display = postgres

    def _upstream(self) -> SetupInput:
        source = self._selected_source()
        chosen = self.query_one("#dbt-setup-relation", Select).value
        if chosen == -1 and self.target != "duckdb":
            schema = "main" if self.target == "d1" else self.query_one("#dbt-setup-schema", Input).value
            table = self.query_one("#dbt-setup-table", Input).value
            if schema.strip() and table.strip():
                return SetupInput(schema, table)
        elif isinstance(chosen, str) and (entry := setup_inputs(source).get(chosen)):
            return entry
        raise DbtError("Choose a relation or enter the exact upstream table name and schema.")

    def _source_ready(self, source: DataSource) -> None:
        if self.is_mounted and self.stage == 2:
            self._sources(source.id)
            self._message("")

    @on(Button.Pressed, "#dbt-setup-reconnect")
    def _reconnect(self) -> None:
        if self.stage == 2 and (source_id := self._value("source")):
            self.ide.use_setup_source(source_id, self._source_ready)

    @on(Button.Pressed, "#dbt-setup-connect")
    def _connect(self) -> None:
        if self.stage != 2 or self.ide.refuse_busy("Connect a dbt source"):
            return

        def added(source: DataSource | None) -> None:
            if source is not None:
                self.ide._source_added(source, activate=False)
                self._source_ready(source)

        backend = "parquet" if self.target == "duckdb" else self.target
        self.app.push_screen(AddSourceModal(self.session, backend=backend), added)

    def _cancel_advice(self) -> None:
        self._advice_generation += 1
        if self._advice_worker is not None:
            self._advice_worker.cancel()
            self._advice_worker = None

    def _advice_key(self) -> tuple:
        source_id = self._value("source")
        return (self.target, self._value("workload"), self.query_one("#dbt-setup-expects-rows", Checkbox).value,
                id(self.session.sources.get(source_id)), self.session.source_connected(source_id),
                self.session.ai_provider_revision, self.session.ai_config)

    @on(Button.Pressed, "#dbt-setup-get-advice")
    def _request_advice(self) -> None:
        self._cancel_advice()
        self.advice = None
        self._advice_snapshot = None
        self._advice_source_key = None
        self.query_one("#dbt-setup-use-advice", Button).disabled = True
        status = self.query_one("#dbt-setup-ai-status", Static)
        config = self.session.ai_config
        try:
            config.validate()
        except ValueError:
            status.update("AI guidance is unavailable. Configure Settings → AI providers or use the choices below.")
            return
        status.update("Asking the assistant for model and test recommendations…")
        generation = self._advice_generation
        snapshot = self._advice_key()
        target, workload, expects_rows = snapshot[:3]
        source_key = self.session.source_key(self._value("source"))

        async def request() -> None:
            try:
                advice = await recommend_setup(config, target, workload, expects_rows,
                                               on_usage=self.session.ai_usage_recorder(source_key, "utility"))
            except (AIError, ValueError, TimeoutError):
                advice = None
            if generation != self._advice_generation or not self.is_mounted or self.stage != 3:
                return
            self._advice_worker = None
            if snapshot != self._advice_key():
                advice = None
            self.advice = advice
            if advice is None:
                status.update("AI guidance unavailable for this step. You can choose the models and tests below.")
            else:
                self._advice_snapshot = snapshot
                self._advice_source_key = source_key
                status.update(f"AI recommendation: {MATERIALIZATIONS[advice.materialization]}. {CHECKS[advice.check]}.")
                self.query_one("#dbt-setup-use-advice", Button).disabled = False

        self._advice_worker = self.run_worker(request, name="dbt setup guidance", exit_on_error=False)

    @on(Button.Pressed, "#dbt-setup-use-advice")
    def _use_advice(self) -> None:
        if self.stage != 3 or self.advice is None:
            return
        if self._advice_snapshot != self._advice_key():
            self.query_one("#dbt-setup-use-advice", Button).disabled = True
            self.query_one("#dbt-setup-ai-status", Static).update("The provider or source changed. Choose settings below.")
            return
        self.query_one("#dbt-setup-materialization", Select).value = self.advice.materialization
        self.query_one("#dbt-setup-check", Select).value = self.advice.check
        if self._advice_source_key is not None:
            self.session.record_ai_accept(self._advice_source_key, "utility")
            self._advice_source_key = None  # Reapplying the same recommendation is not a new acceptance.

    @on(Button.Pressed, "#dbt-setup-back")
    def _back(self) -> None:
        if self.stage > 1 and self._written_home is None and not self._creating:
            self._cancel_advice()
            self._show_step(self.stage - 1)

    def _current_home(self, source_key: str) -> str:
        return self.session.workspace["source_workspaces"].get(source_key, {}).get("dbt_project_dir", "")

    def _project_link(self, source: DataSource) -> _ProjectLink:
        key = self.session.source_key(source.id)
        return _ProjectLink(source, key, self._current_home(key))

    def _create_info(self) -> str:
        if self.example == "sqlite":
            origin = "Copy from checkout" if self._checkout is not None else "Download from GitHub"
            note = f"{origin}: pagila.sqlite3. Open in a separate dbt workspace."
        else:
            note = f"Link project to {self._link.source.display}."
            if self._link.previous_home:
                note += f" This replaces the link to {self._link.previous_home}, not its files."
        return f"{note} No SQL or dbt commands will run."

    def _pagila_input(self, source: DataSource) -> SetupInput:
        table = source.datasets.get(relation_name("public", "film"), {})
        if source.kind != "postgres-live" or not any(col.name == "film_id" for col in table.get("columns", ())):
            raise DbtError("Pagila setup needs public.film with a film_id column. Check the Pagila import and "
                           "refresh the PostgreSQL catalog before continuing.")
        return SetupInput("public", "film", ("film_id",))

    def _plan(self) -> DbtScaffold:
        folder = self._input("directory")
        if self.example == "sqlite":
            return plan_pagila_sqlite(folder)
        if self.example == "postgres":
            return plan_pagila_postgres(folder, self._pagila_input(self._link.source))
        return plan_scaffold(folder, self._input("name"), self.target, self._upstream(),
                             model=self._input("model"), materialization=self._value("materialization"),
                             check=self._value("check"), key=self._value("key"))

    def _check_link(self) -> None:
        link = self._link
        source_id = link.source.id
        if (self.session.sources.get(source_id) is not link.source
                or self.example and self.session.source is not link.source
                or self.example != "sqlite" and not self.session.source_connected(source_id)
                or self.session.source_key(source_id) != link.source_key
                or self._current_home(link.source_key) not in (link.previous_home, self._written_home)):
            raise DbtError("The selected source or project link changed. Reopen setup to select the target.")

    @on(Button.Pressed, "#dbt-setup-create")
    def _create(self) -> None:
        if (not self.example and self.stage != 3) or self._creating or self.ide.refuse_busy("Create dbt project"):
            return
        self._creating = True
        self.query_one("#dbt-setup-actions").disabled = True
        self.query_one("#dbt-setup-questions").disabled = True
        self.run_worker(self._publish(), name="create dbt project")

    async def _publish(self) -> None:
        try:
            self._check_link()
            if self._written_home is None:
                plan = self._plan()
                if self.example == "sqlite":
                    self._message("Copying Pagila from checkout…" if self._checkout else "Downloading Pagila from GitHub…")
                    await asyncio.to_thread(_write_sqlite_project, plan, self._checkout)
                else:
                    write_scaffold(plan)
                self._written_home = str(plan.directory.path)
            if self.ide._closing or not self.is_mounted:
                return
            self._check_link()
            home = self._written_home
            source_id = self.ide.link_new_dbt_project(None if self.example == "sqlite" else self._link.source, home)
            if source_id is None:
                raise DbtError(f"Project files were created in {home}, but the workspace link was not saved. "
                               "Retry Link or open the project manually after fixing workspace storage.")
            self.dismiss((source_id, home))
        except (DbtError, OSError) as exc:
            if self.is_mounted and not self.ide._closing:
                self._creating = False
                self._message(str(exc))
                self.query_one("#dbt-setup-actions").disabled = False
                if self._written_home is None:
                    self.query_one("#dbt-setup-questions").disabled = False
                    field = "directory" if self.example else "model"
                    self.query_one(f"#dbt-setup-{field}", Input).focus()
                else:
                    if not self.example:
                        self.query_one("#dbt-setup-back", Button).disabled = True
                    create = self.query_one("#dbt-setup-create", Button)
                    create.label = "Retry Link"
                    create.focus()
                    self.query_one("#dbt-setup-cancel", Button).label = "Close"

    @on(Input.Submitted, "#dbt-setup-directory")
    def _submit_example_directory(self, event: Input.Submitted) -> None:
        if self.example:
            event.stop()
            self._create()

    @on(Button.Pressed, "#dbt-setup-next")
    def _next(self) -> None:
        try:
            if self.stage == 1:
                setup_name(self._input("name"), "Project name")
                setup_directory(self._input("directory"))
                self.target = self._value("target")
                self.query_one("#dbt-setup-source-help", Static).update(TARGETS[self.target].profile_help)
                self._sources()
                self._show_step(2)
            elif self.stage == 2:
                upstream = self._upstream()
                picker = self.query_one("#dbt-setup-key", Select)
                previous = picker.value
                picker.set_options((Content(name), name) for name in upstream.columns)
                picker.value = previous if previous in upstream.columns else Select.NULL
                self._link = self._project_link(self._selected_source())
                self._cancel_advice()
                self.advice = None
                self._advice_snapshot = None
                self._advice_source_key = None
                self.query_one("#dbt-setup-use-advice", Button).disabled = True
                self.query_one("#dbt-setup-ai-status", Static).update(
                    "Choose models and tests below, or click Get AI recommendations to ask the configured AI provider."
                )
                self._show_step(3)
        except (DbtError, OSError) as exc:
            self._message(str(exc))

    @on(Button.Pressed, "#dbt-setup-cancel")
    def action_cancel(self) -> None:
        if not self._creating:
            self.dismiss(None)

    def on_unmount(self) -> None:
        self._cancel_advice()
