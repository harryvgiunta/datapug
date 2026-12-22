"""Explicit failure-row reads and key tracing, isolated from query history and AI."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
import re
import threading

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from datapug.cte_selection import rendered_cte_query
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles, file_revision
from datapug_dbt.dbt_investigation import (
    Capture, DisplayOnly, LIMIT, MAX_CELL, MAX_COLUMNS, Sample, TraceModel, guarded_query, read_sample,
    review_summary, verify_inputs, verify_target,
)
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_revalidation import HistoricalRunInspection, read_local_dbt_log
from datapug_dbt.dbt_run import DbtNodeResult, DbtRun
from datapug.engine import DataSource, EngineError
from datapug.sql import SqlError, quote_identifier
from datapug.tui.editing import DraftTextArea
from datapug.tui.query_runner import QueryCompleted, QueryFailed, QueryRunner
from .runs import provider_label


@dataclass(frozen=True, repr=False)
class CapturedEvidence:
    """One bounded, in-memory observation. No connection, plan or execution capability."""
    node_id: str
    summary: str
    sample: Sample
    key_cell: tuple[int, int]
    trace: Sample | None


@dataclass(frozen=True)
class ModelVisit:
    model: TraceModel
    cte: str
    capture: CapturedEvidence

    def source_row(self) -> int | None:
        # Compiled offsets are not source offsets in a template. Never search the file for a name.
        if not self.cte or file_revision(self.model.sql) != self.model.revision:
            return None
        try:
            match = rendered_cte_query(self.model.sql, quote_identifier(self.cte), dialect="postgres")
        except (SqlError, DbtError):
            return None
        return self.model.sql.count("\n", 0, match.declaration[0])


class CapturedEvidenceScreen(ModalScreen):
    BINDINGS = [Binding("escape", "close", "Close")]
    DEFAULT_CSS = """
    CapturedEvidenceScreen { align: center middle; }
    CapturedEvidenceScreen VerticalScroll { width: 96; max-width: 98%; height: 92%; border: thick $primary; background: $surface; padding: 0 1; }
    CapturedEvidenceScreen DataTable { height: 6; }
    CapturedEvidenceScreen Button { width: 100%; }
    CapturedEvidenceScreen #capture-status { color: $text-warning; }
    """

    def __init__(self, capture: CapturedEvidence) -> None:
        super().__init__()
        self.capture = capture

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static('Historical evidence · read only. Edits and current data are not reflected. '
                         'Close → Review fresh build… to verify the saved repair.', id='capture-status')
            yield Static(self.capture.node_id, markup=False)
            yield Static(self.capture.summary, markup=False)
            yield Static(f"Chosen key · sample row {self.capture.key_cell[0] + 1}")
            yield DataTable(id="invest-rows", cursor_type="cell")
            if self.capture.trace is not None:
                yield Static('Latest stage capture')
                yield DataTable(id="invest-trace", cursor_type="row")
            yield Button('Copy summary', id='invest-copy', compact=True)
            yield Button('Close', id='invest-close', compact=True)

    def on_mount(self) -> None:
        grid = self.query_one('#invest-rows', DataTable)
        InvestigationScreen._grid(grid, self.capture.sample)
        row, column = self.capture.key_cell
        grid.move_cursor(row=row, column=column)
        if self.capture.trace is not None:
            InvestigationScreen._grid(self.query_one('#invest-trace', DataTable), self.capture.trace)

    @on(Button.Pressed, '#invest-copy')
    def _copy(self) -> None:
        self.app.copy_to_clipboard('Historical evidence · not rechecked\n' + self.capture.summary)

    @on(Button.Pressed, '#invest-close')
    def action_close(self) -> None:
        self.dismiss(None)


class VerifyRepairScreen(ModalScreen[DbtRun | None]):
    """Preview an exact pair; only the separate approval can start a build."""
    BINDINGS = [Binding('escape', 'close', 'Close')]
    DEFAULT_CSS = '''
    VerifyRepairScreen { align: center middle; background: $background 65%; }
    VerifyRepairScreen VerticalScroll { width: 76; max-width: 100%; height: auto; max-height: 96%; border: thick $primary; background: $surface; padding: 0 1; }
    VerifyRepairScreen #verify-vars { height: 3; }
    VerifyRepairScreen #verify-status { color: $text-warning; }
    VerifyRepairScreen Button { width: 100%; min-width: 0; }
    '''

    def __init__(self, path: str, node_id: str, destination: str, prepare: Callable[[str], DbtRun],
                 guard: Callable[[DbtRun], None], with_password: Callable[[DbtRun], DbtRun]) -> None:
        super().__init__()
        self.path, self.node_id, self.destination = path, node_id, destination
        self.prepare, self.guard, self.with_password = prepare, guard, with_password
        self.reviewed: DbtRun | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(f'Verify saved repair · {self.destination}\nModel: {self.path}\nRequired test: {self.node_id}',
                         markup=False)
            yield Static('Variables · YAML mapping. Re-enter overrides; blank uses project defaults.')
            yield DraftTextArea(id='verify-vars')
            yield Static('Preview runs dbt list only. Build runs project hooks and writes to this target.',
                         id='verify-status', markup=False)
            yield Button('Preview exact scope', id='verify-preview', compact=True, variant='primary')
            yield Button('Build model and run test', id='verify-run', compact=True, disabled=True)
            yield Button('Close', id='verify-close', compact=True)

    @on(Button.Pressed, '#verify-preview')
    def _preview(self) -> None:
        preview = self.query_one('#verify-preview', Button)
        if preview.disabled:
            return
        preview.disabled = True
        field = self.query_one('#verify-vars', DraftTextArea)
        field.disabled = True
        self.query_one('#verify-status', Static).update('Checking saved inputs and listing exact scope…')
        self.run_worker(partial(self._list, field.text), exclusive=True)

    async def _list(self, values: str) -> None:
        try:
            plan = await asyncio.to_thread(self.prepare, values)
            if not self.is_mounted or self.app.screen is not self:
                return
            self.guard(plan)
            execution = self.with_password(plan)
            if not execution.dispatch_guard:
                execution = replace(execution, dispatch_guard=partial(self.guard, plan))
            nodes, total = await execution.list_nodes(complete=True)
            if not self.is_mounted or self.app.screen is not self:
                return
            self.guard(plan)
            if total != 2 or len(nodes) != 2 or set(nodes) != set(plan.selected_ids):
                raise DbtError('Selection did not match exactly the model and required test. No build started.')
        except (DbtError, OSError) as exc:
            if self.is_mounted:
                self.query_one('#verify-status', Static).update(str(exc) if isinstance(exc, DbtError)
                                                              else 'Cannot verify the saved project.')
                self.query_one('#verify-vars').disabled = False
                self.query_one('#verify-preview').disabled = False
            return
        self.reviewed = plan
        overrides = 'entered overrides' if plan.vars_override else 'project defaults'
        self.query_one('#verify-status', Static).update(
            f'Listed only this model and test · revision {plan.source_revision[:12]} · {overrides}.\n'
            'Build writes to this target and runs project hooks. A skip is not a pass.')
        self.query_one('#verify-preview', Button).label = 'Exact scope listed'
        submit = self.query_one('#verify-run', Button)
        submit.variant = 'primary'
        submit.disabled = False

    @on(Button.Pressed, '#verify-run')
    def _approve(self) -> None:
        if self.reviewed is not None and self.app.screen is self:
            try:
                self.guard(self.reviewed)
            except DbtError as exc:
                self.query_one('#verify-status', Static).update(str(exc))
                return
            self.dismiss(self.reviewed)

    @on(Button.Pressed, '#verify-close')
    def action_close(self) -> None:
        self.dismiss(None)


class InvestigationScreen(ModalScreen[ModelVisit | None]):
    BINDINGS = [Binding("escape", "close", "Close"), Binding("f8", "cancel_read", "Cancel read", show=False)]
    DEFAULT_CSS = """
    InvestigationScreen { align: center middle; background: $background 65%; }
    InvestigationScreen #investigation { width: 96; max-width: 100%; height: 100%; max-height: 36; border: thick $primary; background: $surface; padding: 0 1; scrollbar-size-vertical: 1; }
    InvestigationScreen Static, InvestigationScreen Horizontal, InvestigationScreen Vertical { height: auto; }
    InvestigationScreen Button { width: 1fr; padding: 0; min-width: 0; }
    InvestigationScreen Vertical > Button, InvestigationScreen #invest-cancel { width: 100%; }
    InvestigationScreen #invest-footer { dock: bottom; background: $panel; }
    InvestigationScreen #invest-cancel, InvestigationScreen #invest-tools, InvestigationScreen #invest-compare,
    InvestigationScreen #invest-trace, InvestigationScreen #invest-rows, InvestigationScreen #invest-key,
    InvestigationScreen #invest-change, InvestigationScreen #invest-captures, InvestigationScreen #invest-trace-note { display: none; }
    InvestigationScreen DataTable { height: 5; scrollbar-size: 1 1; }
    InvestigationScreen.comparing #invest-rows { height: 3; }
    InvestigationScreen.comparing #invest-test { display: none; }
    InvestigationScreen #invest-grain Static { width: auto; color: $accent; }
    InvestigationScreen #invest-column { width: 1fr; background: $boost; }
    InvestigationScreen #invest-stage { height: auto; max-height: 4; border: none; padding: 0; scrollbar-size-vertical: 1; }
    InvestigationScreen #invest-stage > .option-list--option-highlighted { background: $primary 28%; text-style: bold; }
    InvestigationScreen #invest-status, InvestigationScreen #invest-trace-note { color: $text-warning; }
    InvestigationScreen #invest-captures { background: $boost; text-style: bold; }
    InvestigationScreen .step { color: $accent; text-style: bold; }
    InvestigationScreen #invest-provider, InvestigationScreen #invest-route { color: $text-muted; }
    InvestigationScreen.narrow #invest-stage { max-height: 3; }
    InvestigationScreen.narrow #invest-reads { layout: vertical; }
    InvestigationScreen.narrow #invest-reads Button { width: 100%; }
    """

    def __init__(self, run: DbtRun, node: DbtNodeResult, source: DataSource, runner: QueryRunner,
                 current: Callable[[], bool], settings: DbtTargetSettings, timeout: float) -> None:
        super().__init__()
        assert node.evidence is not None
        self.run_info, self.node, self.evidence = run, node, node.evidence
        self.source, self.connection, self.runner = source, source.con, runner
        self.current, self.settings, self.timeout = current, settings, timeout
        self.sample: Sample | None = None
        self.origin = ""
        self.key_cell: tuple[int, int] | None = None
        self.before: Capture | None = None
        self.after: Capture | None = None
        self._busy = self._dispatched = self._cancelled = False
        self._unavailable = ""
        self._fresh_reason = ""
        self._trace_reason = ""
        self._trace_sample: Sample | None = None
        self._change = True
        self._more = False

    def compose(self) -> ComposeResult:
        e = self.evidence
        target = self.run_info.target
        destination = f"{target.profile}/{target.name}" if target else "unresolved"
        route = e.route
        with VerticalScroll(id="investigation"):
            yield Static(f"{destination} · {self.node.status.upper()} · {e.kind} · "
                         f"Reported metric: {e.failures if e.failures is not None else 'unknown'}", markup=False)
            yield Static(self.node.unique_id, id="invest-test", markup=False)
            if route:
                yield Static(f"PostgreSQL · {route.user}@{route.host}:{route.port} · {route.database}/{route.schema}",
                             id="invest-route", markup=False)
            yield Static("1 / Choose evidence · no database read yet", classes="step", id="invest-origin", markup=False)
            with Vertical(id="invest-choices"):
                yield Static("Stored rows: " + ("current failure table" if e.relation else "no verified failure table")
                             + "\nFresh recheck: " + ("current data; thresholds not reapplied" if e.sql else "no verified SELECT")
                             + f"\nNot a snapshot. Each button reads up to {LIMIT} rows.")
                with Horizontal(id="invest-reads"):
                    yield Button("Stored rows", id="invest-stored", compact=True, disabled=True, variant="primary")
                    yield Button("Fresh recheck", id="invest-fresh", compact=True, disabled=True, variant="primary")
            with Horizontal():
                yield Button("Change evidence…", id="invest-change", compact=True)
            yield DataTable(id="invest-rows", cursor_type="cell")
            yield Static("", id="invest-key", markup=False, classes="step")
            with Vertical(id="invest-compare"):
                yield Select([(Text(m.resource), i) for i, m in enumerate(e.models)], prompt="Model", id="invest-model",
                             value=0 if e.models else Select.NULL, allow_blank=not e.models, compact=True)
                with Horizontal(id="invest-grain"):
                    yield Static("Grain column: ")
                    yield Input(placeholder="Model column", id="invest-column", max_length=63, compact=True,
                                tooltip="Confirm the model column if the test renamed the key.")
                yield Static("Choose stage · selection does not read")
                yield OptionList(id="invest-stage", compact=True, markup=False)
                yield Static("", id="invest-trace-note", markup=False)
                with Horizontal():
                    yield Button("Read before", id="invest-before", compact=True, disabled=True)
                    yield Button("Read after", id="invest-after", compact=True, disabled=True)
                yield Static("", id="invest-captures", markup=False)
                yield Button("3 / Open model", id="invest-open", compact=True,
                             tooltip="Open verified source. Alt+3 → Return to evidence. No database read.")
            with Vertical(id="invest-tools"):
                yield Static("Latest stage rows", id="invest-trace-label")
                yield DataTable(id="invest-trace", cursor_type="row")
                yield Static(f"Grid limits: {LIMIT} rows · {MAX_COLUMNS} columns · {MAX_CELL} characters per cell.")
                yield Static("AI provider: " + provider_label(self.app), id="invest-provider", markup=False)
                yield Button("Explain / regression", id="invest-regression", compact=True,
                             tooltip="Review test metadata and a synthetic fixture first. No row values are attached.")
            with Vertical(id="invest-footer"):
                yield Static("Checking local files and route…", id="invest-status", markup=False)
                yield Button("Cancel read · F8", id="invest-cancel", compact=True, variant="warning")
                with Horizontal():
                    yield Button("Copy summary", id="invest-copy", compact=True)
                    yield Button("More…", id="invest-more", compact=True)
                    yield Button("Close", id="invest-close", compact=True)

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 44, 'narrow')
        self.query_one('#invest-copy', Button).label = 'Copy' if event.size.width < 44 else 'Copy summary'
        self._open_label()

    def _is_current(self) -> bool:
        try:
            app = self.app
            if getattr(app, "_thread_id", None) not in (None, threading.get_ident()):
                return bool(app.call_from_thread(self.current))
        except RuntimeError:
            return False
        return bool(self.current())

    def _local_guard(self, model=None) -> None:
        if not self._is_current():
            raise DbtError("Workspace or target changed. Reopen the report.")
        run = self.run_info
        verify_inputs(run, self.evidence, model)
        verify_target(run, self.evidence, self.source, self.connection)
        if self.settings.resolve(run.root, DbtFiles(run.root).config) != run.target:
            raise DbtError("The workspace dbt target differs from the report. Run the test on the selected target.")

    async def on_mount(self) -> None:
        try:
            await asyncio.to_thread(self._local_guard)
            self._status("PostgreSQL route matches · choose an explicit read.")
        except (DbtError, OSError) as exc:
            self._unavailable = str(exc) if isinstance(exc, DbtError) else "Cannot verify local project files."
            self._status(self._unavailable)
        if self.evidence.sql:
            try:
                await asyncio.to_thread(guarded_query, self.evidence.sql)
            except DbtError as exc:
                self._fresh_reason = str(exc)
                if not self._unavailable:
                    self._status("Fresh recheck unavailable: " + self._fresh_reason)
        self._buttons()

    @on(Button.Pressed, "#invest-more")
    def _toggle_tools(self) -> None:
        self._more = not self._more
        tools = self.query_one("#invest-tools")
        tools.display = self._more
        self.query_one("#invest-more", Button).label = "Less" if self._more else "More…"
        if self._more:
            self.call_after_refresh(tools.scroll_visible, animate=False)

    @on(Button.Pressed, "#invest-change")
    def _change_evidence(self) -> None:
        if not self._busy:
            self._change = not self._change
            self._buttons()
            self.query_one("#investigation", VerticalScroll).scroll_home(animate=False)

    def _status(self, message: str) -> None:
        self.query_one("#invest-status", Static).update(self._unavailable or message)

    def _model(self):
        index = self.query_one("#invest-model", Select).value
        return self.evidence.models[index] if type(index) is int and 0 <= index < len(self.evidence.models) else None

    def _buttons(self) -> None:
        blocked = self._busy or bool(self._unavailable)
        historical = self.sample is not None and bool(self._unavailable)
        if historical:
            self._change = False
            self.query_one("#invest-origin", Static).update(f"Historical evidence · {self.origin} · read only")
        for name in ("stored", "fresh"):
            available = bool(self.evidence.relation if name == "stored" else self.evidence.sql and not self._fresh_reason)
            self.query_one(f"#invest-{name}", Button).disabled = blocked or not self._change or not available
        self.query_one("#invest-choices").display = self._change
        change = self.query_one("#invest-change", Button)
        change.display = self.sample is not None and not historical
        change.disabled = blocked
        change.label = "Keep evidence" if self._change else "Change evidence…"
        cancel = self.query_one("#invest-cancel", Button)
        cancel.display = self._busy
        cancel.disabled = self._cancelled
        self.query_one("#invest-regression").disabled = self._busy or historical
        self.query_one("#invest-copy").disabled = self._busy
        self.query_one("#invest-rows").display = self.sample is not None and bool(self.sample.rows)
        self.query_one("#invest-key").display = self.sample is not None
        comparing = self.key_cell is not None and bool(self.evidence.models)
        self.set_class(comparing, "comparing")
        self.query_one("#invest-compare").display = comparing and not self._change
        self.query_one("#invest-trace").display = self._trace_sample is not None
        self.query_one("#invest-trace-label").display = self._trace_sample is not None
        self.query_one("#invest-captures").display = self.before is not None
        open_model = self.query_one("#invest-open", Button)
        open_model.disabled = blocked or not comparing or self._model() is None
        open_model.variant = "primary" if self.after else "default"
        column = self.query_one("#invest-column", Input).value
        invalid = not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]{0,62}", column)
        reason = self._trace_reason or ("Enter a single supported column name." if invalid else "")
        note = self.query_one("#invest-trace-note", Static)
        note.display = bool(reason)
        note.update(reason)
        trace = comparing and not self._change and not blocked and not reason and self._stage() is not None
        before = self.query_one("#invest-before", Button)
        after = self.query_one("#invest-after", Button)
        before.disabled = not trace
        after.disabled = not trace or self.before is None or self.before.column != column
        before.variant = "primary" if not self.before else "default"
        after.variant = "primary" if self.before and not self.after else "default"
        for control in ("#invest-model", "#invest-stage", "#invest-column"):
            self.query_one(control).disabled = blocked or not comparing

    @on(OptionList.OptionHighlighted, "#invest-stage")
    def _open_label(self) -> None:
        stage = self._stage()
        label = "3 / Open model" + (f" · {stage}" if stage else "")
        button = self.query_one("#invest-open", Button)
        button.label = label if len(label) <= self.size.width - 6 else "3 / Open model"

    def _stage(self) -> str | None:
        option = self.query_one("#invest-stage", OptionList).highlighted_option
        if option is None or not option.id:
            return None
        return "" if option.id == "output" else option.id.removeprefix("cte:")

    @on(Select.Changed, "#invest-model")
    def _model_changed(self) -> None:
        self._reset_trace()
        stages = self.query_one("#invest-stage", OptionList)
        stages.clear_options()
        self._trace_reason = ""
        if self.key_cell is not None and (model := self._model()):
            try:
                _, names = guarded_query(model.sql)
            except DbtError as exc:
                self._trace_reason = "Model trace unavailable: " + str(exc)
            else:
                stages.add_options(Option(name + " · Not read", id="cte:" + name) for name in names)
                stages.add_option(Option("Model output · Not read", id="output"))
                stages.highlighted = 0
        self._buttons()

    def _reset_trace(self) -> None:
        if self.before and not self._unavailable:
            self._status("Comparison cleared. Choose a stage and read before for this key and grain.")
        self.before = self.after = self._trace_sample = None
        self.query_one("#invest-trace", DataTable).clear(columns=True)
        self.query_one("#invest-captures", Static).update("")

    @on(Input.Changed, "#invest-column")
    def _grain_changed(self) -> None:
        if self.before and self.before.column != self.query_one("#invest-column", Input).value:
            self._reset_trace()
            self._stage_counts()
        self._buttons()

    @on(Input.Submitted, "#invest-column")
    def _confirm_grain(self, event: Input.Submitted) -> None:
        event.stop()
        if not self.query_one("#invest-before", Button).disabled:
            self.query_one("#invest-stage").focus()

    def _stage_counts(self) -> None:
        model = self._model()
        if model is None:
            return
        listing = self.query_one("#invest-stage", OptionList)
        for option in listing.options:
            if not option.id:
                continue
            output = option.id == "output"
            name = "Model output" if output else option.id.removeprefix("cte:")
            stage = model.resource + (" / output" if output else " / CTE " + name)
            readings = []
            for label, capture in (("Before", self.before), ("After", self.after)):
                if capture and capture.stage == stage:
                    count = f"{capture.count}{'+' if capture.more else ''}"
                    readings.append(f"{label}: {count} {'match' if count == '1' else 'matches'}")
            listing.replace_option_prompt(option.id, name + " · " + (" · ".join(readings) or "Not read"))

    @staticmethod
    def _grid(grid: DataTable, sample: Sample) -> None:
        grid.clear(columns=True)
        grid.add_columns(*(Text(c[:MAX_CELL]) for c in sample.columns))
        for row in sample.rows:
            grid.add_row(*(Text("NULL", style="dim") if v is None else Text(str(v)[:MAX_CELL]) for v in row))

    @on(DataTable.CellSelected, "#invest-rows")
    def _choose_key(self, event: DataTable.CellSelected) -> None:
        if self._busy or self._unavailable or self._change or self.sample is None:
            return
        row, column = event.coordinate
        if self.key_cell == (row, column):
            return
        name = self.sample.columns[column]
        value = self.sample.rows[row][column]
        had_key = self.key_cell is not None
        self.key_cell = None if isinstance(value, DisplayOnly) else (row, column)
        note = f"2 / Matches for {name} · row {row + 1}"
        if self.key_cell is None:
            note += " · display only; choose another cell."
        elif not self.evidence.models:
            note += " · no verified compiled model in this invocation. Try a model build."
        self.query_one("#invest-key", Static).update(note)
        self.query_one("#invest-column", Input).value = name if len(name) <= 63 else ""
        if had_key and self.key_cell is not None:
            # The stage belongs to the model; only its readings belong to the old key.
            self._reset_trace()
            self._stage_counts()
            self._buttons()
        else:
            self._model_changed()
        if self.key_cell and self.evidence.models:
            self.query_one("#invest-column").focus()
            self._status("Confirm the model grain if the test renamed the column.")

    @on(Button.Pressed, "#invest-stored, #invest-fresh, #invest-before, #invest-after")
    async def _read(self, event: Button.Pressed) -> None:
        if self._busy or self._unavailable or event.button.disabled or self.app.screen is not self:
            return
        button_id = event.button.id
        if button_id is None:
            return
        action = button_id.removeprefix("invest-")
        trace = action in {"before", "after"}
        model = self._model() if trace else None
        cte = self._stage() if trace else ""
        column = self.query_one("#invest-column", Input).value
        key = None
        if trace and self._change or not trace and not self._change:
            return
        if trace:
            if self.key_cell is None or model is None or self.sample is None or cte is None:
                return
            if action == "after" and (self.before is None or column != self.before.column):
                return
            row, col = self.key_cell
            key = self.sample.rows[row][col]
        self._busy, self._cancelled = True, False
        self._buttons()
        self._status("Checking target and invocation before read...")
        self.run_worker(partial(self._dispatch, action, model, cte, column, key), name="Check investigation read")

    async def _dispatch(self, action, model, cte, column, key) -> None:
        trace = model is not None
        try:
            await asyncio.to_thread(self._local_guard, model)
            if self._cancelled or not self.is_mounted or self.app.screen is not self or not self.current():
                raise DbtError("Read cancelled before dispatch.")
            def work(source, stop):
                try:
                    self._local_guard(model)
                    result = read_sample(self.run_info, self.evidence, source, self.connection, stop,
                                         "trace" if trace else action, model=model, cte=cte, column=column,
                                         key=key, timeout=self.timeout)
                    self._local_guard(model)
                    return result
                except DbtError as exc:
                    raise EngineError(str(exc)) from None
            def done(result):
                self._dispatched = self._busy = False
                if not self.is_mounted or self.app.screen is not self:
                    return
                try:
                    if not self.current():
                        self._unavailable = "Workspace or connection changed. Reopen the report."
                        self._status(self._unavailable)
                    elif self._cancelled:
                        self._status("Read cancelled. No new evidence captured.")
                    elif isinstance(result, QueryCompleted):
                        self._publish(action, result.value, model, cte, column, key)
                    elif isinstance(result, QueryFailed):
                        self._status(result.message + " No new evidence captured.")
                    else:
                        self._status("Source disconnected or read cancelled. No new evidence captured.")
                finally:
                    self._buttons()
            self.runner.start(self.source, "Test investigation", work, done)
            self._dispatched = True
            self._status("Guarded read running...")
        except (DbtError, OSError, RuntimeError) as exc:
            self._busy = False
            if isinstance(exc, (DbtError, OSError)) and not self._cancelled:
                self._unavailable = str(exc) if isinstance(exc, DbtError) else "Cannot verify local project files."
            self._status(self._unavailable or ("Read cancelled." if self._cancelled else "Cannot start the guarded read. Check the connection."))
            self._buttons()

    def _publish(self, action, sample, model, cte, column, key) -> None:
        if action in {"stored", "fresh"}:
            self.origin = ("Stored failure table · current contents" if action == "stored" else
                           "Fresh recheck · current data · thresholds not reapplied")
            self.sample, self.key_cell = sample, None
            self._change = False
            self._reset_trace()
            self.query_one("#invest-origin", Static).update(f"1 / {self.origin} · {sample.count} {'row' if sample.count == '1' else 'rows'}")
            self.query_one("#invest-key", Static).update("Choose a key cell · click or Enter" if sample.rows else
                                                       "No rows returned. This does not establish a passing test.")
            grid = self.query_one("#invest-rows", DataTable)
            self._grid(grid, sample)
            self._buttons()
            if sample.rows:
                grid.focus()
            else:
                self.query_one("#invest-change").focus()
            self._status(f"Cap {LIMIT} rows · {MAX_COLUMNS} columns · {MAX_CELL} characters per cell."
                         + (" Additional columns withheld." if sample.wide else ""))
            self.query_one("#investigation", VerticalScroll).scroll_home(animate=False)
        else:
            capture = Capture(model.resource + (" / CTE " + cte if cte else " / output"), column,
                              len(sample.rows), sample.more, key is None)
            if action == "before":
                self.before, self.after = capture, None
            else:
                self.after = capture
            self._trace_sample = sample
            self._stage_counts()
            self._grid(self.query_one("#invest-trace", DataTable), sample)
            self.query_one("#invest-trace-label", Static).update("Latest stage rows · " + capture.stage)
            before = self.before
            assert before is not None
            counts = f"Before: {before.count}{'+' if before.more else ''} · After: "
            if self.after:
                counts += f"{self.after.count}{'+' if self.after.more else ''}"
                if before.more or self.after.more:
                    counts += " · change not exact (cap)"
                else:
                    delta = self.after.count - before.count
                    counts += f" · {delta:+d} {'match' if abs(delta) == 1 else 'matches'}"
                note = "Independent reads · not proof of cause."
            else:
                counts += "Not read"
                note = "Choose another stage, then Read after."
            self.query_one("#invest-captures", Static).update(counts)
            self._status(note + (" Additional columns withheld." if sample.wide else ""))
            self.call_after_refresh(self.query_one("#invest-open").scroll_visible, animate=False)

    @on(Button.Pressed, "#invest-regression")
    def _regression(self) -> None:
        from .evidence import RegressionScreen
        if not self._busy and not (self.sample and self._unavailable) and self.current():
            self.app.push_screen(RegressionScreen(self.run_info, self.node, self.settings, self.current))

    def _summary(self) -> str:
        key_column = self.sample.columns[self.key_cell[1]] if self.sample and self.key_cell else ""
        return review_summary(self.run_info, self.node.unique_id, self.evidence, self.origin,
                              self.sample, self.before, self.after, key_column=key_column)

    @on(Button.Pressed, "#invest-open")
    def _open_model(self) -> None:
        model = self._model()
        if self._busy or self._change or self._unavailable or model is None or self.key_cell is None or self.sample is None:
            return
        try:
            self._local_guard(model)
        except (DbtError, OSError):
            self._unavailable = "Historical evidence · model, artifacts or route changed. Review a new build."
            self._status(self._unavailable)
            self._buttons()
            return
        capture = CapturedEvidence(self.node.unique_id, self._summary(), self.sample, self.key_cell, self._trace_sample)
        self.dismiss(ModelVisit(model, self._stage() or "", capture))

    @on(Button.Pressed, "#invest-copy")
    def _copy(self) -> None:
        prefix = "Historical evidence · not rechecked\n" if self.sample and self._unavailable else ""
        self.app.copy_to_clipboard(prefix + self._summary())
        self.notify("Summary copied without SQL, overrides or row values.")

    @on(Button.Pressed, "#invest-cancel")
    def action_cancel_read(self) -> None:
        if self._busy:
            self._cancelled = True
            self.query_one("#invest-cancel", Button).disabled = True
            if self._dispatched:
                self.runner.cancel()
            self._status("Cancelling read...")

    @on(Button.Pressed, "#invest-close")
    def action_close(self) -> None:
        self.action_cancel_read()
        self.dismiss(None)

    def on_unmount(self) -> None:
        self._cancelled = True
        if self._dispatched:
            self.runner.cancel()


class RunRevalidateScreen(ModalScreen[ModelVisit | None]):
    """Inspect changes since a historical dbt run, view local dbt.log, and explicitly revalidate investigation."""

    BINDINGS = [Binding("escape", "close", "Close")]
    DEFAULT_CSS = """
    RunRevalidateScreen { align: center middle; background: $background 65%; }
    RunRevalidateScreen #reval-body { width: 98; max-width: 98%; height: 92%; border: thick $primary; background: $surface; padding: 0 1; }
    RunRevalidateScreen Static, RunRevalidateScreen Horizontal { height: auto; }
    RunRevalidateScreen Button { margin-right: 1; min-width: 0; }
    RunRevalidateScreen.narrow Horizontal { layout: vertical; }
    RunRevalidateScreen.narrow Horizontal Button { width: 100%; margin: 0; }
    RunRevalidateScreen #reval-status { color: $text-warning; }
    RunRevalidateScreen #reval-log-text { height: 14; display: none; margin-top: 1; }
    """

    def __init__(
        self,
        inspection: HistoricalRunInspection,
        *,
        requested_node_id: str,
        source: DataSource,
        runner: QueryRunner,
        current: Callable[[], bool],
        settings: DbtTargetSettings,
        timeout: float,
    ) -> None:
        super().__init__()
        self.inspection = inspection
        self._requested_node_id = requested_node_id
        self._node_id = inspection.preferred_node_id(requested_node_id)
        self.source, self.runner, self.current = source, runner, current
        self.settings, self.timeout = settings, timeout
        self._log_loaded = False

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 76, 'narrow')

    def compose(self) -> ComposeResult:
        insp = self.inspection
        rec = insp.record
        inv_short = rec.invocation_id or "not recorded"
        art_label = rec.artifact_dir or (str(insp.artifact_dir.name) if insp.artifact_dir else "not found")
        log_label = str(insp.log_file) if insp.log_file is not None else "no local dbt.log found"

        file_lines = [f"  • {path}: {state}" for path, state in insp.file_changes[:40]]
        if len(insp.file_changes) > 40:
            file_lines.append(f"  … and {len(insp.file_changes) - 40} more file(s)")
        changes_text = (
            "Files recorded in this run:\n" + "\n".join(file_lines)
            if file_lines
            else "Files recorded in this run: none"
        )
        can_investigate = bool(insp.revalidated_run is not None and self._node_id in insp.revalidated_evidence)
        if not can_investigate and self._requested_node_id.startswith(("test.", "unit_test.")) and insp.revalidated_evidence:
            status_note = (
                f"Selected test {self._requested_node_id} cannot be revalidated (missing or modified since run); "
                "refusing to substitute another test."
            )
        elif can_investigate:
            status_note = (
                f"Offline inspection only — no queries run. Ready to investigate {self._node_id}."
            )
        else:
            status_note = "Offline inspection only — no database queries or dbt commands have been run."

        with VerticalScroll(id="reval-body"):
            yield Static(
                f"Run Context & Revalidation · {rec.label} ({rec.status})\n"
                f"Recorded target: {rec.target or 'unknown'} | Invocation: {inv_short}\n"
                f"Artifacts: {art_label} | Local log: {log_label}",
                id="reval-header",
                markup=False,
            )
            yield Static(f"\nArtifact verification:\n  {insp.artifact_status}", id="reval-artifacts", markup=False)
            yield Static(f"\nTarget & native connection:\n  {insp.route_status}", id="reval-route", markup=False)
            yield Static(f"\n{changes_text}", id="reval-files", markup=False)
            with Horizontal():
                yield Button(
                    "Revalidate & Investigate Test…",
                    id="reval-investigate",
                    variant="primary",
                    compact=True,
                    disabled=not can_investigate,
                )
                yield Button(
                    "View local dbt.log",
                    id="reval-log",
                    compact=True,
                    disabled=insp.log_file is None,
                )
                yield Button("Close", id="reval-close", compact=True)
            yield Static(
                status_note,
                id="reval-status",
                markup=False,
            )
            yield DraftTextArea("", read_only=True, soft_wrap=False, id="reval-log-text")

    @on(Button.Pressed, "#reval-log")
    def _toggle_log(self) -> None:
        log_box = self.query_one("#reval-log-text", DraftTextArea)
        if log_box.display:
            log_box.display = False
            self.query_one("#reval-log", Button).label = "View local dbt.log"
            return
        if self.inspection.log_file is None:
            return
        if not self._log_loaded:
            try:
                text = read_local_dbt_log(self.inspection.log_file)
            except DbtError as exc:
                self.query_one("#reval-status", Static).update(str(exc))
                return
            log_box.load_text(text or "(dbt.log is empty)")
            self._log_loaded = True
        log_box.display = True
        self.query_one("#reval-log", Button).label = "Hide local dbt.log"
        self.query_one("#reval-status", Static).update(f"Loaded local log tail from {self.inspection.log_file.name}.")

    @on(Button.Pressed, "#reval-investigate")
    def _open_investigation(self) -> None:
        run = self.inspection.revalidated_run
        node = self.inspection.revalidated_evidence.get(self._node_id)
        if run is None or node is None or node.evidence is None:
            return
        if not self.current():
            self.query_one("#reval-status", Static).update("Workspace or target changed. Close and inspect again.")
            return
        self.app.push_screen(
            InvestigationScreen(run, node, self.source, self.runner, self.current, self.settings, self.timeout),
            self._return_from_investigation,
        )

    def _return_from_investigation(self, visit: ModelVisit | None) -> None:
        if visit is not None:
            self.dismiss(visit)

    @on(Button.Pressed, "#reval-close")
    def action_close(self) -> None:
        self.dismiss(None)
