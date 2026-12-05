"""Generate the contents of one user-named dbt file for review, never publication."""
from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from dataclasses import dataclass, replace

from datapug.ai import client
from datapug.ai.dbt_create import creation_blocks
from datapug.ai.dbt_models import model_guidance, project_default_model
from datapug.ai.dbt_validation import JINJA_GUIDANCE, validate_dbt_sql
from datapug.dbt import DbtError
from datapug.dbt_create import ArtifactKind
from datapug.dbt_files import file_revision
from datapug.dbt_index import DbtIndex, template_calls, template_declarations
from datapug.dbt_preferences import DbtPreferences

_DEFAULT_PREFERENCES = DbtPreferences()
_INSTRUCTIONS = {
    "model": "Write the complete model query, using dbt ref() or source() for the inputs specified.",
    "test": "Write a singular SQL data test: select failing rows; zero rows means the test passes. "
            "Do not return a generic test block or YAML properties.",
    "macro": "Write a reusable Jinja macro with a macro declaration, arguments and matching endmacro. "
             "Use the filename stem for the macro name unless the prompt specifies another.",
}


@dataclass(frozen=True)
class ArtifactAttachment:
    unique_id: str
    call: str
    columns: tuple[tuple[str, str], ...]
    revisions: tuple[str, ...]


def artifact_attachment(index: DbtIndex, key: str, *, share_columns: bool) -> ArtifactAttachment | None:
    if not key:
        return None
    item = index.resources.get(key)
    if item is None or item.kind not in {"model", "source"}:
        raise DbtError("The selected model or source changed. Choose it again.")
    if item.kind == "source":
        args, kwargs = (item.source, item.name), {}
        kind = "source"
        identity = f"source.{item.package}.{item.source}.{item.name}"
    else:
        args, kwargs = (item.package, item.name), {"version": item.version} if item.version else {}
        kind = "ref"
        identity = f"model.{item.package}.{item.name}" + (f".v{item.version}" if item.version else "")
    if index.resolve(kind, args, kwargs) != item:
        raise DbtError("The selected resource is ambiguous in this project.")
    arguments = [repr(arg) for arg in args] + [f"{name}={value!r}" for name, value in kwargs.items()]
    revisions = tuple(file_revision(index.read(path)) for path in dict.fromkeys((item.path, item.properties_path)) if path)
    columns = tuple((col.name, col.type) for col in item.columns[:128]) if share_columns else ()
    return ArtifactAttachment(identity, f"{kind}({', '.join(arguments)})", columns, revisions)


def check_artifact_references(index: DbtIndex, sql: str, key: str) -> None:
    attached = False
    for call in template_calls(sql, strict=True):
        if call.dynamic:
            continue
        target = index.resolve(call.kind, call.args, call.kwargs)
        if target is None:
            row = sql.count("\n", 0, call.start) + 1
            raise DbtError(f"Line {row}: missing or ambiguous literal {call.kind}({', '.join(map(repr, call.args))}).")
        attached |= target.key == key
    if key and not attached:
        raise DbtError("The draft does not reference the selected model or source.")


async def generate_dbt_artifact(config: client.AIConfig, kind: ArtifactKind, path: str, prompt: str,
                                dialect: str, *, preferences: DbtPreferences = _DEFAULT_PREFERENCES,
                                attachment: ArtifactAttachment | None = None,
                                on_usage: client.UsageCallback | None = None) -> str:
    """Return complete SQL/Jinja only after the configured provider finishes its turn."""
    if not prompt.strip() or len(prompt) > 64_000:
        raise client.AIError("Enter a prompt of up to 64,000 characters.")
    guide = (f"Draft a single dbt {kind} for the user's chosen project-relative path. " + _INSTRUCTIONS[kind]
             + " Return only the contents of that file in one sql fence, without metadata, paths, "
               "companion files or instructions. You cannot run SQL, dbt, or tools. " + JINJA_GUIDANCE)
    if kind == "model":
        guide += "\n" + model_guidance(preferences)
    context: dict[str, object] = {"path": path, "dialect": dialect, "prompt": prompt}
    if attachment is not None:
        guide += " Use the attached resource via its supplied call. Only the listed columns are known."
        context["selected_resource"] = {"unique_id": attachment.unique_id, "call": attachment.call,
                                        "known_columns": [{"name": name, "type": dtype} for name, dtype in attachment.columns]}
    messages = [{"role": "system", "content": guide},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)}]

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
