"""Generate the contents of one user-named dbt file for review, never publication."""
from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from dataclasses import replace

from pugtui.ai import client
from pugtui.ai.dbt_create import creation_blocks
from pugtui.ai.dbt_models import model_guidance, project_default_model
from pugtui.ai.dbt_validation import JINJA_GUIDANCE, validate_dbt_sql
from pugtui.dbt import DbtError
from pugtui.dbt_create import ArtifactKind
from pugtui.dbt_index import template_declarations
from pugtui.dbt_preferences import DbtPreferences

_DEFAULT_PREFERENCES = DbtPreferences()
_INSTRUCTIONS = {
    "model": "Write the complete model query, using dbt ref() or source() for the inputs specified.",
    "test": "Write a singular SQL data test: select failing rows; zero rows means the test passes. "
            "Do not return a generic test block or YAML properties.",
    "macro": "Write a reusable Jinja macro with a macro declaration, arguments and matching endmacro. "
             "Use the filename stem for the macro name unless the prompt specifies another.",
}


async def generate_dbt_artifact(config: client.AIConfig, kind: ArtifactKind, path: str, prompt: str,
                                dialect: str, *, preferences: DbtPreferences = _DEFAULT_PREFERENCES,
                                on_usage: client.UsageCallback | None = None) -> str:
    """Return complete SQL/Jinja only after the configured provider finishes its turn."""
    if not prompt.strip() or len(prompt) > 64_000:
        raise client.AIError("Enter a prompt of up to 64,000 characters.")
    guide = (f"Draft a single dbt {kind} for the user's chosen project-relative path. " + _INSTRUCTIONS[kind]
             + " Return only the contents of that file in one sql fence, without metadata, paths, "
               "companion files or instructions. You cannot run SQL, dbt, or tools. " + JINJA_GUIDANCE)
    if kind == "model":
        guide += "\n" + model_guidance(preferences)
    messages = [{"role": "system", "content": guide}, {"role": "user", "content": json.dumps({
        "path": path, "dialect": dialect, "prompt": prompt,
    }, ensure_ascii=False)}]

    async def no_tools(_name: str, _arguments: dict) -> str:
        raise client.AIError("File generation does not allow tools.")

    size = 0
    try:
        # A partial answer must never become the editable draft, even on timeout.
        async with asyncio.timeout(config.timeout):
            async with aclosing(client.run_turn(replace(config, max_attempts=1), messages, [], no_tools,
                                                on_usage=on_usage)) as events:
                async for event in events:
                    if event.kind == "text":
                        size += len(event.text)
                        if size > 65_536:
                            raise client.AIError("The generated file exceeds the 64,000-character limit.")
    except TimeoutError:
        raise client.AIError("File generation timed out. No draft was produced.") from None

    try:
        metadata, sql, yaml = creation_blocks(messages[-1]["content"])
    except DbtError:
        raise client.AIError("Expected one complete SQL code block for the selected file.") from None
    if metadata or yaml is not None or not sql or not sql.strip():
        raise client.AIError("Expected one complete SQL code block for the selected file.")
    if any(ord(c) < 32 and c not in "\r\n\t" or c == "\x7f" for c in sql):
        raise client.AIError("The generated file contains invalid control characters.")
    try:
        validate_dbt_sql(sql, dialect)
        declarations = template_declarations(sql)
        if kind == "macro" and not any(item.kind == "macro" for item in declarations):
            raise client.AIError("The generated file does not define a dbt macro.")
        if kind != "macro" and declarations:
            raise client.AIError(f"Expected a {kind} query, not a Jinja block declaration.")
        if kind == "model" and not preferences.config_header:
            sql = project_default_model(sql, "", prompt, dialect)
            if not sql.strip():
                raise client.AIError("The generated model has no query body.")
    except DbtError as exc:
        raise client.AIError(str(exc)) from None
    return sql
