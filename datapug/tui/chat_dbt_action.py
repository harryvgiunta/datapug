"""Review one request-local dbt action, then hand its exact plan to workspace Runs."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from datapug import dbt_run
from datapug.ai.context import AIQuestion, AIQuestionOption
from datapug.dbt import DbtError

if TYPE_CHECKING:
    from datapug.ai.dbt import DbtAIContext
    from .ai import AIChat, AIChats, AITarget


_CHAT_DBT_COMMANDS: dict[str, Literal["run", "build", "compile", "test", "debug"]] = {
    "run": "run",
    "build": "build",
    "compile": "compile",
    "test": "test",
    "debug": "debug",
}


class ChatDbtAction:
    def __init__(self, manager: AIChats, chat: AIChat, target: AITarget, context: DbtAIContext, generation: int):
        self.manager, self.chat, self.target, self.context = manager, chat, target, context
        self.generation = generation
        self.destination = manager.app._destination_target
        self.destination_revision = manager.app._destination_request
        self.permission_revision = manager.session.ai_execution_permission_revision
        self.runtime = manager.session.dbt_runtime_path
        self.reviewed = False

    async def review(self, command: str, scope: str, selection: str) -> dict:
        if self.reviewed:
            return {'queued': False, 'error': 'This turn already reviewed a dbt command. Send a new request.'}
        manager, chat, target = self.manager, self.chat, self.target
        app, session = manager.app, manager.session
        path = target.dbt_file[1] if target.dbt_file and scope == 'current' else ''

        def guard():
            if (manager.closing or app._closing or manager.chats.get(chat.id) is not chat or chat.closed
                    or chat.context is not self.context or chat.generation != self.generation
                    or not manager._provider_current(chat) or self.context._workspace_error()
                    or app._destination_request != self.destination_revision
                    or app._destination_target != self.destination or session.dbt_runtime_path != self.runtime
                    or app._ai_target() != target):
                raise DbtError('The chat, editor, workspace or target changed. Send a fresh dbt request.')
            if not session.ai_test_queries:
                raise DbtError('Enable Test AI Queries in AI settings before requesting dbt execution.')
            if command in {'run', 'build', 'test'} and not session.ai_allow_query_execution:
                raise DbtError('Enable Run read-only test queries in AI settings, then review the dbt command separately.')
            if session.ai_execution_permission_revision != self.permission_revision:
                raise DbtError('AI execution permissions changed. Send a fresh dbt request.')
            if self.destination is None:
                raise DbtError('Select a resolved dbt target before requesting execution from chat.')
            session.check_dbt_dispatch(self.destination)
            if path and app._active_dbt_draft().dirty:
                raise DbtError('Save the current model before requesting dbt execution.')

        def prepare(_vars: str):
            if target.dbt_settings is None:
                raise DbtError('Select a resolved dbt target before requesting execution from chat.')
            dbt_command = _CHAT_DBT_COMMANDS.get(command)
            if dbt_command is None:
                raise DbtError('Choose dbt run, build, compile, test or debug.')
            plan = dbt_run.prepare_chat_dbt_run(target.dbt_home, target.dbt_settings, dbt_command, scope=scope,
                                                selection=selection, current_path=path, runtime_path=self.runtime)
            if plan.target != self.destination or (
                path and target.dbt_file is not None and plan.source_revision != target.dbt_file[2]
            ):
                raise DbtError('The saved model or destination changed. Review it and send a new request.')
            return replace(plan, dispatch_guard=guard)

        def review_guard():
            guard()
            if error := manager._mutation_guard(chat, self.generation):
                raise DbtError(error)
            if not app._dbt_action_allowed(f'AI dbt {command}'):
                raise DbtError('The workspace is busy or unavailable. Send a fresh request when it is ready.')

        try:
            review_guard()
            plan = await asyncio.to_thread(prepare, '')
            review_guard()
            label = f'Queue dbt {command}'
            subject = 'whole project' if scope == 'project' else path or plan.selector
            self.reviewed = True
            answer = await manager._ask_user(chat, self.generation, AIQuestion(
                f'Queue dbt {command} for {subject} on {self.destination.destination}? '
                'This uses saved project files. dbt can connect to the target; project macros and hooks can write data.',
                (AIQuestionOption('Cancel', 'Do not start dbt.'), AIQuestionOption(label, 'Start this command once.')), 0))
            if answer != label:
                return {'queued': False, 'error': 'dbt command declined; nothing was queued.'}
            review_guard()
            run_id = app.runs.start(prepare, label=f'AI dbt {command}', vars_override='', expected=plan, file_guard=None)
            if run_id is None:
                raise DbtError('The workspace did not queue the dbt command.')
            return {'queued': True, 'run_id': run_id, 'command': command, 'scope': subject}
        except DbtError as exc:
            return {'queued': False, 'error': str(exc)}
