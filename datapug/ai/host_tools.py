"""Thin DataPug host capability broker for OMP sessions.

Handles ONLY DataPug-owned state that does not exist as ordinary workspace files:
- Live database session inspection & bounded read-only checks (Postgres / DuckDB / D1)
- Unlinked scratch SQL query tabs and local `@param` reusable query functions

Filesystem edits, search, and shell/dbt commands run natively inside OMP.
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
from datapug.extensions import get_dbt_extension
from .catalog import index_metadata
from .client import CredentialEcho, reject_credentials
from .omp_rpc import HostToolResult, HostToolSpec

SCHEMA_PAGE_LIMIT = 262_144
INLINE_SCHEMA_TABLE_LIMIT = 30
MAX_RESULT_CHARS = 1_048_576
MAX_QUERY_CHARS = 524_288
CHAT_HISTORY_LIMIT = 10

HOST_SQL_TOOLS: tuple[str, ...] = (
    "read_current_sql",
    "edit_current_sql",
    "create_sql_page",
    "list_local_functions",
    "edit_function_draft",
    "save_local_function",
)
HOST_DB_TOOLS: tuple[str, ...] = (
    "inspect_schema",
    "refresh_schema",
    "validate_sql",
    "explain_query",
    "test_query",
    "sample_table",
    "profile_table",
    "read_query_history",
)
ALL_HOST_TOOLS: tuple[str, ...] = HOST_SQL_TOOLS + HOST_DB_TOOLS


@dataclass(frozen=True)
class FunctionDraftUpdate:
    name: str
    params: tuple[str, ...]
    param_types: tuple[str, ...]
    body: str
    description: str = ""
    arguments: str = ""


ReadSqlCallback = Callable[[], dict[str, Any]]
EditSqlCallback = Callable[[str, str], Awaitable[dict[str, Any]]]
CreatePageCallback = Callable[[str, str, str], Awaitable[dict[str, Any]]]
EditFunctionCallback = Callable[[FunctionDraftUpdate], Awaitable[dict[str, Any]]]
SaveFunctionCallback = Callable[[FnDef], Awaitable[tuple[bool, str]]]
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
    """Thin permission-gated DataPug host tool router for DB & scratch-SQL/function ops."""

    def __init__(
        self,
        *,
        session: Any,
        source: DataSource,
        source_key: str,
        generation_check: Callable[[], bool],
        credentials: tuple[str, ...] = (),
        allow_sql_tools: bool = True,
        allow_db_tools: bool = True,
        allowed_tools: frozenset[str] | None = None,
        read_current_sql_cb: ReadSqlCallback | None = None,
        edit_current_sql_cb: EditSqlCallback | None = None,
        create_sql_page_cb: CreatePageCallback | None = None,
        edit_function_draft_cb: EditFunctionCallback | None = None,
        save_function_cb: SaveFunctionCallback | None = None,
        refresh_schema_cb: RefreshSchemaCallback | None = None,
        on_receipt: Callable[[ToolReceipt], None] | None = None,
    ) -> None:
        self.session = session
        self.source = source
        self.source_key = source_key
        self._generation_check = generation_check
        self._credentials = credentials
        self.allow_sql_tools = allow_sql_tools
        self.allow_db_tools = allow_db_tools
        self._allowed_tools = allowed_tools
        self._read_current_sql_cb = read_current_sql_cb
        self._edit_current_sql_cb = edit_current_sql_cb
        self._create_sql_page_cb = create_sql_page_cb
        self._edit_function_draft_cb = edit_function_draft_cb
        self._save_function_cb = save_function_cb
        self._refresh_schema_cb = refresh_schema_cb
        self._on_receipt = on_receipt
        self._history_grant: int | None = (
            session.chat_history_grant(source_key) if hasattr(session, "chat_history_grant") else None
        )
        self.receipts: list[ToolReceipt] = []
        self.query_checks: dict[str, dict[str, Any]] = {}
        self.saved_functions: dict[str, FnDef] = {}
        self.in_flight_db_tasks: set[asyncio.Task[Any]] = set()
        self._cached_specs: list[HostToolSpec] | None = None

    def _source_valid(self) -> str | None:
        if not self._generation_check():
            return "The chat, source, provider or permissions changed; this tool call was revoked."
        current = self.session.sources.get(self.source.id) if hasattr(self.session, "sources") else self.source
        if current is not self.source:
            return "The active data source changed; start a fresh request."
        return None

    def _tool_permitted(self, name: str) -> bool:
        return self._allowed_tools is None or name in self._allowed_tools

    def tool_specs(self) -> list[HostToolSpec]:
        specs: list[HostToolSpec] = []
        if self.allow_sql_tools:
            sql_specs = [
                HostToolSpec(
                    "read_current_sql",
                    "Read the currently open SQL query tab or local function draft, plus dialect and server version.",
                    {"type": "object", "properties": {}},
                ),
                HostToolSpec(
                    "edit_current_sql",
                    "Update the active unlinked SQL query tab directly (with undo checkpoint; never executes SQL). Returns lexical and plan-only validation receipts.",
                    {
                        "type": "object",
                        "properties": {
                            "sql": {"type": "string"},
                            "description": {"type": "string"},
                        },
                        "required": ["sql"],
                    },
                ),
                HostToolSpec(
                    "create_sql_page",
                    "Create a new named SQL query tab in the workspace (never executes SQL).",
                    {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "sql": {"type": "string"},
                            "description": {"type": "string"},
                        },
                        "required": ["title", "sql"],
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
                    "edit_function_draft",
                    "Update the local function editor form fields (name, typed params, SQL body, description) as an unsaved draft only.",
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
                    "save_local_function",
                    "Persist a source-scoped local @param query function definition (never executes SQL).",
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
            ]
            specs.extend(s for s in sql_specs if self._tool_permitted(s.name))
        if self.allow_db_tools:
            db_specs = [
                HostToolSpec(
                    "inspect_schema",
                    "Inspect permitted cached table/column/index/FK metadata for the active source. Pass `table` or `tables` for full details, or omit for a summary (inline columns included for small schemas).",
                    {
                        "type": "object",
                        "properties": {
                            "table": {"type": "string"},
                            "tables": {"type": "array", "items": {"type": "string"}, "maxItems": 32},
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
            ]
            if self.source.dialect == "postgres" and self.session.ai_test_queries:
                db_specs.append(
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
            specs.extend(s for s in db_specs if self._tool_permitted(s.name))
        self._cached_specs = specs
        return specs

    def _record(self, tool: str, ok: bool, summary: str, data: dict[str, Any] | None = None) -> None:
        rec = ToolReceipt(tool=tool, ok=ok, summary=summary, data=data or {})
        self.receipts.append(rec)
        if self._on_receipt is not None:
            self._on_receipt(rec)

    def _encode_result(self, tool: str, payload: dict[str, Any], *, is_error: bool = False) -> HostToolResult:
        if is_error and tool == "explain_query":
            payload["explained"] = False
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
        allowed_names = {s.name for s in (self._cached_specs if self._cached_specs is not None else self.tool_specs())}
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
        except ValueError as exc:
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
        # Virtual scratch SQL & local function tools
        if name == "read_current_sql":
            if self._read_current_sql_cb is not None:
                return self._read_current_sql_cb()
            return {
                "dialect": self.source.dialect,
                "server_version": self.source.server_version or "disconnected",
                "sql": "",
            }
        if name == "edit_current_sql":
            sql = str(args["sql"])
            desc = str(args.get("description") or "")
            if not sql.strip():
                return {"error": "SQL text must be nonempty."}
            if len(sql) > MAX_QUERY_CHARS:
                return {"error": f"SQL exceeds {MAX_QUERY_CHARS:,} characters."}
            check = await self._validate_sql({"sql": sql})
            if self._edit_current_sql_cb is None:
                return {"error": "No editable scratch SQL tab is open; for dbt project files use native edit/write tools."}
            updated = await self._edit_current_sql_cb(sql, desc)
            return {**updated, "validation": check}
        if name == "create_sql_page":
            title = str(args.get("title") or "").strip()[:120]
            sql = str(args["sql"])
            desc = str(args.get("description") or "")
            if not title:
                return {"error": "Provide a nonempty title for the new SQL query tab."}
            if not sql.strip():
                return {"error": "SQL text must be nonempty."}
            if len(sql) > MAX_QUERY_CHARS:
                return {"error": f"SQL exceeds {MAX_QUERY_CHARS:,} characters."}
            check = await self._validate_sql({"sql": sql})
            if self._create_sql_page_cb is None:
                return {"error": "Creating SQL query tabs is unavailable in this view."}
            created = await self._create_sql_page_cb(title, sql, desc)
            return {**created, "validation": check}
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
        if name in {"edit_function_draft", "save_local_function"}:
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
            if name == "edit_function_draft":
                if self._edit_function_draft_cb is None:
                    return {"error": "Open a function draft to edit its fields, or use save_local_function."}
                return await self._edit_function_draft_cb(
                    FunctionDraftUpdate(
                        name=fn.name,
                        params=fn.params,
                        param_types=fn.param_types,
                        body=fn.body,
                        description=fn.doc,
                        arguments=arguments,
                    )
                )
            if self._save_function_cb is None:
                return {"saved": False, "error": "Saving local functions is unavailable in this context."}
            saved, msg = await self._save_function_cb(fn)
            if not saved:
                return {"saved": False, "error": msg or "Function save declined."}
            self.saved_functions[fn.name] = fn
            return {"saved": True, "name": fn.name, "note": msg or "Saved function definition without executing SQL."}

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
            if self._refresh_schema_cb is None:
                return {"refreshed": False, "error": "Live schema refresh is unavailable in this session."}
            err = await self._refresh_schema_cb()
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
        return {"error": f"Unknown host tool: {name}"}

    def _current_functions(self) -> dict[str, FnDef]:
        functions = self.session.functions_for(self.source.id)
        return functions | self.saved_functions if self.saved_functions else functions

    def _table_detail_record(self, table_name: str, entry: dict[str, Any], *, query: str = "", offset: int = 0) -> tuple[dict[str, Any], int | None]:
        cols = [
            {"name": c.name, "type": c.type}
            for c in entry["columns"]
            if not query or query in c.name.casefold()
        ]
        page_cols = cols[offset : offset + 200]
        next_offset = offset + 200 if offset + 200 < len(cols) else None
        record: dict[str, Any] = {
            "name": table_name,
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
        return record, next_offset

    def _inspect_schema(self, args: dict[str, Any]) -> dict[str, Any]:
        table_name = args.get("table")
        raw_tables = args.get("tables")
        query = str(args.get("query") or "").strip().casefold()
        offset = max(0, int(args.get("offset") or 0))
        datasets = self.source.datasets
        tables: list[dict[str, Any]] = []
        next_offset: int | None = None

        requested: list[str] = []
        if isinstance(table_name, str) and table_name.strip():
            requested.append(table_name.strip())
        if isinstance(raw_tables, list):
            for item in raw_tables[:32]:
                if isinstance(item, str) and item.strip() and item.strip() not in requested:
                    requested.append(item.strip())

        if requested:
            budget = 0
            for idx, name in enumerate(requested):
                entry = datasets.get(name)
                if entry is None:
                    continue
                rec, col_next = self._table_detail_record(name, entry, query=query, offset=offset if len(requested) == 1 else 0)
                size = len(json.dumps(rec, ensure_ascii=False))
                if tables and budget + size > SCHEMA_PAGE_LIMIT:
                    next_offset = idx
                    break
                tables.append(rec)
                budget += size
                if len(requested) == 1:
                    next_offset = col_next
        else:
            matches = [
                (name, entry)
                for name, entry in datasets.items()
                if not query or query in name.casefold() or any(query in c.name.casefold() for c in entry["columns"])
            ]
            include_inline_cols = len(matches) <= INLINE_SCHEMA_TABLE_LIMIT
            budget = 0
            for idx in range(offset, len(matches)):
                name, entry = matches[idx]
                if include_inline_cols:
                    item: dict[str, Any] = {
                        "name": name,
                        "column_count": len(entry["columns"]),
                        "columns": [
                            {"name": c.name, "type": c.type}
                            for c in entry["columns"][:80]
                        ],
                    }
                    if len(entry["columns"]) > 80:
                        item["columns_truncated"] = True
                    if entry.get("foreign_keys"):
                        item["foreign_keys"] = [
                            {"columns": list(fk.columns), "target": fk.target_table, "target_columns": list(fk.target_columns)}
                            for fk in entry["foreign_keys"][:16]
                        ]
                else:
                    item = {"name": name, "column_count": len(entry["columns"])}
                size = len(json.dumps(item, ensure_ascii=False))
                if tables and budget + size > SCHEMA_PAGE_LIMIT:
                    next_offset = idx
                    break
                tables.append(item)
                budget += size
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
            return {"valid": False, "error": f"SQL exceeds {MAX_QUERY_CHARS:,} characters."}
        if "parameters" in args and args["parameters"] is not None:
            names, kinds = _parse_fn_params(list(args["parameters"]))
            try:
                validate_function(FnDef(name="draft", params=names, param_types=kinds, body=sql), self._current_functions(), dialect=self.source.dialect)
            except SqlError as exc:
                return {"valid": False, "error": str(exc), "scope": "lexical/template-only"}
            return {"valid": True, "scope": "lexical/template-only", "prepared": False}
        if args.get("dbt_file") or ("{{" in sql or "{%" in sql):
            dbt_ext = get_dbt_extension()
            if dbt_ext is None:
                return {"valid": False, "error": "dbt Jinja validation requires the datapug-dbt extension.", "scope": "dbt-jinja-offline"}
            error = dbt_ext.validate_dbt_sql_error(sql, self.source.dialect, dbt_file=bool(args.get("dbt_file", True)))
            if error is not None:
                return {"valid": False, "error": error, "scope": "dbt-jinja-offline"}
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
        task.add_done_callback(self.in_flight_db_tasks.discard)
        return await asyncio.shield(task)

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
