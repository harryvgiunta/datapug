"""Generic permission-gated host capability broker for OMP sessions.

Every model-reachable file, virtual-draft, database, dbt and shell operation
routes through HostToolBroker, enforcing source identity, cancellation
generation, live disclosure/execution grants, CredentialEcho screening, and
non-blocking bounded DB access.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from itertools import islice
import json
from typing import Any

from datapug.engine import (
    DataSource,
    EngineError,
    execute_sql,
    explain_sql,
    prepare_sql,
    sample_rows,
    transaction_open,
)
from datapug.sql import (
    FnDef,
    SqlError,
    format_parameters,
    is_identifier,
    parse_sql,
    validate_function,
)
from .catalog import index_metadata
from .client import CredentialEcho, reject_credentials
from .dbt_validation import DbtJinjaError, validate_dbt_sql
from .omp_rpc import HostToolResult, HostToolSpec
from .overlay import OverlayError, StagedFunctionDraft, WorkspaceOverlay
from .sandbox import SandboxRunner

SCHEMA_PAGE_LIMIT = 262_144
MAX_RESULT_CHARS = 1_048_576
MAX_QUERY_CHARS = 524_288
CHAT_HISTORY_LIMIT = 10

DbtRunnerCallback = Callable[[str, str, str], Awaitable[dict[str, Any]]]
SaveFunctionApprover = Callable[[StagedFunctionDraft], Awaitable[tuple[bool, str]]]
RefreshSchemaCallback = Callable[[], Awaitable[str | None]]


def _parse_fn_params(raw_params: list[Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    names: list[str] = []
    kinds: list[str] = []
    for entry in raw_params:
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            kind = str(entry.get("kind") or "expression").strip().lower()
        elif isinstance(entry, str):
            text = entry.strip()
            if ":" in text:
                name, _, kind = text.partition(":")
                name, kind = name.strip(), kind.strip().lower()
            else:
                name, kind = text, "expression"
        else:
            raise ValueError("Invalid function parameter entry.")
        if not is_identifier(name):
            raise ValueError(f"Invalid function parameter name: {name!r}")
        if kind not in {"expression", "identifier", "relation"}:
            raise ValueError(f"Invalid function parameter kind: {kind!r}")
        if name in names:
            raise ValueError(f"Duplicate function parameter: {name!r}")
        names.append(name)
        kinds.append(kind)
    return tuple(names), tuple(kinds)


@dataclass
class ToolReceipt:
    tool: str
    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)


class HostToolBroker:
    """Authoritative DataPug tool router for one OMP agent task."""

    def __init__(
        self,
        *,
        session: Any,
        source: DataSource,
        source_key: str,
        overlay: WorkspaceOverlay,
        sandbox: SandboxRunner,
        generation_check: Callable[[], bool],
        credentials: tuple[str, ...] = (),
        allow_file_tools: bool = True,
        allow_db_tools: bool = True,
        allow_dbt_tools: bool = False,
        allow_shell_tool: bool = False,
        dbt_runner: DbtRunnerCallback | None = None,
        save_function_approver: SaveFunctionApprover | None = None,
        refresh_schema_callback: RefreshSchemaCallback | None = None,
        on_receipt: Callable[[ToolReceipt], None] | None = None,
    ) -> None:
        self.session = session
        self.source = source
        self.source_key = source_key
        self.overlay = overlay
        self.sandbox = sandbox
        self._generation_check = generation_check
        self._credentials = credentials
        self.allow_file_tools = allow_file_tools
        self.allow_db_tools = allow_db_tools
        self.allow_dbt_tools = allow_dbt_tools
        self.allow_shell_tool = allow_shell_tool
        self._dbt_runner = dbt_runner
        self._save_function_approver = save_function_approver
        self._refresh_schema_callback = refresh_schema_callback
        self._on_receipt = on_receipt
        self._history_grant: int | None = (
            session.chat_history_grant(source_key) if hasattr(session, "chat_history_grant") else None
        )
        self.receipts: list[ToolReceipt] = []
        self.query_checks: dict[str, dict[str, Any]] = {}
        self.saved_functions: dict[str, FnDef] = {}
        self.in_flight_db_tasks: set[asyncio.Task[Any]] = set()

    def _source_valid(self) -> str | None:
        if not self._generation_check():
            return "The chat, source, provider or permissions changed; this tool call was revoked."
        current = self.session.sources.get(self.source.id) if hasattr(self.session, "sources") else self.source
        if current is not self.source:
            return "The active data source changed; start a fresh request."
        return None

    def tool_specs(self) -> list[HostToolSpec]:
        specs: list[HostToolSpec] = []
        if self.allow_file_tools and self.overlay.dbt_enabled:
            specs.extend([
                HostToolSpec(
                    "list_files",
                    "List authorized project files (respects .dbtignore and secret exclusions).",
                    {
                        "type": "object",
                        "properties": {
                            "prefix": {"type": "string"},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 10000},
                        },
                    },
                ),
                HostToolSpec(
                    "read_file",
                    "Read an authorized project file (returns staged/unsaved editor draft when newer than disk; CSVs are header-only unless raw data granted).",
                    {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "offset": {"type": "integer", "minimum": 0},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 1000000},
                        },
                        "required": ["path"],
                    },
                ),
                HostToolSpec(
                    "search_files",
                    "Search authorized project files (includes staged edits and live unsaved editor drafts).",
                    {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "regex": {"type": "boolean"},
                            "glob": {"type": "string"},
                            "max_matches": {"type": "integer", "minimum": 1, "maximum": 2000},
                        },
                        "required": ["query"],
                    },
                ),
                HostToolSpec(
                    "write_file",
                    "Stage a new file or full file replacement in the isolated overlay (never mutates host disk until Apply).",
                    {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                            "create_only": {"type": "boolean"},
                        },
                        "required": ["path", "content"],
                    },
                ),
                HostToolSpec(
                    "edit_file",
                    "Apply one exact unique text replacement to a file in the isolated overlay (never mutates host disk until Apply).",
                    {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                        },
                        "required": ["path", "old_text", "new_text"],
                    },
                ),
                HostToolSpec(
                    "delete_file",
                    "Stage deleting a project file in the isolated overlay.",
                    {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                ),
                HostToolSpec(
                    "move_file",
                    "Stage moving/renaming a project file in the isolated overlay without overwriting an occupied destination.",
                    {
                        "type": "object",
                        "properties": {
                            "source": {"type": "string"},
                            "destination": {"type": "string"},
                        },
                        "required": ["source", "destination"],
                    },
                ),
            ])
        if self.allow_file_tools:
            specs.extend([
                HostToolSpec(
                    "read_current_sql",
                    "Read the currently open SQL query page or function body draft and its dialect/version.",
                    {"type": "object", "properties": {}},
                ),
                HostToolSpec(
                    "stage_sql_page",
                    "Stage a proposed native SQL edit for the current page (omit title) or a named query page (provide title) for Apply/review.",
                    {
                        "type": "object",
                        "properties": {
                            "sql": {"type": "string"},
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                        },
                        "required": ["sql"],
                    },
                ),
                HostToolSpec(
                    "list_local_functions",
                    "List source-scoped reusable local query functions (@param templates, not server-installed routines).",
                    {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                ),
                HostToolSpec(
                    "stage_function_draft",
                    "Stage proposed local function form fields (name, typed params, SQL body, description) as an unsaved draft only.",
                    {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "parameters": {"type": "array", "items": {"type": "string"}},
                            "body": {"type": "string"},
                            "description": {"type": "string"},
                            "arguments": {"type": "string"},
                        },
                        "required": ["name", "parameters", "body"],
                    },
                ),
                HostToolSpec(
                    "request_save_function",
                    "Request explicit user approval to persist a source-scoped local function definition (never executes SQL).",
                    {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "parameters": {"type": "array", "items": {"type": "string"}},
                            "body": {"type": "string"},
                            "description": {"type": "string"},
                        },
                        "required": ["name", "parameters", "body"],
                    },
                ),
            ])
        if self.allow_db_tools:
            specs.extend([
                HostToolSpec(
                    "inspect_schema",
                    "Inspect permitted cached table/column/index/FK metadata for the active source (never reconnects or reads user rows).",
                    {
                        "type": "object",
                        "properties": {
                            "table": {"type": "string"},
                            "query": {"type": "string"},
                            "offset": {"type": "integer", "minimum": 0},
                        },
                    },
                ),
                HostToolSpec(
                    "refresh_schema",
                    "Refresh live catalog metadata for the connected source (requires Share schema metadata permission; never reads user rows).",
                    {"type": "object", "properties": {}},
                ),
                HostToolSpec(
                    "validate_sql",
                    "Validate SQL offline (lexical/template/Jinja) and, when connected and SQL validation is enabled, run a plan-only server check.",
                    {
                        "type": "object",
                        "properties": {
                            "sql": {"type": "string"},
                            "parameters": {"type": "array", "items": {"type": "string"}},
                            "dbt_file": {"type": "boolean"},
                        },
                        "required": ["sql"],
                    },
                ),
                HostToolSpec(
                    "test_query",
                    "Execute one read-only SQL query with bounded rows/timeout (requires Allow read-only SQL execution; rows included only if Allow Sample Data is enabled).",
                    {
                        "type": "object",
                        "properties": {"sql": {"type": "string"}},
                        "required": ["sql"],
                    },
                ),
                HostToolSpec(
                    "sample_table",
                    "Return an opt-in bounded unordered sample from an exact registered table (requires schema + sample permissions).",
                    {
                        "type": "object",
                        "properties": {
                            "table": {"type": "string"},
                            "columns": {"type": "array", "items": {"type": "string"}, "maxItems": 200},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                        },
                        "required": ["table"],
                    },
                ),
                HostToolSpec(
                    "profile_table",
                    "Return an opt-in bounded non-exhaustive column profile (null/distinct counts from sample) on a registered table.",
                    {
                        "type": "object",
                        "properties": {
                            "table": {"type": "string"},
                            "columns": {"type": "array", "items": {"type": "string"}, "maxItems": 200},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                        },
                        "required": ["table", "columns"],
                    },
                ),
                HostToolSpec(
                    "read_query_history",
                    f"Read or filter only the {CHAT_HISTORY_LIMIT} newest SQL entries in this workspace "
                    "(requires Allow Query History in Chat).",
                    {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                ),
            ])
            if self.source.dialect == "postgres" and self.session.ai_test_queries:
                specs.append(
                    HostToolSpec(
                        "explain_query",
                        "Run PostgreSQL EXPLAIN (FORMAT JSON, ANALYZE FALSE) on one read-only query (plan estimate only, no rows read; requires SQL validation permission).",
                        {
                            "type": "object",
                            "properties": {"sql": {"type": "string"}},
                            "required": ["sql"],
                            "additionalProperties": False,
                        },
                    )
                )
        if self.allow_dbt_tools and self._dbt_runner is not None and self.overlay.dbt_enabled:
            specs.append(
                HostToolSpec(
                    "run_dbt",
                    "Request explicit user approval to execute a focused dbt command on the resolved target and await real sanitized pass/fail receipts.",
                    {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "enum": ["list", "compile", "run", "build", "test", "debug"]},
                            "selection": {"type": "string"},
                            "scope": {"type": "string", "enum": ["selection", "current", "project"]},
                        },
                        "required": ["command"],
                    },
                )
            )
        if self.allow_shell_tool and self.sandbox.mode in {"sandbox", "trusted_host"}:
            desc = (
                "Run a bounded command inside the isolated Tier 2 container sandbox over the staged workspace overlay."
                if self.sandbox.mode == "sandbox"
                else "Run a command in Tier 3 Trusted Host mode (scrubbed provider credentials; host code is uncontained)."
            )
            specs.append(
                HostToolSpec(
                    "run_command",
                    desc,
                    {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string"},
                            "timeout": {"type": "integer", "minimum": 1, "maximum": 3600},
                        },
                        "required": ["command"],
                    },
                )
            )
        return specs

    def _record(self, tool: str, ok: bool, summary: str, data: dict[str, Any] | None = None) -> None:
        rec = ToolReceipt(tool=tool, ok=ok, summary=summary, data=data or {})
        self.receipts.append(rec)
        if self._on_receipt is not None:
            self._on_receipt(rec)

    def _encode_result(self, tool: str, payload: dict[str, Any], *, is_error: bool = False) -> HostToolResult:
        try:
            reject_credentials(payload, self._credentials)
        except CredentialEcho:
            return HostToolResult(
                json.dumps({"error": "Tool output contained a configured credential and was withheld."}),
                is_error=True,
            )
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > MAX_RESULT_CHARS:
            text = text[: MAX_RESULT_CHARS - 64] + ' ... [truncated by DataPug host tool limit]"}'
        return HostToolResult(text=text, is_error=is_error)

    async def execute(self, request_id: str, tool_name: str, args: dict[str, Any]) -> HostToolResult:
        del request_id
        if err := self._source_valid():
            return self._encode_result(tool_name, {"error": err}, is_error=True)
        try:
            reject_credentials(args, self._credentials)
        except CredentialEcho:
            return self._encode_result(tool_name, {"error": "Tool arguments contained a configured credential."}, is_error=True)
        allowed_names = {s.name for s in self.tool_specs()}
        if tool_name not in allowed_names:
            if tool_name == "explain_query":
                reason = (
                    "explain_query is only available on PostgreSQL sources."
                    if self.source.dialect != "postgres"
                    else "Validate proposed SQL is disabled in Settings → Data & Execution Permissions."
                )
                return self._encode_result(tool_name, {"explained": False, "error": reason}, is_error=True)
            return self._encode_result(tool_name, {"error": f"Tool '{tool_name}' is not enabled for this task."}, is_error=True)
        try:
            result = await self._dispatch(tool_name, args)
        except asyncio.CancelledError:
            raise
        except (OverlayError, ValueError) as exc:
            self._record(tool_name, False, str(exc))
            return self._encode_result(tool_name, {"error": str(exc)}, is_error=True)
        except Exception:
            self._record(tool_name, False, "Host tool execution failed.")
            return self._encode_result(tool_name, {"error": f"Host tool '{tool_name}' failed; driver/internal details withheld."}, is_error=True)
        if err := self._source_valid():
            return self._encode_result(tool_name, {"error": err}, is_error=True)
        is_err = bool(result.get("error"))
        self._record(tool_name, not is_err, str(result.get("error") or result.get("status") or "ok"), result)
        return self._encode_result(tool_name, result, is_error=is_err)

    async def _dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        # Overlay file tools
        if name == "list_files":
            files = self.overlay.list_files(str(args.get("prefix") or ""), limit=int(args.get("limit") or 2000))
            return {"files": files, "count": len(files)}
        if name == "read_file":
            return self.overlay.read_file(
                str(args["path"]), offset=int(args.get("offset") or 0), limit=int(args.get("limit") or 262_144)
            )
        if name == "search_files":
            matches = self.overlay.search_files(
                str(args["query"]),
                regex=bool(args.get("regex", False)),
                glob=str(args.get("glob") or ""),
                max_matches=int(args.get("max_matches") or 500),
            )
            return {"matches": matches, "count": len(matches)}
        if name == "write_file":
            staged = self.overlay.write_file(
                str(args["path"]), str(args["content"]), create_only=bool(args.get("create_only", False))
            )
            return {"staged": True, "path": staged.path, "is_new": staged.is_new, "staged_count": len(self.overlay.staged_files)}
        if name == "edit_file":
            staged = self.overlay.edit_file(str(args["path"]), str(args["old_text"]), str(args["new_text"]))
            return {"staged": True, "path": staged.path, "staged_count": len(self.overlay.staged_files)}
        if name == "delete_file":
            staged = self.overlay.delete_file(str(args["path"]))
            return {"staged": True, "path": staged.path, "deleted": True}
        if name == "move_file":
            deleted, created = self.overlay.move_file(str(args["source"]), str(args["destination"]))
            return {"staged": True, "source": deleted.path, "destination": created.path}

        # Virtual draft & function tools
        if name == "read_current_sql":
            return {
                "dialect": self.source.dialect,
                "server_version": self.source.server_version or "disconnected",
                "sql": self.overlay.staged_sql if self.overlay.staged_sql is not None else self.overlay.current_sql,
                "function_draft": self.overlay.current_function,
            }
        if name == "stage_sql_page":
            sql = str(args["sql"])
            title = str(args.get("title") or "")
            desc = str(args.get("description") or "")
            # Check offline lexical validity before staging (warnings kept transparent)
            fns = {**self._current_functions()}
            doc = parse_sql(sql, fns, dialect=self.source.dialect)
            staged_q = self.overlay.stage_sql_page(sql, title=title, description=desc)
            return {
                "staged": True,
                "title": staged_q.title or "Current query",
                "lexical_valid": not bool(doc.errors),
                "lexical_error": f"line {doc.errors[0].line}: {doc.errors[0].message}" if doc.errors else None,
            }
        if name == "list_local_functions":
            q = str(args.get("query") or "").casefold()
            items = [
                {
                    "name": fn.name,
                    "description": fn.doc[:1000],
                    "parameters": format_parameters(fn).split(", ") if fn.params else [],
                    "body": fn.body[:6000],
                }
                for fn in self._current_functions().values()
                if q in (fn.name + " " + fn.doc).casefold()
            ][:20]
            return {"functions": items}
        if name in {"stage_function_draft", "request_save_function"}:
            fn_name = str(args["name"]).strip()
            names, kinds = _parse_fn_params(list(args.get("parameters") or []))
            body = str(args["body"])
            desc = str(args.get("description") or "")
            arguments = str(args.get("arguments") or "")
            fn = FnDef(name=fn_name, params=names, param_types=kinds, body=body, doc=desc)
            try:
                validate_function(fn, self._current_functions(), dialect=self.source.dialect)
            except SqlError as exc:
                return {"error": str(exc)}
            draft = self.overlay.stage_function_draft(
                name=fn.name,
                params=list(fn.params),
                param_types=list(fn.param_types),
                body=fn.body,
                description=fn.doc,
                arguments=arguments,
                save_requested=(name == "request_save_function"),
            )
            if name == "stage_function_draft":
                return {"staged": True, "name": draft.name, "saved": False}
            if self._save_function_approver is None:
                return {"staged": True, "saved": False, "note": "Proposed function save awaits manual Save function approval in chat."}
            approved, msg = await self._save_function_approver(draft)
            if not approved:
                return {"saved": False, "error": msg or "Function save declined by user."}
            self.saved_functions[fn.name] = fn
            return {"saved": True, "name": fn.name}

        # Database inspection & check tools
        if name == "inspect_schema":
            if not self.session.ai_allow_schema_refreshes:
                return {"error": "Share schema metadata is turned off in Settings → Data & Execution Permissions."}
            return self._inspect_schema(args)
        if name == "refresh_schema":
            if not self.session.ai_allow_schema_refreshes:
                return {"error": "Share schema metadata is turned off in Settings → Data & Execution Permissions."}
            if self.source.con is None:
                return {"error": "Source is disconnected; cannot refresh live schema."}
            if self._refresh_schema_callback is None:
                return {"refreshed": False, "error": "Live schema refresh is unavailable in this session."}
            err = await self._refresh_schema_callback()
            if err:
                return {"refreshed": False, "error": err}
            return {"refreshed": True, "table_count": len(self.source.datasets)}
        if name == "validate_sql":
            return await self._validate_sql(args)
        if name == "explain_query":
            if not self.session.ai_test_queries:
                return {"explained": False, "error": "Validate proposed SQL is disabled in Settings → Data & Execution Permissions."}
            if set(args) - {"sql"}:
                return {"explained": False, "error": "explain_query accepts only 'sql' (ANALYZE is always FALSE)."}
            return await self._explain_query(str(args["sql"]))
        if name == "test_query":
            if not self.session.ai_test_queries or not self.session.ai_allow_query_execution:
                return {
                    "executed": False,
                    "error": "Allow read-only SQL execution (and Validate proposed SQL) must be enabled in Settings → Data & Execution Permissions.",
                }
            return await self._check_query(str(args["sql"]), execute=True)
        if name == "sample_table":
            return await self._sample_table(
                str(args["table"]),
                args.get("columns"),
                int(args.get("limit") or self.session.ai_config.sample_rows),
            )
        if name == "profile_table":
            return await self._profile_table(
                str(args["table"]),
                list(args["columns"]),
                int(args.get("limit") or self.session.ai_config.sample_rows),
            )
        if name == "read_query_history":
            if self._history_grant is None or self.session.chat_history_grant(self.source_key) != self._history_grant:
                return {"error": "Allow Query History in Chat is off or was revoked for this workspace."}
            q = str(args.get("query") or "").casefold()
            recent = islice(self.session.history_for(self.source_key), CHAT_HISTORY_LIMIT)
            return {
                "source": self.source.id,
                "history": [
                    {"document": e.doc[:24_000], "rows": e.rows, "at": e.at}
                    for e in recent if not q or q in e.doc.casefold()
                ],
            }
        if name == "run_dbt":
            assert self._dbt_runner is not None
            return await self._dbt_runner(
                str(args["command"]),
                str(args.get("selection") or ""),
                str(args.get("scope") or "selection"),
            )
        if name == "run_command":
            outcome = await self.sandbox.run_command(
                str(args["command"]),
                timeout=int(args["timeout"]) if args.get("timeout") is not None else None,
            )
            return {
                "mode": self.sandbox.mode,
                "exit_code": outcome.exit_code,
                "stdout": outcome.stdout,
                "stderr": outcome.stderr,
                "timed_out": outcome.timed_out,
                "truncated": outcome.truncated,
                "changed_files": list(outcome.changed_files),
                "limiting_resource": outcome.limiting_resource,
            }
        return {"error": f"Unknown host tool: {name}"}

    def _current_functions(self) -> dict[str, FnDef]:
        base: dict[str, FnDef] = {}
        if hasattr(self.session, "fns_for"):
            base.update(self.session.fns_for(self.source.id))
        base.update(self.saved_functions)
        return base

    def _inspect_schema(self, args: dict[str, Any]) -> dict[str, Any]:
        table_name = args.get("table")
        query = str(args.get("query") or "").strip().casefold()
        offset = max(0, int(args.get("offset") or 0))
        datasets = self.source.datasets
        tables: list[dict[str, Any]] = []
        next_offset: int | None = None
        if not table_name:
            matches = [
                {"name": name, "column_count": len(entry["columns"])}
                for name, entry in datasets.items()
                if not query or query in name.casefold() or any(query in c.name.casefold() for c in entry["columns"])
            ]
            budget = 0
            for idx in range(offset, len(matches)):
                item = matches[idx]
                size = len(json.dumps(item, ensure_ascii=False))
                if tables and budget + size > SCHEMA_PAGE_LIMIT:
                    next_offset = idx
                    break
                tables.append(item)
                budget += size
        elif (entry := datasets.get(str(table_name))) is not None:
            cols = [
                {"name": c.name, "type": c.type}
                for c in entry["columns"]
                if not query or query in c.name.casefold()
            ]
            page_cols = cols[offset : offset + 200]
            if offset + 200 < len(cols):
                next_offset = offset + 200
            record: dict[str, Any] = {
                "name": str(table_name),
                "description": str(entry.get("doc") or "")[:512],
                "columns": page_cols,
                "column_count": len(entry["columns"]),
                "foreign_keys": [
                    {"columns": list(fk.columns), "target": fk.target_table, "target_columns": list(fk.target_columns)}
                    for fk in entry.get("foreign_keys", ())[:32]
                ],
            }
            if self.source.dialect == "postgres":
                record.update(
                    kind=entry.get("kind", "table"),
                    partition_parent=entry.get("partition_parent"),
                    **index_metadata(entry.get("indexes", ())),
                )
            tables.append(record)
        return {
            "source": self.source.id,
            "dialect": self.source.dialect,
            "server_version": self.source.server_version or "disconnected",
            "connected": self.session.source_connected(self.source.id) if hasattr(self.session, "source_connected") else (self.source.con is not None),
            "metadata_cache_info": self.session.schema_cache_info(self.source.id) if hasattr(self.session, "schema_cache_info") else "",
            "tables": tables,
            "next_offset": next_offset,
        }

    async def _validate_sql(self, args: dict[str, Any]) -> dict[str, Any]:
        sql = str(args["sql"])
        if len(sql) > MAX_QUERY_CHARS:
            return {"valid": False, "error": "SQL exceeds 64,000 characters."}
        if "parameters" in args and args["parameters"] is not None:
            names, kinds = _parse_fn_params(list(args["parameters"]))
            try:
                validate_function(FnDef(name="draft", params=names, param_types=kinds, body=sql), self._current_functions(), dialect=self.source.dialect)
            except SqlError as exc:
                return {"valid": False, "error": str(exc), "scope": "lexical/template-only"}
            return {"valid": True, "scope": "lexical/template-only", "prepared": False}
        if args.get("dbt_file") or ("{{" in sql or "{%" in sql):
            try:
                validate_dbt_sql(sql, self.source.dialect, dbt_file=bool(args.get("dbt_file", True)))
            except DbtJinjaError as exc:
                return {"valid": False, "error": str(exc), "scope": "dbt-jinja-offline"}
            return {"valid": True, "scope": "dbt-jinja-offline", "prepared": False}
        doc = parse_sql(sql, self._current_functions(), dialect=self.source.dialect)
        if doc.errors:
            return {"valid": False, "error": f"line {doc.errors[0].line}: {doc.errors[0].message}", "scope": "lexical/template-only"}
        if self.session.ai_test_queries and self.source.con is not None and len(doc.statements) == 1:
            check = await self._check_query(sql, execute=False)
            return {"valid": bool(check.get("prepared")), **check, "scope": "server-plan-only"}
        return {
            "valid": True,
            "prepared": False,
            "scope": "lexical/template-only",
            "note": "Offline lexical/template check only; server syntax/types not validated.",
        }

    async def _run_db_shielded(self, fn: Callable[[], Any]) -> Any:
        task = asyncio.create_task(asyncio.to_thread(fn))
        self.in_flight_db_tasks.add(task)
        try:
            return await asyncio.shield(task)
        finally:
            task.add_done_callback(self.in_flight_db_tasks.discard)

    async def _check_query(self, sql: str, *, execute: bool) -> dict[str, Any]:
        if not sql.strip() or len(sql) > MAX_QUERY_CHARS:
            return {"executed": False, "error": f"Supply one query of at most {MAX_QUERY_CHARS:,} characters."}
        if self.source.con is None:
            return {"executed": False, "error": "Source is disconnected; reconnect it first."}
        if transaction_open(self.source):
            return {"executed": False, "error": "Finish the open transaction before testing queries."}
        doc = parse_sql(sql, self._current_functions(), dialect=self.source.dialect)
        if doc.errors:
            return {"executed": False, "error": f"line {doc.errors[0].line}: {doc.errors[0].message}"}
        if len(doc.statements) != 1:
            return {"executed": False, "error": "Test one read-only statement at a time."}
        limit = int(self.session.ai_config.sample_rows)
        timeout = min(float(self.session.ai_config.timeout), 300.0)
        stmt = doc.statements[0]
        try:
            if not execute:
                await self._run_db_shielded(lambda: prepare_sql(self.source, stmt, timeout=timeout))
                res: dict[str, Any] = {"prepared": True, "executed": False}
                self.query_checks[sql] = res
                return res
            raw = await self._run_db_shielded(
                lambda: execute_sql(self.source, stmt, max_rows=limit, readonly=True, timeout=timeout)
            )
        except EngineError as exc:
            return {"executed": False, "error": str(exc)}
        except Exception:
            return {"executed": False, "error": "Database check failed; driver details withheld."}
        if not self._generation_check() or self.session.sources.get(self.source.id) is not self.source:
            return {"executed": False, "error": "Active source changed while checking SQL."}
        if not self.session.ai_test_queries or (execute and not self.session.ai_allow_query_execution):
            return {"executed": False, "error": "SQL validation/execution permission was disabled while checking."}
        rows = raw["rows"][:limit]
        res = {
            "executed": True,
            "row_count": len(rows),
            "has_rows": bool(rows),
            "limit": limit,
            "columns": raw["columns"][:500],
            "note": "Bounded read-only execution check (not a total row count).",
        }
        if self.session.ai_allow_sample_data:
            res["rows"] = [[v[:4000] if isinstance(v, str) else v for v in row[:500]] for row in rows]
        else:
            res["note"] += " Row values withheld: Allow Sample Data is off."
        self.query_checks[sql] = {k: v for k, v in res.items() if k not in {"rows", "columns"}}
        return res

    async def _explain_query(self, sql: str) -> dict[str, Any]:
        if self.source.dialect != "postgres":
            return {"explained": False, "error": "explain_query is only available on PostgreSQL sources."}
        if not sql.strip() or len(sql) > MAX_QUERY_CHARS:
            return {"explained": False, "error": f"Supply one query of at most {MAX_QUERY_CHARS:,} characters."}
        if self.source.con is None:
            return {"explained": False, "error": "Source is disconnected."}
        if transaction_open(self.source):
            return {"explained": False, "error": "Finish the open transaction before inspecting query plans."}
        doc = parse_sql(sql, self._current_functions(), dialect=self.source.dialect)
        if doc.errors:
            return {"explained": False, "error": f"line {doc.errors[0].line}: {doc.errors[0].message}"}
        if len(doc.statements) != 1:
            return {"explained": False, "error": "Explain one read-only query at a time."}
        timeout = min(float(self.session.ai_config.timeout), 300.0)
        stmt = doc.statements[0]
        try:
            result = await self._run_db_shielded(lambda: explain_sql(self.source, stmt, timeout=timeout))
        except EngineError as exc:
            return {"explained": False, "error": str(exc)}
        except Exception:
            return {"explained": False, "error": "Query planning failed; driver details withheld."}
        if not self._generation_check() or self.session.sources.get(self.source.id) is not self.source:
            return {"explained": False, "error": "Active source changed while planning."}
        if not self.session.ai_test_queries:
            return {"explained": False, "error": "Validate proposed SQL was disabled while planning."}
        if result["truncated"]:
            return {"explained": False, "truncated": True, "error": "Plan exceeded output limit and was withheld in full."}
        return {
            "explained": True,
            "analyze": False,
            "plan": result["plan"],
            "note": "Estimated plan only (ANALYZE FALSE); no rows were read.",
        }

    async def _sample_table(self, table: str, projection: list[str] | None, limit: int) -> dict[str, Any]:
        if not self.session.ai_allow_schema_refreshes or not self.session.ai_allow_sample_data:
            return {"error": "Both Share schema metadata and Allow Sample Data must be enabled to sample table rows."}
        if self.source.con is None:
            return {"error": "Source is disconnected."}
        if transaction_open(self.source):
            return {"error": "Finish the open transaction before sampling rows."}
        entry = self.source.datasets.get(table)
        if entry is None:
            return {"error": f"Table '{table}' is not registered in this source."}
        registered = [c.name for c in entry["columns"]]
        cols = registered[:500] if projection is None else list(projection)
        if any(c not in registered for c in cols):
            return {"error": "Projection columns must be exact registered column names."}
        capped = max(1, min(int(limit), int(self.session.ai_config.sample_rows), 1000))
        raw = await self._run_db_shielded(lambda: sample_rows(self.source, table, cols, capped))
        if not self.session.ai_allow_sample_data or not self.session.ai_allow_schema_refreshes:
            return {"error": "Sample or schema permission was revoked while reading."}
        return {
            "table": table,
            "columns": raw["columns"],
            "rows": [[v[:4000] if isinstance(v, str) else v for v in row] for row in raw["rows"][:capped]],
            "note": f"Unordered bounded sample (at most {capped} rows; never exhaustive).",
        }

    async def _profile_table(self, table: str, columns: list[str], limit: int) -> dict[str, Any]:
        sample = await self._sample_table(table, columns[:200], limit)
        if "error" in sample:
            return sample
        rows = sample["rows"]
        cols = sample["columns"]
        profile: dict[str, dict[str, Any]] = {}
        for idx, col in enumerate(cols):
            vals = [row[idx] for row in rows if idx < len(row)]
            nulls = sum(v is None for v in vals)
            non_null = [v for v in vals if v is not None]
            distinct = len({repr(v) for v in non_null})
            profile[col] = {
                "sampled_rows": len(vals),
                "null_count": nulls,
                "distinct_non_null": distinct,
            }
        return {
            "table": table,
            "sampled_rows": len(rows),
            "columns": profile,
            "note": "Non-exhaustive profile computed from bounded sample only; never proof of uniqueness or exhaustive values.",
        }
