"""One explicitly approved, bounded validation iteration for a published dbt bundle.

Approval belongs to the UI. Tools cannot call this to grant themselves execution.
"""
from __future__ import annotations

import asyncio
import hashlib
import math
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles, file_revision
from datapug.dbt_run import (DbtRun, DbtRunResult, _check_execution_project,
                             prepare_dbt_models, select_dbt_models)

if TYPE_CHECKING:
    from datapug.tui.session import Session


@dataclass(frozen=True)
class WorkflowValidation:
    success: bool
    statuses: dict[str, str]
    feedback: str
    retryable: bool


class _Stopped(DbtError):
    """A revoked approval or stale input must never trigger automatic repair."""


def _environment_revision() -> bytes:
    digest = hashlib.sha256()
    for key, value in sorted(os.environ.items()):
        digest.update(key.encode("utf-8", "surrogatepass"))
        digest.update(b"\0")
        digest.update(value.encode("utf-8", "surrogatepass"))
        digest.update(b"\0")
    return digest.digest()


def _page_inputs(session: Session, home: str) -> tuple:
    # Retain immutable string references, not copies of large editor buffers.
    return tuple((link["path"], link["revision"], page["document"],
                  page.get("dbt_views", {}).get("authored"), page.get("dbt_views", {}).get("jinja"),
                  page.get("dbt_views", {}).get("sql"), page.get("dbt_views", {}).get("project_dir"))
                 for page in session.workspace["pages"]
                 if (link := page.get("dbt_file")) and Path(link["project_dir"]) == Path(home))


def _dirty_pages(session: Session, home: str) -> None:
    project = None
    for page in session.workspace["pages"]:
        link = page.get("dbt_file")
        if not link or Path(link["project_dir"]) != Path(home):
            continue
        if project is None:
            project = DbtFiles(home)
        saved = project.read(link["path"])
        views = page.get("dbt_views", {})
        document = page["document"]
        if link["revision"] != saved.revision:
            raise _Stopped("A linked dbt page has a stale saved baseline. Reload it before validation.")
        if file_revision(document) == saved.revision:
            continue
        # Only the unchanged SQL/Jinja display pair may stand in for authored text.
        # Any edited/ambiguous preview is dirty, matching the UI's draft guard.
        authored = views.get("authored")
        if authored is None:
            authored = views.get("sql", "")
            if file_revision(authored) != saved.revision:
                authored = views.get("jinja", "")
        if (views.get("project_dir") != link["project_dir"] or views.get("sql") == views.get("jinja")
                or document not in (views.get("sql"), views.get("jinja"))
                or file_revision(authored) != saved.revision):
            raise _Stopped("A linked dbt page has unpublished changes. Save or review its draft before validation.")


def _feedback(stage: str, result: DbtRunResult) -> str:
    # Runner messages/reasons contain only its allowlisted classifications and verified paths.
    lines = [f"dbt {stage}: {result.message or 'No verified successful result.'}"]
    for node in result.nodes:
        if node.status not in {"success", "pass"}:
            location = node.path or node.unique_id
            if node.row is not None:
                location += f":{node.row + 1}"
            lines.append(f"{location}: {node.status}. {node.reason}")
            if len(lines) >= 17:
                break
    return "\n".join(lines)[:4096]


def _repairable(feedback: str) -> bool:
    return any(word in feedback.casefold() for word in (
        "sql syntax", "incomplete sql", "column not found", "relation not found", "invalid yaml",
        "unresolved dbt reference", "template compilation", "test definition", "failure reported", "failures reported",
    ))


async def _execute_guarded(run: DbtRun, guard: Callable[[], None], progress: Callable[[str], None]) -> DbtRunResult:
    guard()
    task = asyncio.create_task(run.execute(progress))
    try:
        while not task.done():
            await asyncio.wait((task,), timeout=0.1)
            guard()
        result = await task
        guard()
        return result
    finally:
        if not task.done():
            task.cancel()
        # DbtRun owns process-tree cancellation and reaping, including cancellation during spawn.
        # Repeated UI cancellation must not abandon that cleanup.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.done():
                    break
        if task.done() and not task.cancelled():
            task.exception()


async def validate_workflow(session: Session, source_id: str, home: str, model_paths: tuple[str, ...], *,
                            brownfield: bool, build: bool, current: Callable[[], bool],
                            progress: Callable[[str], None], timeout: float = 120) -> WorkflowValidation:
    """Parse, compile changed models (+ descendants for brownfield), optionally build only changed models.

    The caller must obtain explicit execution approval, and its current guard must
    bind that approval to its request, published bundle, target settings and runtime.
    """
    statuses = dict.fromkeys(("parse", "compile", "build", "run", "test"), "not-run")
    stage = "parse"
    source = session.sources.get(source_id)
    connection = source.con if source is not None else None
    settings = None
    runtime = session.dbt_runtime_path
    environment = _environment_revision()
    pages = _page_inputs(session, home)
    plan = None

    def guard() -> None:
        if (not current() or not session.dbt_enabled or session.active_id != source_id
                or source is None or session.sources.get(source_id) is not source
                or Path(session.dbt_project_dir) != Path(home)
                or source.con is not connection
                or not session.source_key(source_id).startswith("dbt:") and not session.source_connected(source_id)):
            raise _Stopped("Validation stopped: the request, connection or dbt workspace is no longer current.")
        if (session.dbt_runtime_path != runtime or _environment_revision() != environment
                or settings is not None and session.dbt_target_settings(home, source_id) != settings):
            raise _Stopped("Validation stopped: the approved dbt target, runtime or environment changed.")
        if build and not session.ai_allow_query_execution:
            raise _Stopped("Build denied: AI query execution is disabled. No execution permission was granted by this workflow.")
        if _page_inputs(session, home) != pages:
            raise _Stopped("Validation stopped: a linked dbt draft changed after approval.")
        if plan is not None:
            session.check_dbt_dispatch(plan.target)

    try:
        if not math.isfinite(timeout) or timeout <= 0:
            raise _Stopped("Validation requires a finite positive timeout.")
        guard()
        settings = session.dbt_target_settings(home, source_id)
        async with asyncio.timeout(timeout):
            await asyncio.to_thread(_dirty_pages, session, home)
            guard()
            plan = await asyncio.to_thread(prepare_dbt_models, home, model_paths, settings, runtime_path=runtime)
            guard()
            # Isolate all logs/cache/artifacts from the user's ordinary dbt invocations.
            with tempfile.TemporaryDirectory(prefix="datapug-dbt-workflow-") as directory:
                root = Path(directory)
                plan = replace(plan, artifact_dir=root / "target", log_dir=root / "logs", dispatch_guard=guard)
                progress("Parsing saved dbt project…")
                parsed = await _execute_guarded(plan, guard, progress)
                if parsed.exit_code or not parsed.manifest_revision:
                    statuses[stage] = "failed"
                    feedback = _feedback(stage, parsed)
                    return WorkflowValidation(False, statuses, feedback, _repairable(feedback))
                statuses[stage] = "passed"
                stage = "compile"
                guard()
                compiled = await asyncio.to_thread(select_dbt_models, plan, parsed, downstream=brownfield)
                guard()
                built = None
                if build:
                    built = await asyncio.to_thread(select_dbt_models, plan, parsed, command="build")
                    guard()
                for command, run in (("compile", compiled), ("build", built)):
                    if run is None:
                        continue
                    stage = command
                    await asyncio.to_thread(_dirty_pages, session, home)
                    guard()
                    progress("Compiling changed models and downstream models…" if stage == "compile" and brownfield
                             else "Compiling changed models…" if stage == "compile" else "Building changed models and their tests…")
                    result = await _execute_guarded(run, guard, progress)
                    good = (result.exit_code == 0 and bool(result.artifact_revision)
                            and all(node.status in {"success", "pass", "warn"} for node in result.nodes))
                    statuses[stage] = "passed" if good else "failed"
                    if stage == "build":
                        models = [node for node in result.nodes if node.unique_id.startswith("model.")]
                        tests = [node for node in result.nodes if node.unique_id.startswith(("test.", "unit_test."))]
                        if models:
                            statuses["run"] = "passed" if all(node.status == "success" for node in models) else "failed"
                        if tests:
                            statuses["test"] = ("failed" if any(node.status not in {"pass", "success", "warn"} for node in tests)
                                                else "warn" if any(node.status == "warn" for node in tests) else "passed")
                    if not good:
                        feedback = _feedback(stage, result)
                        return WorkflowValidation(False, statuses, feedback, _repairable(feedback))
                guard()
                await asyncio.to_thread(_dirty_pages, session, home)
                guard()
                await asyncio.to_thread(_check_execution_project, built or compiled)
                guard()
        return WorkflowValidation(True, statuses, "Fresh parse and scoped compile verified. " +
                                  ("Changed-model build verified; test status reflects actual results." if build else
                                   "Build, model execution and tests were not run."), False)
    except TimeoutError:
        statuses[stage] = "timeout"
        return WorkflowValidation(False, statuses, "Validation timed out; the dbt process tree was cancelled and reaped.", False)
    except _Stopped as exc:
        statuses[stage] = "stopped"
        return WorkflowValidation(False, statuses, str(exc), False)
    except DbtError as exc:
        statuses[stage] = "failed"
        return WorkflowValidation(False, statuses, str(exc)[:4096], False)
    except OSError:
        statuses[stage] = "failed"
        return WorkflowValidation(False, statuses, "Cannot access the dbt project, runtime or isolated output directory.", False)
