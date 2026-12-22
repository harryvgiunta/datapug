"""Own dbt processes independently of the sidebar; stored history is never executable."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import re
from time import time
from typing import TYPE_CHECKING
from uuid import uuid4

from datapug_dbt.dbt_run_status import RunFailureItem, RunFixRequest, is_failed_node_status
from datapug.command_runner import CommandResult, CommandRunnerError, CommandSpec, FingerprintDiff, run_command_streaming
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles, file_revision
from datapug_dbt.dbt_investigation import guarded_query, verify_inputs, verify_target
from datapug_dbt.dbt_profiles import DbtTarget, postgres_route, route_fingerprint, verify_postgres_route
from datapug_dbt.dbt_run import (
    DBT_STARTUP_MESSAGES,
    DbtNodeResult,
    DbtNodeUpdate,
    DbtRun,
    DbtRunResult,
    prepare_dbt_run,
    read_run_artifact_details,
)
from datapug_dbt.run_history import MAX_NODES, MAX_RECORDS, RunHistory, RunNode, RunRecord

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp
    from .dbt_investigation import CapturedEvidence, ModelVisit


@dataclass
class _Actions:
    plan: DbtRun | None
    current: Callable[[], bool]
    rerun: Callable[[], None] | None
    evidence: dict[str, DbtNodeResult]
    nodes: dict[str, DbtNodeResult] = field(default_factory=dict)
    error_detail: str = ""


@dataclass(frozen=True, repr=False)
class _Held:
    """No execution plan, SQL, variables, credentials or connection survives the visit."""
    record: RunRecord
    capture: CapturedEvidence
    model_id: str
    model_path: str
    test_path: str
    test_revision: str

    def passed(self, plan: DbtRun, result: DbtRunResult) -> bool:
        nodes = {n.unique_id: n for n in result.nodes}
        model = nodes.get(self.model_id)
        test = nodes.get(self.capture.node_id)
        return bool(plan.verb == 'build' and plan.model_inputs == ((self.model_path, plan.source_revision),)
                    and plan.selected_ids == (self.model_id, self.capture.node_id)
                    and not result.exit_code and result.artifact_revision and result.invocation_id
                    and result.invocation_id != self.record.invocation_id and result.invocation_route and plan.target
                    and route_fingerprint(plan.target, result.invocation_route) == self.record.route_digest
                    and len(result.nodes) == 2 and model and test and model.status == 'success' and test.status == 'pass'
                    and model.path == self.model_path and model.source_revision == plan.source_revision
                    and test.path == self.test_path and test.source_revision == self.test_revision)


class WorkspaceRuns:
    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self.store = RunHistory(ide.session.storage_path.parent)
        self._scope: tuple[str, str] | None = None
        self._records: list[RunRecord] = []
        self._unsaved: dict[str, RunRecord] = {}
        self._actions: dict[str, _Actions] = {}
        self._active: RunRecord | None = None
        self._task: asyncio.Task | None = None
        self._started = self._cancelling = False
        self._generation = 0
        self._capture: _Held | None = None

    def _context(self) -> tuple[str, str]:
        s = self.ide.session
        return self.ide._workspace_key, s.dbt_project_dir if s.dbt_enabled else ""

    @property
    def available(self) -> bool:
        return bool(self._context()[1])

    @property
    def busy(self) -> bool:
        return self._active is not None

    def can_cancel(self, run_id: str | None = None) -> bool:
        active = self._active
        return bool(active and self._here(active) and active.status == "running" and not self._cancelling
                    and (run_id is None or active.id == run_id))

    @property
    def records(self) -> list[RunRecord]:
        return self._records if self._scope == self._context() else []

    def _here(self, record: RunRecord) -> bool:
        return not self.ide._closing and (record.workspace, record.project) == self._scope == self._context()

    def sync(self) -> None:
        scope = self._context()
        if self._scope == scope:
            return
        self._scope = scope
        self._capture = None
        self._generation += 1
        generation = self._generation
        recent = [r for r in self._unsaved.values() if (r.workspace, r.project) == scope]
        if self._active and self._active.id not in self._unsaved and (self._active.workspace, self._active.project) == scope:
            recent.append(self._active)
        self._records = sorted(recent, key=lambda r: r.started, reverse=True)
        self.ide.runs_panel.close_config()
        self.ide.runs_panel.show_runs(self._records)
        self.ide.refresh_model_badges()
        if not scope[1]:
            return

        async def load() -> None:
            try:
                saved = await asyncio.to_thread(self.store.load, *scope)
            except ValueError:
                if generation == self._generation and not self.ide._closing:
                    self.ide._set_status("Run history could not be read; the original file was kept.")
                return
            if generation != self._generation or scope != self._context() or self.ide._closing:
                return
            present = {r.id for r in self._records}
            self._records.extend(r for r in saved if r.id not in present)
            self._records.sort(key=lambda r: r.started, reverse=True)
            del self._records[MAX_RECORDS:]
            self.ide.runs_panel.show_runs(self._records)
            self.ide.refresh_model_badges()

        self.ide.run_worker(load, name="Load run history", group="run-history", exclusive=True, exit_on_error=False)

    def target_changed(self) -> None:
        if self._scope == self._context():
            self.ide.runs_panel.close_config()
            self.ide.runs_panel.show_runs(self._records)

    def start(self, prepare: Callable[[str], DbtRun], *, label: str, vars_override: str,
              file_guard: Callable[[], bool] | None, expected: DbtRun | None, once: DbtTarget | None = None,
              verification: _Held | None = None) -> str | None:
        app = self.ide
        app.show_runs()
        if self.busy:
            app._set_status("A dbt run is already in progress.")
            return
        scope = self._context()
        if not scope[1]:
            return
        app.runs_panel.close_config()
        source, workspace_target = app.session.source, app._destination_target
        destination_resolved = app._destination_resolved
        target = once or workspace_target
        settings = app.session.dbt_target_settings(scope[1]), app.session.dbt_runtime_path
        destination = f"{target.profile} / {target.name}" if target else ""
        record = RunRecord(uuid4().hex, *scope, label, destination, time())
        self._records.insert(0, record)
        self._active = record
        app._sync_run_enabled()
        self._started = self._cancelling = False
        app.runs_panel.show_runs(self._records, select=record.id)
        receipt = app.dreams.capture()

        def current() -> bool:
            return (not app._closing and scope == self._context() and source is app.session.source
                    and ((once is not None and not destination_resolved)
                         or workspace_target == app._destination_target)
                    and settings == (app.session.dbt_target_settings(scope[1]), app.session.dbt_runtime_path))

        def message(text: str) -> None:
            if record.add_message(text) and self._here(record):
                app.runs_panel.progress(record, message=text)

        def node_update(update: DbtNodeUpdate) -> None:
            old = record.nodes.get(update.unique_id)
            if old is None and len(record.nodes) >= MAX_NODES:
                message("Node display limit reached; additional nodes are not shown.")
                return
            if update.rows_affected is not None and (old is None or old.rows_affected is None):
                record.reported_rows = (record.reported_rows or 0) + update.rows_affected
            node = RunNode(update.unique_id, update.status, rows_affected=update.rows_affected,
                           execution_time=update.execution_time)
            record.nodes[node.unique_id] = node
            if self._here(record):
                app.runs_panel.progress(record, node=node)

        async def execute() -> None:
            self._started = True
            try:
                if self._cancelling:
                    raise asyncio.CancelledError
                plan = await asyncio.to_thread(prepare, vars_override)
                if not current() or str(plan.root) != scope[1] or plan.target != target:
                    raise DbtError("The dbt workspace or target changed; nothing was executed.")
                if (expected is not None and expected != plan) or (file_guard is not None and not file_guard()):
                    raise DbtError("The selected file or run configuration changed; nothing was executed.")
                record.file = plan.model_path
                try:
                    if plan.artifact_dir.is_relative_to(plan.root):
                        record.artifact_dir = plan.artifact_dir.relative_to(plan.root).as_posix()
                except ValueError:
                    pass
                try:
                    if plan.log_dir.is_relative_to(plan.root):
                        record.log_dir = plan.log_dir.relative_to(plan.root).as_posix()
                except ValueError:
                    pass
                try:
                    app.session.check_dbt_dispatch(plan.target)
                except DbtError:
                    raise DbtError("PROTECTED: dbt target blocked; nothing was executed.") from None

                def rerun() -> None:
                    app._launch_dbt(prepare, label=label, vars_override=vars_override, expected=plan,
                                    file_guard=file_guard, once=once)

                # A cancelled invocation can be repeated, but never replay a serialized command.
                actions = _Actions(plan, current, None if verification else rerun, {})
                self._actions[record.id] = actions
                if len(self._actions) > 8:
                    del self._actions[next(iter(self._actions))]
                if self._here(record):
                    app.runs_panel.show_runs(self._records)
                execution = app.session.with_dbt_password(plan)
                if verification:
                    def guarded() -> None:
                        if plan.dispatch_guard:
                            plan.dispatch_guard()
                        if not current() or not file_guard or not file_guard():
                            raise DbtError('Verification context changed. Review the fresh build again.')
                        app.session.check_dbt_dispatch(plan.target)
                    execution = replace(execution, dispatch_guard=guarded)
                result = await execution.execute(message, node_progress=node_update)
                record.invocation_id = result.invocation_id
                if plan.target is not None and result.invocation_route is not None:
                    record.route_digest = route_fingerprint(plan.target, result.invocation_route)
                record.exit_code = result.exit_code
                record.status = "success" if result.exit_code == 0 else "failed"
                if verification:
                    if current() and file_guard and file_guard() and verification.passed(plan, result):
                        message('Verified: required test passed on the reviewed revision.')
                    else:
                        record.status = 'failed'
                        message('Not verified: no matching build and required test pass on this revision.')
                if result.nodes:
                    record.reported_rows = None  # Reconcile from the verified results, including undisplayed nodes.
                for row in result.nodes:
                    if row.rows_affected is not None:
                        record.reported_rows = (record.reported_rows or 0) + row.rows_affected
                    if row.unique_id not in record.nodes and len(record.nodes) >= MAX_NODES:
                        message("Node display limit reached; additional nodes are not shown.")
                        continue
                    record.nodes[row.unique_id] = RunNode(row.unique_id, row.status, row.reason,
                                                          row.path, row.row, row.source_revision,
                                                          rows_affected=row.rows_affected, execution_time=row.execution_time)
                if not result.nodes or result.exit_code:
                    message(result.message)
                if current():
                    actions.nodes.update((n.unique_id, n) for n in result.nodes if n.unique_id in record.nodes)
                    actions.error_detail = result.error_detail
                    if target == app._destination_target:
                        actions.evidence.update((n.unique_id, n) for n in result.nodes
                                                if n.evidence is not None and n.unique_id in record.nodes)
                        app.dreams.dbt(receipt, plan, result)
                    app.dbt_authoring.invalidate()
            except asyncio.CancelledError:
                record.status = "cancelled"
                message("Cancelled. Changes already committed by dbt may remain.")
            except DbtError as exc:
                record.status = "failed"
                message(str(exc))
            except (OSError, ValueError):
                record.status = "failed"
                message("Could not start or complete dbt. Check the project, runtime and target.")
            finally:
                if record.status == "running":
                    record.status = "failed"
                    message("The dbt run did not complete.")
                for key, node in record.nodes.items():
                    if node.status == "running":
                        record.nodes[key] = replace(node, status="cancelled" if record.status == "cancelled" else "unverified")
                record.finished = max(record.started, time())
                self._started = False
                self._unsaved[record.id] = record
                warning = ""
                try:
                    await asyncio.to_thread(self.store.save, record)
                except ValueError:
                    warning = "Run history could not be saved; this output is available in this session."
                else:
                    self._unsaved.pop(record.id, None)
                self._active = self._task = None
                if not app._closing:
                    app._sync_run_enabled()
                if self._here(record):
                    del self._records[MAX_RECORDS:]
                    app.runs_panel.show_runs(self._records)
                    app.refresh_model_badges()
                    status = f"{record.label} · {record.status}"
                    if verification:
                        status = ('Verified · required test passed on reviewed revision' if record.status == 'success'
                                  else 'Not verified · check the required test and revision in Runs')
                    app._set_status(warning or status)
                    if current() and target is not None and target.adapter == "sqlite":
                        # Even failed/cancelled builds may have committed earlier models.
                        app._refresh_dbt_destination()
                if warning and not app._closing:
                    app.notify(warning, severity="warning")

        self._task = asyncio.create_task(execute(), name="DataPug dbt run")
        # Textual can stop its observer before Unmount. Keep ownership until dbt is reaped and history saved.
        app.run_worker(asyncio.shield(self._task), name=label, group="dbt-execution", exit_on_error=False)
        return record.id

    def start_command(
        self,
        spec: CommandSpec,
        *,
        trusted: bool = False,
        on_reconcile: Callable[[FingerprintDiff], None] | None = None,
        rerun: Callable[[], None] | None = None,
    ) -> str | None:
        """Run a non-interactive terminal command in the existing Runs surface with cancellation."""
        app = self.ide
        app.show_runs()
        if self.busy:
            app._set_status("A run is already in progress.")
            return None
        scope = self._context()
        source = app.session.source
        label = spec.display_label
        record = RunRecord(uuid4().hex, *scope, label, str(spec.cwd.name), time(), kind="command")
        self._records.insert(0, record)
        self._active = record
        app._sync_run_enabled()
        self._started = self._cancelling = False
        app.runs_panel.show_runs(self._records, select=record.id)

        def current() -> bool:
            return not app._closing and scope == self._context() and source is app.session.source

        def on_output(line: str) -> None:
            record.add_command_line(line)
            if self._here(record):
                app.runs_panel.progress(record, message=line or " ")

        def _default_rerun() -> None:
            self.start_command(spec, trusted=trusted, on_reconcile=on_reconcile)

        rerun_fn = rerun if rerun is not None else _default_rerun

        self._actions[record.id] = _Actions(None, current, rerun_fn, {})
        if len(self._actions) > 8:
            del self._actions[next(iter(self._actions))]

        async def execute() -> None:
            self._started = True
            changes: FingerprintDiff | None = None

            def capture_changes(diff: FingerprintDiff) -> None:
                nonlocal changes
                changes = diff

            try:
                if self._cancelling:
                    raise asyncio.CancelledError
                project_root = Path(scope[1]) if scope[1] else spec.cwd
                repo_root = app._enclosing_git_root(scope[1]) if scope[1] else None
                result = await run_command_streaming(
                    spec,
                    on_output=on_output,
                    on_changes=capture_changes,
                    project_root=project_root,
                    repo_root=repo_root,
                    trusted=trusted,
                )
                record.exit_code = result.exit_code
                record.status = result.status
                changes = result.changes
                if not record.messages:
                    on_output(f"Exited with status {result.exit_code}.")
            except asyncio.CancelledError:
                record.status = "cancelled"
                on_output("Command cancelled.")
            except (CommandRunnerError, DbtError) as exc:
                record.status = "failed"
                if isinstance(exc, CommandRunnerError) and exc.changes is not None:
                    changes = exc.changes
                on_output(str(exc))
            except (OSError, ValueError):
                record.status = "failed"
                on_output("Could not start or complete the terminal command.")
            finally:
                if record.status == "running":
                    record.status = "failed"
                record.finished = max(record.started, time())
                self._started = False
                self._active = self._task = None
                if not app._closing:
                    app._sync_run_enabled()
                if self._here(record):
                    del self._records[MAX_RECORDS:]
                    app.runs_panel.show_runs(self._records)
                    app._set_status(f"{record.label} · {record.status}"
                                    + (f" (exit {record.exit_code})" if record.exit_code not in (None, 0) else ""))
                if changes is not None and changes.changed and on_reconcile is not None and current():
                    on_reconcile(changes)

        self._task = asyncio.create_task(execute(), name="DataPug terminal command")
        app.run_worker(asyncio.shield(self._task), name=label, group="dbt-execution", exit_on_error=False)
        return record.id

    def record_command_result(
        self,
        spec: CommandSpec,
        result: CommandResult,
        *,
        rerun: Callable[[], None] | None = None,
    ) -> str:
        """Record a completed interactive command handoff in the Runs panel (session-only)."""
        app = self.ide
        scope = self._context()
        source = app.session.source
        record = RunRecord(
            uuid4().hex,
            *scope,
            f"{spec.display_label} [terminal]",
            str(spec.cwd.name),
            result.started,
            status=result.status,
            finished=result.finished,
            exit_code=result.exit_code,
            messages=list(result.lines),
            kind="command",
        )
        self._records.insert(0, record)
        del self._records[MAX_RECORDS:]
        if rerun is not None:
            def current() -> bool:
                return not app._closing and scope == self._context() and source is app.session.source
            self._actions[record.id] = _Actions(None, current, rerun, {})
            if len(self._actions) > 8:
                del self._actions[next(iter(self._actions))]
        if self._here(record):
            app.runs_panel.show_runs(self._records, select=record.id)
        return record.id

    def cancel(self) -> None:
        if self._active is not None and self._active.status == "running" and not self._cancelling:
            self._cancelling = True
            if self._started and self._task is not None:
                self._task.cancel()

    async def close(self) -> None:
        task = self._task
        if task is not None:
            self.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def invalidate(self, project: str) -> None:
        self._actions = {k: v for k, v in self._actions.items() if v.plan is None or str(v.plan.root) != project}
        if self._scope == self._context() and project == self.ide.session.dbt_project_dir:
            self.ide.runs_panel.show_runs(self._records)

    def can_repeat(self, run_id: str) -> bool:
        action = self._actions.get(run_id)
        return bool(not self.busy and action and action.rerun and action.current())

    def rerun(self, run_id: str) -> None:
        if self.can_repeat(run_id) and (repeat := self._actions[run_id].rerun):
            repeat()

    def can_investigate(self, run_id: str, node_id: str) -> bool:
        action = self._actions.get(run_id)
        return bool(action and node_id in action.evidence and action.current())

    def investigation_unavailable(self, run_id: str, node_id: str) -> str:
        """No dbt or database calls: check the selected live report and local PG identity."""
        record = self.run_record(run_id)
        action = self._actions.get(run_id)
        if (not record or not action or not action.plan or not self.can_investigate(run_id, node_id)
                or node_id not in record.nodes):
            return 'No live evidence. Use Context / Log… to revalidate this test.'
        evidence = action.evidence[node_id].evidence
        plan = action.plan
        if not evidence or evidence.invocation != record.invocation_id or plan.target != self.ide._destination_target:
            return 'The selected test or target has changed.'
        if self.busy or self.ide.session.busy:
            return 'Wait for the active operation to finish.'
        source = self.ide.session.source
        try:
            verify_target(plan, evidence, source, source.con)
            verify_inputs(plan, evidence)
            if not evidence.relation or not evidence.route or evidence.relation[0] != evidence.route.database:
                if not evidence.sql:
                    return 'No verified stored table or test SELECT for this failure.'
                guarded_query(evidence.sql)
        except DbtError as exc:
            return str(exc)
        except OSError:
            return 'Cannot verify local project files.'
        return ''

    def test_query_sql(self, run_id: str, node_id: str) -> str:
        """Return the compiled/executed SQL query for a test node if verified for this run."""
        record = self.run_record(run_id)
        if record is None or record.kind != "dbt" or node_id not in record.nodes:
            return ""
        action = self._actions.get(run_id)
        if action and action.current():
            if (node_res := action.nodes.get(node_id)) is not None:
                if node_res.compiled_sql:
                    return node_res.compiled_sql
                if node_res.evidence is not None and node_res.evidence.sql:
                    return node_res.evidence.sql
            if (ev_res := action.evidence.get(node_id)) is not None and ev_res.evidence is not None and ev_res.evidence.sql:
                return ev_res.evidence.sql
        if record.invocation_id:
            sql, _ = read_run_artifact_details(record.project, record.artifact_dir, record.invocation_id, node_id)
            if sql:
                return sql
        return ""

    def node_error_detail(self, run_id: str, node_id: str) -> str:
        """Return the richest safe error detail available for one node in this run."""
        record = self.run_record(run_id)
        if record is None:
            return ""
        node = record.nodes.get(node_id)
        if node is None:
            return ""
        action = self._actions.get(run_id)
        if action and action.current():
            if (node_res := action.nodes.get(node_id)) is not None and node_res.error_detail:
                return node_res.error_detail
        if record.kind == "dbt" and record.invocation_id:
            _, detail = read_run_artifact_details(record.project, record.artifact_dir, record.invocation_id, node_id)
            if detail:
                return detail
        return node.reason

    def run_error_detail(self, run_id: str) -> str:
        """Return run-level error detail (raw exception if live, else recorded messages)."""
        record = self.run_record(run_id)
        if record is None:
            return ""
        action = self._actions.get(run_id)
        if action and action.current() and action.error_detail:
            return action.error_detail
        return "\n".join(m for m in record.messages if m not in DBT_STARTUP_MESSAGES)

    def run_record(self, run_id: str) -> RunRecord | None:
        return next((r for r in self.records if r.id == run_id and self._here(r)), None)

    def failed_nodes(self, run_id: str) -> tuple[RunNode, ...]:
        record = self.run_record(run_id)
        if record is None:
            return ()
        return tuple(node for node in record.nodes.values() if is_failed_node_status(node.status))

    def can_fix(self, run_id: str, node_id: str) -> bool:
        if self.busy:
            return False
        record = self.run_record(run_id)
        if record is None or record.status == "running" or record.kind != "dbt":
            return False
        node = record.nodes.get(node_id)
        return bool(node is not None and is_failed_node_status(node.status))

    def can_fix_all(self, run_id: str) -> bool:
        if self.busy:
            return False
        record = self.run_record(run_id)
        if record is None or record.status == "running" or record.kind != "dbt":
            return False
        return record.status == "failed" or any(is_failed_node_status(node.status) for node in record.nodes.values())

    def _failure_item(self, run_id: str, node: RunNode) -> RunFailureItem:
        action = self._actions.get(run_id)
        result = action.evidence.get(node.unique_id) if action and action.current() else None
        evidence = result.evidence if result is not None else None
        return RunFailureItem(
            unique_id=node.unique_id,
            status=node.status,
            reason=node.reason,
            path=node.path,
            row=node.row,
            revision=node.revision,
            parents=evidence.parents if evidence is not None else (),
            failure_count=evidence.failures if evidence is not None else None,
            test_kind=evidence.kind if evidence is not None else "",
        )

    def fix_request(self, run_id: str, node_id: str | None = None) -> RunFixRequest | None:
        record = self.run_record(run_id)
        if record is None:
            return None
        messages = tuple(m for m in record.messages if m not in DBT_STARTUP_MESSAGES)
        if node_id is not None:
            if not self.can_fix(run_id, node_id):
                return None
            node = record.nodes[node_id]
            return RunFixRequest(
                run_id=record.id,
                project=record.project,
                label=record.label,
                target=record.target,
                status=record.status,
                exit_code=record.exit_code,
                messages=messages,
                failures=(self._failure_item(run_id, node),),
                fix_all=False,
            )
        if not self.can_fix_all(run_id):
            return None
        failures = tuple(self._failure_item(run_id, node) for node in self.failed_nodes(run_id))
        return RunFixRequest(
            run_id=record.id,
            project=record.project,
            label=record.label,
            target=record.target,
            status=record.status,
            exit_code=record.exit_code,
            messages=messages,
            failures=failures,
            fix_all=True,
        )

    def failure_description(self, run_id: str, node_id: str) -> str:
        action = self._actions.get(run_id)
        result = action.evidence.get(node_id) if action and action.current() else None
        evidence = result.evidence if result else None
        if evidence is None:
            return ''
        rule = {'unique': 'Expected unique values', 'not_null': 'Expected non-null values',
                'relationships': 'Expected matching keys', 'accepted_values': 'Expected allowed values'}
        count = evidence.failures
        metric = f"\n{count:,} reported failure{'s' if count != 1 else ''}" if count is not None else ''
        return rule.get(evidence.kind, 'Data test') + metric

    def has_capture(self, run_id: str, node_id: str) -> bool:
        return bool(self._capture and self._capture.record is self.run_record(run_id)
                    and self._capture.capture.node_id == node_id)

    def return_to_evidence(self, run_id: str, node_id: str) -> None:
        if self._capture and self.has_capture(run_id, node_id):
            from .dbt_investigation import CapturedEvidenceScreen
            self.ide.push_screen(CapturedEvidenceScreen(self._capture.capture))

    def review_verification(self, run_id: str, node_id: str) -> None:
        """Start from the saved repair, never from a serialized or stale run command."""
        from .dbt_investigation import VerifyRepairScreen

        app, held = self.ide, self._capture
        if not held or not self.has_capture(run_id, node_id) or not app._dbt_action_allowed('Review fresh build'):
            return
        session, home = app.session, held.record.project
        source, connection = session.source, session.source.con
        settings, runtime = session.dbt_target_settings(home), session.dbt_runtime_path
        target = app._destination_target
        route = postgres_route(target, os.environ) if target else None
        if not target or not route or route_fingerprint(target, route) != held.record.route_digest:
            app._set_status('Restore the investigated PostgreSQL target before reviewing this build.')
            return

        def guard(plan: DbtRun) -> None:
            if (self._capture is not held or self.run_record(run_id) is not held.record
                    or session.source is not source or app._destination_target != target or plan.target != target
                    or (settings, runtime) != (session.dbt_target_settings(home), session.dbt_runtime_path)):
                raise DbtError('Workspace or target changed. Review verification again.')
            verify_postgres_route(target, route, source, connection)
            session.check_dbt_dispatch(target)
            for _, link, draft in app._dbt_page_drafts(home):
                if draft.dirty or (link['path'] == held.model_path and link['revision'] != plan.source_revision):
                    raise DbtError('Save the project drafts and resolve model conflicts before verification.')

        def prepare(values: str) -> DbtRun:
            project = DbtFiles(home)
            if not held.test_revision or project.read(held.test_path).revision != held.test_revision:
                raise DbtError('The required test file changed. Review the definition before a new investigation.')
            revision = project.read(held.model_path).revision
            model = prepare_dbt_run(home, held.model_path, revision, settings, 'build', runtime_path=runtime,
                                    vars_override=values, indirect_selection='empty')
            # Only literal selectors. dbt ls must still return exactly these two IDs before approval.
            name = node_id.removeprefix(f'test.{model.package}.')
            if held.test_path.lower().endswith(('.yml', '.yaml')):
                name = name.rpartition('.')[0] or name
            if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', name) or not re.fullmatch(
                    r'[A-Za-z0-9_./-]+', held.test_path):
                raise DbtError('Cannot safely select this exact test. No build started.')
            test = f'package:{model.package},path:{held.test_path},fqn:{name},resource_type:test'
            return replace(model, selector=f'{model.selector},resource_type:model {test}',
                           model_inputs=((held.model_path, revision),),
                           selected_ids=(held.model_id, node_id)).with_review_inputs()

        def approved(reviewed: DbtRun | None) -> None:
            if reviewed is None or not app._dbt_action_allowed('Verify repair'):
                return

            def current() -> bool:
                guard(reviewed)
                return True

            self.start(prepare, label='Build model', vars_override=reviewed.vars_override,
                       file_guard=current, expected=reviewed, verification=held)

        destination = f'{target.profile}/{target.name} · {route.user}@{route.host}:{route.port} · {route.database}/{route.schema}'
        app.push_screen(VerifyRepairScreen(held.model_path, node_id, destination, prepare, guard,
                                           session.with_dbt_password), approved)

    def _open_model(self, record: RunRecord, run: DbtRun, node: DbtNodeResult, current: Callable[[], bool],
                    connection: object, visit: ModelVisit) -> None:
        app = self.ide
        model, capture = visit.model, visit.capture
        evidence = node.evidence
        if (app._modal_open() or self.run_record(record.id) is not record or capture.node_id != node.unique_id
                or evidence is None or evidence.invocation != record.invocation_id or model not in evidence.models):
            return
        # Only the bounded observations survive navigation. Never keep the screen, revalidated plan or guard.
        self._capture = _Held(record, capture, model.resource, model.path, evidence.path, evidence.revision)
        app.action_runs()
        app.runs_panel.select_run_node(record.id, node.unique_id)
        home = record.project
        try:
            if not current() or str(run.root) != home:
                raise DbtError('Workspace changed.')
            verify_inputs(run, evidence, model)
            verify_target(run, evidence, app.session.source, connection)
            if app.session.dbt_target_settings(home).resolve(run.root, DbtFiles(home).config) != run.target:
                raise DbtError('Target changed.')
            for _, link, text in app._linked_dbt_pages(home):
                if link['path'] == model.path and (link['revision'] != model.revision or file_revision(text) != model.revision):
                    raise DbtError('The editor contains a different draft or SQL view.')
        except (DbtError, OSError):
            app._set_status('Model, draft or context changed. Historical evidence retained; source not opened.')
            return
        row = visit.source_row()
        if app.open_dbt_file(home, model.path, row=row):
            if app.workspace_layout.compact:
                app.hide_runs()
            where = f'{model.path}:{row + 1}' if row is not None else f'{model.path} (file only)'
            app._set_status(f'{where} · Alt+3 → Return to evidence or Review fresh build…')

    def investigate(self, run_id: str, node_id: str) -> None:
        if self.can_investigate(run_id, node_id):
            from .dbt_investigation import InvestigationScreen
            app, action = self.ide, self._actions[run_id]
            record, plan = self.run_record(run_id), action.plan
            if plan is None or record is None:
                return
            session = app.session
            node, connection = action.evidence[node_id], session.source.con

            def current() -> bool:
                return (self._actions.get(run_id) is action and action.current() and self.run_record(run_id) is record
                        and session.source.con is connection)

            def opened(visit: ModelVisit | None) -> None:
                if visit:
                    self._open_model(record, plan, node, current, connection, visit)

            app.push_screen(InvestigationScreen(plan, node, session.source, app._query_runner, current,
                                                session.dbt_target_settings(str(plan.root)),
                                                min(10, session.query_timeout(session.source))), opened)

    def can_revalidate(self, run_id: str) -> bool:
        record = self.run_record(run_id)
        return bool(record is not None and record.kind == "dbt" and record.status != "running")

    def open_revalidation(self, run_id: str, node_id: str = "") -> None:
        record = self.run_record(run_id)
        if record is None or record.kind != "dbt" or record.status == "running":
            return
        from datapug_dbt.dbt_revalidation import inspect_historical_run
        from .dbt_investigation import RunRevalidateScreen

        app = self.ide
        session = app.session
        scope = self._context()
        source = session.source
        connection = source.con
        target = app._destination_target
        settings = session.dbt_target_settings(record.project)
        runtime_path = session.dbt_runtime_path

        def current() -> bool:
            return (
                not app._closing
                and scope == self._context()
                and source is session.source
                and source.con is connection and self.run_record(run_id) is record
                and target == app._destination_target
                and (settings, runtime_path) == (session.dbt_target_settings(record.project), session.dbt_runtime_path)
            )

        inspection = inspect_historical_run(
            record,
            target_settings=settings,
            runtime_path=runtime_path,
            source=source,
        )

        def opened(visit: ModelVisit | None) -> None:
            if visit and inspection.revalidated_run:
                node = inspection.revalidated_evidence.get(inspection.preferred_node_id(node_id))
                if node:
                    self._open_model(record, inspection.revalidated_run, node, current, connection, visit)

        app.push_screen(
            RunRevalidateScreen(
                inspection,
                requested_node_id=node_id,
                source=source,
                runner=app._query_runner,
                current=current,
                settings=settings,
                timeout=min(10, session.query_timeout(source)),
            ), opened,
        )

    def find_failed_node(
        self,
        node_key: str,
        *,
        node_path: str = "",
        kind: str = "",
        name: str = "",
        attached_test_keys: tuple[str, ...] = (),
    ) -> tuple[str, str, bool] | None:
        """Find the newest matching failed run node for a graph node (or its attached tests).

        Returns ``(run_id, unique_id, can_investigate_live)`` or ``None``.
        """
        from .model_badges import parse_dbt_unique_id

        norm_path = node_path.replace("\\", "/").lstrip("./").strip()
        name_folded = name.casefold()
        test_key_set = set(attached_test_keys)
        test_fallback: tuple[str, str, bool] | None = None

        for record in self.records:
            if not self._here(record) or record.kind != "dbt" or record.status == "running":
                continue
            for rn in record.nodes.values():
                if not is_failed_node_status(rn.status):
                    continue
                rn_path = rn.path.replace("\\", "/").lstrip("./").strip()
                r_kind, _r_pkg, r_name, _r_ver = parse_dbt_unique_id(rn.unique_id)
                direct_match = (
                    rn.unique_id == node_key
                    or (bool(norm_path) and rn_path == norm_path and (not kind or kind == r_kind or (kind == "test" and r_kind == "test")))
                    or (bool(kind and name_folded) and r_kind == kind and r_name.casefold() == name_folded)
                )
                if direct_match:
                    return (record.id, rn.unique_id, self.can_investigate(record.id, rn.unique_id))
                if test_fallback is None and (rn.unique_id in test_key_set or (
                    kind == "model" and r_kind in {"test", "unit_test"} and name_folded and (
                        f"_{name_folded}_" in r_name.casefold()
                        or r_name.casefold().endswith(f"_{name_folded}")
                        or r_name.casefold().startswith(f"{name_folded}.")
                    )
                )):
                    test_fallback = (record.id, rn.unique_id, self.can_investigate(record.id, rn.unique_id))
        return test_fallback
