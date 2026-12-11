"""Explicit failure-row reads and key tracing, isolated from query history and AI."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import threading

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Select, Static

from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles
from datapug.dbt_investigation import (
    Capture, LIMIT, MAX_CELL, MAX_COLUMNS, Sample, guarded_query, read_sample, review_summary, verify_inputs, verify_target,
)
from datapug.dbt_profiles import DbtTargetSettings
from datapug.dbt_revalidation import HistoricalRunInspection, read_local_dbt_log
from datapug.dbt_run import DbtNodeResult, DbtRun
from datapug.engine import DataSource, EngineError
from .editing import DraftTextArea
from .query_runner import QueryCompleted, QueryFailed, QueryRunner


class InvestigationScreen(ModalScreen):
    BINDINGS = [Binding("escape", "close", "Close"), Binding("f8", "cancel_read", "Cancel read")]
    DEFAULT_CSS = """
    InvestigationScreen { align: center middle; background: $background 65%; }
    InvestigationScreen #investigation { width: 96; max-width: 98%; height: 92%; border: thick $primary; background: $surface; padding: 0 1; }
    InvestigationScreen Static { height: auto; }
    InvestigationScreen Horizontal { height: auto; }
    InvestigationScreen Button { margin-right: 1; min-width: 0; }
    InvestigationScreen DataTable { height: 6; }
    InvestigationScreen Select { width: 1fr; }
    InvestigationScreen #invest-status { color: $text-warning; }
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

    def compose(self) -> ComposeResult:
        e = self.evidence
        with VerticalScroll(id="investigation"):
            target = self.run_info.target
            yield Static(f"Investigate {self.node.status}: {self.node.unique_id}\n"
                         f"dbt target: {target.profile + '/' + target.name if target else 'unresolved'} | "
                         f"Reported failure metric: {e.failures if e.failures is not None else 'unknown'}", markup=False)
            yield Static("Stored: " + ("table recorded; current contents, not an immutable snapshot" if e.relation else "no verified stored table")
                         + "\nFresh: " + ("compiled test SELECT against current data; thresholds not reapplied" if e.sql else "no matching compiled test SQL"), markup=False)
            with Horizontal():
                yield Button("Stored rows", id="invest-stored", compact=True, disabled=True)
                yield Button("Fresh recheck", id="invest-fresh", compact=True, disabled=True)
                yield Button("Cancel read", id="invest-cancel", compact=True, disabled=True)
            yield Static("No database read requested.", id="invest-status", markup=False)
            yield DataTable(id="invest-rows", cursor_type="cell")
            yield Static("Failing key: none selected", id="invest-key", markup=False)
            yield Static("Trace into compiled dependency and stage" if e.models else
                         "Trace unavailable: no matching compiled dependency in this invocation. A model Build can supply one.", markup=False)
            with Horizontal():
                yield Select([(m.resource, i) for i, m in enumerate(e.models)], prompt="Model", id="invest-model",
                             value=0 if e.models else Select.NULL, disabled=not e.models)
                yield Select([("Model output", "output")], value="output", allow_blank=False, id="invest-stage")
            yield Input(placeholder="Model grain column (one identifier)", id="invest-column", max_length=63)
            with Horizontal():
                yield Button("Capture before", id="invest-before", compact=True, disabled=True)
                yield Button("Capture after", id="invest-after", compact=True, disabled=True)
            yield Static("No captures.", id="invest-captures", markup=False)
            yield DataTable(id="invest-trace", cursor_type="row")
            with Horizontal():
                yield Button("Copy summary", id="invest-copy", compact=True)
                yield Button("Explain / regression", id="invest-regression", compact=True,
                             tooltip="Review test metadata and a synthetic fixture; no row values are attached")
                yield Button("Close", id="invest-close", compact=True)

    def _is_current(self) -> bool:
        try:
            app = self.app
            if getattr(app, "_thread_id", None) not in (None, threading.get_ident()):
                return bool(app.call_from_thread(self.current))
        except Exception:
            pass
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

    def _status(self, message: str) -> None:
        self.query_one("#invest-status", Static).update(message)

    def _model(self):
        index = self.query_one("#invest-model", Select).value
        return self.evidence.models[index] if type(index) is int and 0 <= index < len(self.evidence.models) else None

    def _buttons(self) -> None:
        blocked = self._busy or bool(self._unavailable)
        self.query_one("#invest-stored", Button).disabled = blocked or not self.evidence.relation
        self.query_one("#invest-fresh", Button).disabled = blocked or not self.evidence.sql or bool(self._fresh_reason)
        self.query_one("#invest-cancel", Button).disabled = not self._busy
        trace = not blocked and self._model() is not None and self.key_cell is not None
        self.query_one("#invest-before", Button).disabled = not trace
        self.query_one("#invest-after", Button).disabled = not trace or self.before is None
        for control in ("#invest-model", "#invest-stage", "#invest-column"):
            self.query_one(control).disabled = self._busy or not self.evidence.models

    @on(Select.Changed, "#invest-model")
    def _model_changed(self) -> None:
        names = ()
        if model := self._model():
            try:
                _, names = guarded_query(model.sql)
            except DbtError as exc:
                self._status("Model trace unavailable: " + str(exc))
        stage = self.query_one("#invest-stage", Select)
        stage.set_options([("Model output", "output"), *(("CTE: " + n, "cte:" + n) for n in names)])
        stage.value = "output"
        self._buttons()

    @staticmethod
    def _grid(grid: DataTable, sample: Sample) -> None:
        grid.clear(columns=True)
        grid.add_columns(*(Text(c[:MAX_CELL]) for c in sample.columns))
        for row in sample.rows:
            grid.add_row(*(Text("NULL", style="dim") if v is None else Text(str(v)[:MAX_CELL]) for v in row))

    @on(DataTable.CellSelected, "#invest-rows")
    def _choose_key(self, event: DataTable.CellSelected) -> None:
        if self._busy or self.sample is None:
            return
        row, column = event.coordinate
        if self.key_cell != (row, column):
            self.before = self.after = None
            self.query_one("#invest-trace", DataTable).clear(columns=True)
            self.query_one("#invest-captures", Static).update("No captures for this key.")
        name = self.sample.columns[column]
        self.key_cell = row, column
        self.query_one("#invest-key", Static).update(f"Failing key: {name} (sample row {row + 1})")
        self.query_one("#invest-column", Input).value = name
        self._buttons()

    @on(Button.Pressed, "#invest-stored, #invest-fresh, #invest-before, #invest-after")
    async def _read(self, event: Button.Pressed) -> None:
        if self._busy or self._unavailable:
            return
        button_id = event.button.id
        if button_id is None:
            return
        action = button_id.removeprefix("invest-")
        trace = action in {"before", "after"}
        model = self._model() if trace else None
        stage = self.query_one("#invest-stage", Select).value
        cte = stage.removeprefix("cte:") if isinstance(stage, str) and stage.startswith("cte:") else ""
        column = self.query_one("#invest-column", Input).value
        key = None
        if trace:
            if self.key_cell is None or model is None or self.sample is None:
                return
            row, col = self.key_cell
            key = self.sample.rows[row][col]
        self._busy, self._cancelled = True, False
        self._buttons()
        self._status("Checking target and invocation before read...")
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
                    if self._cancelled or not self.current():
                        self._status("Read cancelled or target changed. No new evidence captured.")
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
            self._status(str(exc) if isinstance(exc, DbtError) else "Cannot start the guarded read. Check connection and project availability.")
            self._buttons()

    def _publish(self, action, sample, model, cte, column, key) -> None:
        if action in {"stored", "fresh"}:
            self.origin = "Stored failure table (current contents)" if action == "stored" else "Fresh compiled test recheck"
            self.sample, self.key_cell, self.before, self.after = sample, None, None, None
            self.query_one("#invest-key", Static).update("Select a failure cell as the key (click or Enter).")
            self.query_one("#invest-captures", Static).update("No captures.")
            self.query_one("#invest-trace", DataTable).clear(columns=True)
            grid = self.query_one("#invest-rows", DataTable)
            self._grid(grid, sample)
            grid.focus()
            label = self.origin
        else:
            capture = Capture(model.resource + (" / CTE " + cte if cte else " / output"), column,
                              len(sample.rows), sample.more, key is None)
            if action == "before":
                self.before, self.after = capture, None
            else:
                self.after = capture
            self._grid(self.query_one("#invest-trace", DataTable), sample)
            before = self.before
            lines = ["Before: " + before.describe()] if before is not None else []
            if self.after:
                lines.append("After: " + self.after.describe())
                if before is not None:
                    lines.append("Match-count change: " + ("not exact (capture limit reached)" if before.more or self.after.more
                                 else f"{self.after.count - before.count:+d}"))
            self.query_one("#invest-captures", Static).update("\n".join(lines))
            label = "Fresh key trace: " + capture.stage
        self._status(f"{label}: {sample.count} rows; cap {LIMIT}. "
                     f"Grid shows up to {MAX_COLUMNS} columns and {MAX_CELL} characters per cell."
                     + (" Additional columns withheld." if sample.wide else ""))

    @on(Button.Pressed, "#invest-regression")
    def _regression(self) -> None:
        from .evidence import RegressionScreen
        if not self._busy and self.current():
            self.app.push_screen(RegressionScreen(self.run_info, self.node, self.settings, self.current))

    @on(Button.Pressed, "#invest-copy")
    def _copy(self) -> None:
        key_column = self.sample.columns[self.key_cell[1]] if self.sample and self.key_cell else ""
        self.app.copy_to_clipboard(review_summary(self.run_info, self.node.unique_id, self.evidence, self.origin,
                                                  self.sample, self.before, self.after, key_column=key_column))
        self._status("Review summary copied without SQL, overrides or row values.")

    @on(Button.Pressed, "#invest-cancel")
    def action_cancel_read(self) -> None:
        if self._busy:
            self._cancelled = True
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


class RunRevalidateScreen(ModalScreen):
    """Inspect changes since a historical dbt run, view local dbt.log, and explicitly revalidate investigation."""

    BINDINGS = [Binding("escape", "close", "Close")]
    DEFAULT_CSS = """
    RunRevalidateScreen { align: center middle; background: $background 65%; }
    RunRevalidateScreen #reval-body { width: 98; max-width: 98%; height: 92%; border: thick $primary; background: $surface; padding: 0 1; }
    RunRevalidateScreen Static, RunRevalidateScreen Horizontal { height: auto; }
    RunRevalidateScreen Button { margin-right: 1; min-width: 0; }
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
            InvestigationScreen(run, node, self.source, self.runner, self.current, self.settings, self.timeout)
        )

    @on(Button.Pressed, "#reval-close")
    def action_close(self) -> None:
        self.dismiss(None)
