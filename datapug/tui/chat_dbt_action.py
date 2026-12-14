"""Explicitly approved host dbt execution bridge for OMP agent tasks and post-AI hooks.

Decoupled from native SQL validation booleans (ai_test_queries / ai_allow_query_execution)
and free of prose-regex gating. Supports exact-target approval with optional task-scoped
reuse, awaits real Runs completion, and returns sanitized per-node receipts.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

from datapug import dbt_run
from datapug.ai.rpc_forms import FormOption, RpcUIRequest
from datapug.dbt import DbtError

if TYPE_CHECKING:
    from .ai import AIChat, AIChats, AITarget

_CHAT_DBT_COMMANDS: dict[str, Literal["list", "run", "build", "compile", "test", "debug"]] = {
    "list": "list",
    "run": "run",
    "build": "build",
    "compile": "compile",
    "test": "test",
    "debug": "debug",
}

ApprovalRequester = Callable[[RpcUIRequest], Awaitable[dict[str, Any] | None]]


class ChatDbtAction:
    """Host-owned dbt execution gate for one OMP task or post-Apply hook sequence."""

    def __init__(
        self,
        manager: AIChats,
        chat: AIChat,
        target: AITarget,
        generation: int,
        *,
        ask_approval: ApprovalRequester,
        allow_task_reuse: bool = True,
        preapproved: bool = False,
    ) -> None:
        self.manager = manager
        self.chat = chat
        self.target = target
        self.generation = generation
        self._ask_approval = ask_approval
        self._allow_task_reuse = allow_task_reuse
        self._preapproved = preapproved
        self.destination = manager.app._destination_target
        self.destination_revision = manager.app._destination_request
        self.permission_revision = manager.session.ai_execution_permission_revision
        self.runtime = manager.session.dbt_runtime_path
        self._approved_scopes: set[tuple[str, str, str, str]] = set()

    async def execute(self, command: str, selection: str = "", scope: str = "project") -> dict[str, Any]:
        """Prepare, obtain explicit approval, execute via Runs, await completion, return receipt."""
        manager, chat, target = self.manager, self.chat, self.target
        app, session = manager.app, manager.session
        cmd = (command or "").strip().lower()
        dbt_command = _CHAT_DBT_COMMANDS.get(cmd)
        if dbt_command is None:
            return {"ok": False, "queued": False, "error": "Choose dbt list, compile, run, build, test, or debug."}

        path = target.dbt_file[1] if target.dbt_file and scope == "current" else ""

        def guard() -> None:
            if (
                manager.closing
                or app._closing
                or manager.chats.get(chat.id) is not chat
                or chat.closed
                or chat.generation != self.generation
                or not manager._provider_current(chat)
                or not session.dbt_enabled
                or session.dbt_project_dir != target.dbt_home
                or app._destination_target != self.destination
                or session.dbt_runtime_path != self.runtime
            ):
                raise DbtError("The chat, workspace, or dbt target changed; nothing was executed.")
            if session.ai_execution_permission_revision != self.permission_revision:
                raise DbtError("AI execution permissions changed; send a fresh dbt request.")
            if self.destination is None:
                raise DbtError("Select a resolved dbt target before running dbt from chat.")
            session.check_dbt_dispatch(self.destination)

        def prepare(_vars: str):
            if target.dbt_settings is None:
                raise DbtError("Select a resolved dbt target before running dbt from chat.")
            prep_cmd: Literal["run", "build", "compile", "test", "debug"] = (
                "build" if dbt_command == "list" else dbt_command
            )
            plan = dbt_run.prepare_chat_dbt_run(
                target.dbt_home,
                target.dbt_settings,
                prep_cmd,
                scope=scope,
                selection=selection,
                current_path=path,
                runtime_path=self.runtime,
            )
            if plan.target != self.destination:
                raise DbtError("The dbt target changed during preparation. Review it and retry.")
            return replace(plan, dispatch_guard=guard)

        def review_guard() -> None:
            guard()
            if app.runs.busy:
                raise DbtError("A dbt run is already in progress. Retry when it finishes.")
            if not app._workspace_ready or app._closing or session.busy:
                raise DbtError("The workspace is busy or unavailable. Retry when ready.")

        try:
            review_guard()
            plan = await asyncio.to_thread(prepare, "")
            review_guard()
            subject = "whole project" if scope == "project" else (selection or path or plan.selector or "selection")
            assert self.destination is not None
            scope_key = (dbt_command, scope, subject, self.destination.protection_key)
            if not self._preapproved and scope_key not in self._approved_scopes:
                approve_once = f"Run dbt {dbt_command} once"
                approve_task = f"Approve dbt {dbt_command} for this task"
                options = [
                    FormOption(value="cancel", label="Cancel", description="Do not run dbt."),
                    FormOption(value="once", label=approve_once, description="Run this exact command once."),
                ]
                if self._allow_task_reuse:
                    options.append(
                        FormOption(
                            value="task",
                            label=approve_task,
                            description="Allow repeated checks on this exact command/scope/target in this task.",
                        )
                    )
                req = RpcUIRequest(
                    id=f"dbt-{self.generation}-{cmd}",
                    method="select",
                    title=f"Approve dbt {dbt_command}",
                    message=(
                        f"Run dbt {dbt_command} for {subject} on {self.destination.destination}?\n"
                        "dbt runs against saved project files. Project macros and hooks can write warehouse data."
                    ),
                    options=tuple(options),
                    approval=True,
                )
                reply = await self._ask_approval(req)
                choice = (reply or {}).get("value") if isinstance(reply, dict) else None
                if choice not in {"once", "task"}:
                    return {"ok": False, "queued": False, "error": "dbt command declined; nothing was executed."}
                if choice == "task":
                    self._approved_scopes.add(scope_key)
            review_guard()
            if dbt_command == "list":
                listed_nodes, total = await plan.list_nodes()
                return {
                    "ok": True,
                    "queued": False,
                    "completed": True,
                    "command": "list",
                    "scope": subject,
                    "target": self.destination.destination,
                    "status": "success",
                    "nodes": list(listed_nodes),
                    "total": total,
                }
            run_id = app.runs.start(
                prepare,
                label=f"AI dbt {dbt_command}",
                vars_override="",
                expected=plan,
                file_guard=None,
            )
            if run_id is None:
                raise DbtError("The workspace did not start the dbt command.")

            # Await real Runs completion so the OMP agent sees actual pass/fail node outcomes
            # and Runs releases its busy flag before the next repeated check or post-AI hook runs.
            task = app.runs._task
            if task is not None:
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    app.runs.cancel()
                    raise
                except Exception:
                    pass
            while app.runs.busy:
                await asyncio.sleep(0.01)
            # WorkspaceRuns may trigger an async _refresh_dbt_destination() at run end;
            # let it finish resolving before returning so back-to-back checks/hooks see the target.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 2.0
            while not getattr(app, "_destination_resolved", True) and loop.time() < deadline:
                await asyncio.sleep(0.01)

            record = app.runs.run_record(run_id)
            if record is None:
                return {
                    "ok": False,
                    "queued": True,
                    "run_id": run_id,
                    "command": dbt_command,
                    "scope": subject,
                    "status": "unknown",
                    "error": "Run finished but its record is no longer in the active workspace.",
                }
            nodes = [
                {
                    "unique_id": n.unique_id,
                    "status": n.status,
                    "reason": n.reason[:400] if n.reason else "",
                    "path": n.path,
                    "row": n.row,
                }
                for n in list(record.nodes.values())[:200]
            ]
            return {
                "ok": record.status == "success",
                "queued": True,
                "completed": True,
                "run_id": run_id,
                "command": dbt_command,
                "scope": subject,
                "target": record.target,
                "status": record.status,
                "exit_code": record.exit_code,
                "nodes": nodes,
                "messages": list(record.messages[-30:]),
            }
        except DbtError as exc:
            return {"ok": False, "queued": False, "error": str(exc)}
