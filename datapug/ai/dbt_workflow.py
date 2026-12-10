"""Request-local, evidence-bound multi-file dbt authoring. Never saves or runs dbt."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from jinja2 import Environment, TemplateSyntaxError, nodes

from datapug.ai.context import AIProposal, _tool
from datapug.ai.dbt_yaml import DraftReader
from datapug.ai.dbt_workflow_contract import EDITS_SCHEMA, PLAN_SCHEMA, workflow_payload
from datapug.ai.dbt_workflow_sql import grain_signature, incremental_variants, proof_index_sql, protected_sections, this_relation
from datapug.dbt import DbtError
from datapug.dbt_analysis import analyze_file, documentation_projection
from datapug.dbt_create import project_file_destination
from datapug.dbt_edits import DbtDraft
from datapug.dbt_files import DbtFile, DbtFiles
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_index import DbtIndex, _yaml_document, template_calls
from datapug.dbt_source_edits import plan_source_table, validate_source_bindings
from datapug.dbt_workflow_yaml import merge_model_properties, merge_source_columns
from datapug.sql import SchemaContext, TableDef, relation_parts

if TYPE_CHECKING:
    from datapug.ai.dbt import DbtAIContext

_TEXT = {"type": "string"}
_OFFSET = {"type": "integer", "minimum": 0, "maximum": 2**31 - 1}
_MAX_FILES = 512
_MAX_TEXT = 2 * 1024 * 1024
_MAX_FILE = 128_000
_PAGE = 12_000
_JINJA = Environment()

WORKFLOW_TOOLS = (
    _tool("discover_dbt_project", "Opt into a planned multi-model workflow (requires plan_dbt_workflow and "
          "stage_dbt_workflow for file edits). Read-only project inventory, layout, local DAG and macros. "
          "Paginated; no execution. Do not call for single-file edits or adding sources to the open SQL "
          "model—use stage_dbt_source and a SQL proposal instead. Invoke for multi-model greenfield, "
          "propagation or refactor requests.", {"offset": _OFFSET}),
    _tool("read_dbt_project", "Read an exact discovered project file (SQL, YAML, config or macro), with pagination.",
          {"path": _TEXT, "offset": _OFFSET}, ("path",)),
    _tool("inspect_dbt_model", "Inspect exact model name, known output columns, upstream/downstream and unknown evidence.",
          {"name": _TEXT, "offset": _OFFSET}, ("name",)),
    _tool("refresh_dbt_schema", "Capture live catalog metadata once for this workflow, requiring Allow Schema Refreshes. "
          "Never reconnects or reads user rows. Inspecting a table also performs this prerequisite automatically.", {}),
    _tool("inspect_dbt_table", "Inspect one unambiguous SQL relation name, for example raw.customers or "
          "\"raw\".\"customers\". Refreshes the live catalog once if needed; refuses disconnected cached evidence. "
          "Returns its canonical name, columns, indexes and foreign keys. Continue with next_offset.",
          {"table": _TEXT, "offset": _OFFSET}, ("table",)),
    _tool("profile_dbt_table", "Opt-in bounded unordered sample, never proof of uniqueness or exhaustive values. "
          "Requires schema and sample permissions. Exact registered names only. Continue with next_offset "
          "as offset and the same table/columns/limit; continuation does not resample.",
          {"table": _TEXT, "columns": {"type": "array", "items": _TEXT, "maxItems": 20},
           "limit": {"type": "integer", "minimum": 1, "maximum": 100}, "offset": _OFFSET}, ("table", "columns")),
    _tool("plan_dbt_workflow", "Present a structured plan before staging. Each physical path occurs ONCE. "
          "Properties/source file entries contain only kind, path, action; model.schema_path links models to shared YAML. "
          "Do not put model/models/columns in a properties file entry. Physical inputs require live metadata.",
          {"plan": PLAN_SCHEMA}, ("plan",)),
    _tool("stage_dbt_workflow", "Stage a batch atomically in the reviewed dependency order. New SQL uses sql; "
          "existing SQL uses exact edits. Supply one properties operation per model, with columns and tests. "
          "Omit optional data_type unless evidenced. Nothing is saved or executed.",
          {"edits": EDITS_SCHEMA}, ("edits",)),
)
WORKFLOW_TOOL_NAMES = frozenset(t["function"]["name"] for t in WORKFLOW_TOOLS)
WORKFLOW_GUIDE = """For arbitrary multi-model work, opt in with discover_dbt_project. Do not classify the
user's words with a keyword rule. Discover/read relevant config, SQL, source/properties YAML, macros,
and both DAG directions first. Refresh live metadata before physical/source-input changes; metadata is
permission-guarded. Profiling is opt-in, bounded, never exhaustive. Unknown schemas remain unknown.
Follow discovered project naming and custom model paths rather than inventing conventions. For new
staging layers use stg_* models one-to-one with raw tables and light cleaning only. Build intermediate
and mart models at explicit business-entity grains using ref joins, explicit projections and clean,
reusable CTEs; centralize shared logic rather than duplicating filters and transformations. Reuse the
project's discovered staging/sources YAML location and configured sources default, not an arbitrary root.
Call plan_dbt_workflow with a structured plan object, never a JSON-encoded string. files is a file
inventory: ONE entry per physical path. Properties/source entries contain ONLY kind, path and action.
Several model entries may share schema_path; do not duplicate the YAML path or add model/models/columns
to its file entry. Content belongs in stage_dbt_workflow's structured edits array after the plan.
Optional non_null lists intended non-null join/business/timestamp columns independently of grain keys.
Model entries also require name (filename stem), layer, grain (human description), keys (column names),
materialization, depends_on (model names or 'source:logical_source.table'), columns (exact ordered output
names), schema_path (a planned properties file), warnings (strings). Optional drops (old column names),
renames (old:new), grain_change (boolean), protected_changes (boolean) require breaking warnings.
Include downstream model/property files when modifying an existing model, even if their SQL is retained.
List source declarations separately in sources:[{path,schema,table,catalog}], where catalog is the exact
registered physical table name; existing local sources may instead omit catalog. Source paths must be
planned source/properties files. Use source tool receipts' logical names, not guessed physical names.
Every changed model needs complete output properties coverage and evidence-based tests. keys declare
intended not-null grain, not observed uniqueness; unique is supported only for a single-column grain.
Relationships require a real ref/source target and an evidenced target column. accepted_values needs
declared/catalog values or actual sampled values with an explicit non-exhaustive warning in the plan.
These tests are proposed assertions, not claims that data passed. Never invent inputs or macro names.
Use a native date literal for a fixed date. Parameterized text needs a literal var default and
SQL quotes around dbt.escape_single_quotes(value | string); use an explicit | int for numeric vars.
Do not substitute a string var as bare SQL, an identifier or a relation.
Stage with one structured edits array to conserve tool rounds. The IDE orders sources, upstream and
downstream models, then properties. A properties operation has kind, model and columns; its path comes
from schema_path. Omit optional data_type on calculations without a known type. Existing SQL must use
unique exact replacements; preserve comments, config, macros and incremental regions unless
protected_changes is explicitly planned.
New SQL must explicitly project columns, not SELECT *. Declare drops/renames and grain changes, with
downstream impact and incremental full-refresh/backfill warnings. A failed batch stages nothing; correct
the identified edit and resubmit the batch without replanning unless the contract changes. No final SQL fence is needed.
Apply saves files. Only the user's configured post-apply hooks may run dbt afterward. Do not ask for
verification or choose hooks. Repair only planned files through normal review, at most three rounds.
If validation remains unsuccessful, report exact pending/failed checks without claiming readiness.
"""

# Compare type identities, not broad lint families (integer and bigint are different contracts).
_PG_TYPE_ALIASES = {"int": "integer", "int4": "integer", "int8": "bigint", "int2": "smallint",
                    "bool": "boolean", "decimal": "numeric", "float8": "double precision", "float4": "real",
                    "varchar": "character varying", "timestamp with time zone": "timestamptz",
                    "timestamp without time zone": "timestamp", "time with time zone": "timetz",
                    "time without time zone": "time"}


def _same_type(declared: str, actual: str, dialect: str) -> bool:
    if declared == actual:
        return True
    # Do not fold quoted identifiers, user-defined modifiers, or their contents.
    if not all(s and s.isascii() and all(c.isalnum() or c in ' (),[]_.' for c in s) for s in (declared, actual)):
        return False
    left, right = declared.lower(), actual.lower()
    if dialect == 'postgres':
        return _PG_TYPE_ALIASES.get(left, left) == _PG_TYPE_ALIASES.get(right, right)
    return left == right


def _string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1024 or any(ord(c) < 32 for c in value):
        raise DbtError(f"{label} must be a nonempty bounded string without control characters.")
    return value


def _strings(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 256:
        raise DbtError(f"{label} must be a bounded string list.")
    result = tuple(_string(v, label) for v in value)
    if len(set(result)) != len(result):
        raise DbtError(f"{label} contains duplicate names.")
    return result


@dataclass(frozen=True)
class PlannedFile:
    kind: str
    path: str
    action: str
    name: str = ""
    layer: str = ""
    grain: str = ""
    keys: tuple[str, ...] = ()
    non_null: tuple[str, ...] = ()
    materialization: str = ""
    depends_on: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()
    schema_path: str = ""
    warnings: tuple[str, ...] = ()
    drops: tuple[str, ...] = ()
    renames: tuple[tuple[str, str], ...] = ()
    grain_change: bool = False
    protected_changes: bool = False


@dataclass(frozen=True)
class PlannedSource:
    path: str
    schema: str
    table: str
    catalog: str = ""


@dataclass(frozen=True)
class WorkflowPlan:
    files: tuple[PlannedFile, ...]
    sources: tuple[PlannedSource, ...]
    order: tuple[str, ...]


class DbtWorkflow:
    def __init__(self, context: DbtAIContext, read_file: DraftReader, draft_paths: Iterable[str] = (),
                 review_files: Callable[[], tuple[DraftReader, Iterable[str]]] | None = None,
                 occupied: Iterable[str] = ()) -> None:
        self.context = context
        self._reader = read_file
        self._draft_paths = tuple(draft_paths)
        self._review_files = review_files
        self._occupied = tuple(occupied)
        self.active = False
        self.drafts: dict[str, DbtDraft] = {}
        self.plan: WorkflowPlan | None = None
        self.progress = ""
        self.plan_text = ""
        self._project: DbtFiles | None = None
        self._index: DbtIndex | None = None
        self._inventory: tuple[str, ...] = ()
        self._before: dict[str, DbtFile] = {}
        self._disk: dict[str, DbtFile] = {}
        self._read_paths: set[str] = set()
        self._read_ends: dict[str, int] = {}
        self._schema_used = False
        self._sample_used = False
        self._schema: SchemaContext = SchemaContext()
        self._bindings: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._covered: set[str] = set()
        self._staged: set[str] = set()
        self._failed = ""
        self._last_batch = ""
        self._published: dict[str, DbtFile] = {}
        self._repairs = 0
        self._repair_feedback = ""
        self._live_refreshed = False
        self._profiles: dict[tuple[str, str], tuple[object, ...]] = {}
        self._profile_pages: dict[tuple, tuple[list[dict], dict]] = {}
        self._test_changes: dict[str, tuple[str, ...]] = {}
        self._written: set[str] = set()
        self._blocked_reason = ""
        self._live_connection = None

    @property
    def model_paths(self) -> tuple[str, ...]:
        return self.plan.order if self.plan else ()

    @property
    def brownfield(self) -> bool:
        return bool(self.plan and any(f.kind == "model" and f.action == "modify" for f in self.plan.files))

    def ensure_request_grants(self) -> None:
        if not self.active:
            return
        if error := self.context._project_error():
            raise DbtError(error)
        self._review_grants()

    def _review_grants(self) -> None:
        # Idle review must not invoke the provider request-generation guard.
        if self._blocked_reason:
            raise DbtError(self._blocked_reason)
        if self._live_refreshed:
            self._require_connection()
        if error := self.context._workspace_error():
            raise DbtError(error)
        for used, name in ((self._schema_used, "schema"), (self._sample_used, "sample_rows")):
            if used and self.context._read_permission_error(name):
                raise DbtError("Workflow evidence permission changed; start a new request.")

    def _permission(self, name: str) -> None:
        self.ensure_request_grants()
        if error := self.context._read_permission_error(name):
            raise DbtError(error)

    def _require_connection(self) -> None:
        if not self.context.session.source_connected(self.context.source_id):
            self._blocked_reason = ("The selected database is disconnected. Reconnect it in DataPug and send the workflow "
                                    "request again. Cached metadata cannot authorize further warehouse model changes.")
        elif self._live_refreshed and self.context.source.con is not self._live_connection:
            self._blocked_reason = "The database connection changed. Send a new workflow request to refresh its evidence."
        if self._blocked_reason:
            raise DbtError(self._blocked_reason)

    async def _live_catalog(self) -> None:
        self._permission("schema")
        self._require_connection()
        if self._live_refreshed:
            return
        if self.plan is not None:
            raise DbtError("Refresh live schema before planning physical inputs, not after staging starts.")
        connection = self.context.source.con
        try:
            await asyncio.to_thread(self.context.session.reload_schema, self.context.source)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._blocked_reason = "Live catalog refresh failed. Check the database connection and send a new workflow request."
            raise DbtError(self._blocked_reason) from None
        self._permission("schema")
        if self.context.source.con is not connection:
            self._blocked_reason = "The database connection changed during catalog refresh. Send a new workflow request."
            raise DbtError(self._blocked_reason)
        self._require_connection()
        self._schema_used, self._schema = True, self.context.session.schema
        self._live_connection = self.context.source.con
        self._live_refreshed = True

    def _catalog_table(self, name: str) -> TableDef:
        table = self._schema.table_by_name(name, dialect=self.context.source.dialect)
        if table is None:
            raise DbtError("No unambiguous catalog binding for that SQL relation. Use schema to find its qualified name; "
                           "quoted and unquoted spellings are accepted only when they identify the same physical table.")
        return table

    def _plan_uses_catalog(self, data: dict) -> bool:
        assert self._index is not None
        if data.get("sources"):
            return True
        for file in data["files"]:
            if file["kind"] != "model":
                continue
            names = [*file["depends_on"], *([file["name"]] if file["action"] == "modify" else [])]
            for name in names:
                if name.startswith("source:"):
                    return True
                resource = self._index.resolve("ref", (name,), {})
                if resource and any(dep.kind == "source" for dep in self._index.dependencies(resource.key, transitive=True)):
                    return True
        return False

    def _paths(self, project: DbtFiles, extra: Iterable[str]) -> tuple[str, ...]:
        ignored = DbtIgnore(project)
        paths = {p for p in project.ai_paths(ignore_directory=ignored.git_ignored) if not ignored.match_file(p)}
        for path in extra:
            if not project.is_ai_readable(path):
                continue
            project.editable_path(path)
            if not ignored.match_file(path):
                paths.add(path)
        if len(paths) > _MAX_FILES:
            raise DbtError("Project inventory exceeds the 512-file workflow limit; nothing was staged.")
        return tuple(sorted(paths))

    def _capture(self) -> None:
        project = DbtFiles(self.context.yaml.home)
        if project.config_error:
            raise DbtError("Fix dbt_project.yml before planning a workflow.")
        paths = self._paths(project, self._draft_paths)
        before, disk = {}, {}
        total = 0
        for path in paths:
            value = self._reader(project, path)
            total += len(value.text)
            if len(value.text) > _MAX_FILE or total > _MAX_TEXT:
                raise DbtError("Project evidence exceeds the workflow text budget; nothing was staged.")
            before[path], disk[path] = value, project.read(path, missing=True)
        index = DbtIndex(project, {p: v.text for p, v in before.items()},
                         dialect=self.context.source.dialect, include_artifact=False)
        if index.warnings:
            raise DbtError("Local project discovery is incomplete. Resolve project indexing diagnostics first.")
        self._project, self._index = project, index
        self._inventory, self._before, self._disk = paths, before, disk
        self.context.yaml.source_default = self.context.session.dbt_sources_path
        self.context.yaml.target_settings = self.context.session.dbt_target_settings(str(project.root), self.context.source_id)
        self.progress = "Discovered local project; no SQL executed and no files changed."

    def _page(self, records: list[dict], offset: int) -> dict:
        if type(offset) is not int or offset < 0:
            raise DbtError("Use a nonnegative integer offset.")
        page, size, end = [], 0, offset
        for record in records[offset:]:
            length = len(json.dumps(record, ensure_ascii=False))
            if length > _PAGE:
                raise DbtError("An evidence record exceeds the receipt budget; identifiers were not truncated.")
            if page and (size + length > _PAGE or len(page) >= 40):
                break
            page.append(record)
            size += length
            end += 1
        return {"items": page, "next_offset": end if end < len(records) else None}

    def _index_for(self, drafts: dict[str, DbtDraft] | None = None) -> DbtIndex:
        assert self._project is not None
        overlay = {p: f.text for p, f in self._before.items() if f.revision or f.text}
        overlay.update({p: d.text for p, d in (self.drafts if drafts is None else drafts).items()})
        return DbtIndex(self._project, overlay, dialect=self.context.source.dialect, include_artifact=False)

    def _proof_index(self, index: DbtIndex) -> DbtIndex:
        assert self._project is not None
        overlay = {p: f.text for p, f in self._before.items() if f.revision or f.text}
        overlay.update({p: index.read(p) for p in index.properties_paths})
        overlay.update({p: proof_index_sql(text, self.context.source.dialect) for p, text in index.sql_files()})
        return DbtIndex(self._project, overlay, dialect=self.context.source.dialect, include_artifact=False)

    def _projection(self, proof: DbtIndex, name: str, schema: SchemaContext):
        resource = proof.resolve("ref", (name,), {})
        if resource is None:
            raise DbtError("Model output binding is unresolved.")
        return documentation_projection(proof, resource, self.context.source.dialect, schema)

    def _fresh(self) -> None:
        self._review_grants()
        project = DbtFiles(self.context.yaml.home)
        reader, extras = self._review_files() if self._review_files else (self._reader, self._draft_paths)
        expected_paths = set(self._inventory) | {p for p, value in self._published.items() if value.revision}
        if set(self._paths(project, extras)) != expected_paths:
            raise DbtError("Project inventory changed (including added files); rediscover in a new request.")
        for path, original in self._before.items():
            expected = self._published.get(path, original)
            if reader(project, path) != expected:
                raise DbtError(f"{path} changed in an editor; request a new workflow.")
            if project.read(path, missing=True) != self._published.get(path, self._disk[path]):
                raise DbtError(f"{path} changed on disk; request a new workflow.")
        if self._schema_used and self.context.session.schema != self._schema:
            raise DbtError("Catalog evidence changed; request a new workflow.")

    async def call(self, name: str, args: dict) -> dict:
        self.ensure_request_grants()
        if error := self.context._project_error():
            raise DbtError(error)
        if name not in WORKFLOW_TOOL_NAMES:
            raise DbtError("Unknown workflow tool.")
        if name == "discover_dbt_project":
            self.active = True  # Failed discovery must not fall back to unplanned mutations.
            if self._index is None:
                self._capture()
            assert self._project is not None and self._index is not None
            records: list[dict] = [{"kind": "file", "path": p} for p in self._inventory]
            records.extend({"kind": "macro", "name": m.name, "package": m.package, "path": m.path}
                           for m in self._index.macros)
            records.extend({"kind": r.kind, "name": r.name, "source": r.source, "path": r.path,
                            "key": r.key, "upstream": list(self._index.upstream[r.key]),
                            "downstream": list(self._index.downstream[r.key])}
                           for r in self._index.resources.values())
            return {"project": self._project.name, "config_path": "dbt_project.yml",
                    "connected": self.context.session.source_connected(self.context.source_id),
                    "next_step": "Read project files, then inspect physical tables. Table inspection refreshes live metadata; "
                                 "a disconnected database must be reconnected in the IDE before planning physical inputs.",
                    "layout": {key: [p.relative_to(self._project.root).as_posix() for p in
                                     self._project.directories(key, default)] for key, default in
                               (("model-paths", "models"), ("macro-paths", "macros"), ("test-paths", "tests"))},
                    **self._page(records, args.get("offset", 0)), "read_only": True}
        if not self.active or self._index is None:
            raise DbtError("Discover the project successfully before using workflow tools.")
        if name == "read_dbt_project":
            path = _string(args.get("path"), "path")
            if path not in self._before:
                raise DbtError("Read an exact discovered path.")
            offset = args.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise DbtError("Use a nonnegative integer offset.")
            text = self.drafts[path].text if path in self.drafts else self._before[path].text
            end = min(len(text), offset + _PAGE)
            if offset <= self._read_ends.get(path, 0):
                self._read_ends[path] = max(self._read_ends.get(path, 0), end)
                if end == len(text):
                    self._read_paths.add(path)
            return {"path": path, "text": text[offset:end], "offset": offset,
                    "next_offset": end if end < len(text) else None}
        if name == "inspect_dbt_model":
            index = self._index_for()
            resource = index.resolve("ref", (_string(args.get("name"), "name"),), {})
            if resource is None:
                raise DbtError("Model name is unresolved or ambiguous.")
            schema = self._evidence_schema()
            fields, complete = self._projection(self._proof_index(index), resource.name, schema)
            records = [{"kind": "column", "name": f.column.name, "type": f.column.type,
                        "partial": getattr(f, "partial", False)} for f in fields]
            for direction in ("upstream", "downstream"):
                records.extend({"kind": direction, "key": dep.key, "path": dep.path}
                               for dep in index.dependencies(resource.key, direction=direction, transitive=True))
            return {"model": resource.name, "path": resource.path, "columns_complete": complete,
                    "unresolved_dependencies": bool(index.unresolved.get(resource.key)),
                    **self._page(records, args.get("offset", 0))}
        if name == "inspect_dbt_table":
            await self._live_catalog()
            schema = self._schema
            table = self._catalog_table(_string(args.get("table"), "table"))
            records = [{"kind": "column", "name": c.name, "type": c.type, "nullable": "unknown",
                        "declared_values": list(c.values) if c.values is not None else None} for c in table.columns]
            records.extend({"kind": "foreign_key", "columns": list(fk.columns), "target_table": fk.target_table,
                            "target_columns": list(fk.target_columns)} for fk in table.foreign_keys)
            records.extend({"kind": "index", "name": ix.name, "columns": list(ix.keys), "unique": ix.unique,
                            "primary": ix.primary, "valid": ix.valid, "partial": ix.partial} for ix in table.indexes)
            return {"table": table.name, "columns_complete": schema.has_complete_columns(table),
                    "refreshed_this_workflow": self._live_refreshed, **self._page(records, args.get("offset", 0))}
        if name == "refresh_dbt_schema":
            await self._live_catalog()
            return {**self.context._schema({}), "refreshed": True, "rows_read": False}
        if name == "profile_dbt_table":
            self._permission("sample_rows")
            await self._live_catalog()
            columns = _strings(args.get("columns"), "columns")
            limit = args.get("limit", min(20, self.context.sample_rows))
            if not columns or len(columns) > 20 or type(limit) is not int or not 1 <= limit <= min(100, self.context.sample_rows):
                raise DbtError("Use 1–20 columns and the configured bounded sample row limit.")
            table = _string(args.get("table"), "table")
            evidence = self._catalog_table(table)
            if not set(columns) <= {c.name for c in evidence.columns}:
                raise DbtError("Profile only evidenced column names from this table.")
            table = evidence.name
            key = (table, columns, limit)
            if "offset" in args:
                cached = self._profile_pages.get(key)
                if cached is None:
                    raise DbtError("Profile this exact table/projection first, then paginate its receipt.")
                return {**cached[1], **self._page(cached[0], args["offset"]), "cached": True}
            if key not in self._profile_pages and len(self._profile_pages) >= 16:
                raise DbtError("Workflow profiling is bounded to 16 table/projection samples.")
            result = await self.context._sample(table, limit, list(columns))
            self._permission("schema")
            self._permission("sample_rows")
            if "error" in result:
                raise DbtError(result["error"])
            self._schema_used, self._sample_used = True, True
            self._schema = self.context.session.schema
            records, profiles, candidates = [], {}, []
            rows = result["rows"]
            for position, column in enumerate(result["columns"]):
                values, nulls = [], 0
                for row in rows:
                    value = row[position]
                    if value is None:
                        nulls += 1
                    elif value not in values:
                        values.append(value)
                safe_values = [v for v in values if isinstance(v, (str, int, float, bool))
                               and (not isinstance(v, str) or len(v) < 128)]
                complete_values = len(values) <= 5 and len(safe_values) == len(values)
                if complete_values:
                    profiles[table, column] = tuple(values)
                if rows and not nulls and len(values) == len(rows):
                    candidates.append([column])
                datatype = next(c.type for c in evidence.columns if c.name == column)
                timestamp = datatype.lower().startswith(("timestamp", "date", "datetime"))
                comparable = values and all(type(v) is type(values[0]) for v in values)
                watermark = {"min": str(min(values)), "max": str(max(values))} if timestamp and comparable else None
                records.append({"column": column, "type": datatype, "sample_rows": len(rows), "null_count": nulls,
                                "distinct_non_null_count": len(values), "observed_values": safe_values[:5],
                                "observed_values_complete": complete_values, "timestamp_watermark": watermark})
            if len(columns) > 1 and rows and all(all(v is not None for v in row) for row in rows):
                if all(all(rows[n] != rows[m] for m in range(n)) for n in range(len(rows))):
                    candidates.append(list(columns))
            receipt = {"table": table, "sample_rows": len(rows),
                       "candidate_keys": candidates, "proof_of_uniqueness": False, "exhaustive_values": False,
                       "note": "Observed sample only; keys, values and watermarks are non-exhaustive candidates, not constraints."}
            page = self._page(records, 0)
            if len(json.dumps({**receipt, **page}, default=str)) > 24_000:
                raise DbtError("Profile receipt exceeds its byte budget; choose fewer columns.")
            self._profiles.update(profiles)
            self._profile_pages[key] = (records, receipt)
            return {**receipt, **page}
        if name == "plan_dbt_workflow":
            try:
                data = workflow_payload(args.get("plan"), PLAN_SCHEMA, "plan")
                if self._plan_uses_catalog(data):
                    await self._live_catalog()
                return self._make_plan(data)
            except DbtError as exc:
                self._failed = "The requested plan was not accepted: " + str(exc)
                raise
        try:
            result = self._stage_batch(args.get("edits"))
        except DbtError as exc:
            self._failed = "A requested staging batch failed: " + str(exc)
            raise
        return result

    def _evidence_schema(self) -> SchemaContext:
        if not self.context._read_permission_error("schema"):
            self._schema_used = True
            if self.plan is None:
                self._schema = self.context.session.schema
            return self._schema
        return SchemaContext(dialect=self.context.source.dialect)

    def _path(self, path: object) -> str:
        assert self._project is not None
        path = _string(path, "path")
        absolute = self._project.editable_path(path)
        canonical = absolute.relative_to(self._project.root).as_posix()
        if canonical != path or not self._project.is_ai_readable(canonical) or DbtIgnore(self._project).match_file(path):
            raise DbtError("Use a canonical, non-ignored project-relative dbt file path.")
        return path

    def _make_plan(self, data: dict) -> dict:
        if self.drafts or self._repairs:
            raise DbtError("The plan is frozen after staging; repair only its existing scope.")
        self._fresh()
        assert self._project is not None and self._index is not None
        project, index = self._project, self._index
        if "dbt_project.yml" not in self._read_paths:
            raise DbtError("Read dbt_project.yml before planning custom layout/configuration changes.")
        raw = data.get("files")
        if set(data) - {"files", "sources"} or not isinstance(raw, list) or not 1 <= len(raw) <= 64:
            raise DbtError("Plan needs 1–64 files and optional sources, without unknown fields.")
        files, sources = [], []
        new_before = {}
        model_names = set()
        for number, item in enumerate(raw):
            path = self._path(item.get("path"))
            if path in new_before or any(file.path == path for file in files):
                raise DbtError(f"plan.files[{number}].path duplicates {path}. List each physical file once; "
                               "multiple models share a YAML file through schema_path.")
            kind, action = item.get("kind"), item.get("action")
            if kind not in {"model", "properties", "source"} or action not in {"create", "modify"}:
                raise DbtError("Plan file kind/action is invalid.")
            before = self._before.get(path)
            if before is None:
                before = self._reader(project, path)
            exists = bool(before.revision or before.text)
            if exists != (action == "modify"):
                raise DbtError(f"{path}: action must match the existing file.")
            if exists:
                if path not in self._read_paths:
                    raise DbtError(f"Read all of {path} before planning modifications.")
                if before != self._disk[path]:
                    raise DbtError(f"{path} has unsaved candidate changes; save/reload before planning.")
            else:
                project_file_destination(project, path, model=kind == "model", occupied=self._occupied,
                                         model_subfolders=True)
                new_before[path] = before
            values = {"kind": kind, "path": path, "action": action}
            if kind == "model":
                for key in ("name", "layer", "grain", "materialization", "schema_path"):
                    values[key] = _string(item.get(key), key)
                if Path(path).suffix != ".sql" or values["name"] != Path(path).stem:
                    raise DbtError("Model names must match their .sql filename stem.")
                if values["name"] in model_names:
                    raise DbtError("Planned model names must be unique.")
                model_names.add(values["name"])
                for key in ("keys", "non_null", "depends_on", "columns", "warnings", "drops"):
                    values[key] = _strings(item.get(key, []), key)
                if not values["columns"] or not set((*values["keys"], *values["non_null"])) <= set(values["columns"]):
                    raise DbtError("Plan explicit output columns and keys/non_null assertions drawn from them.")
                renames = item.get("renames", {})
                if not isinstance(renames, dict) or len(renames) > 256:
                    raise DbtError("renames must map old column names to new column names.")
                values["renames"] = tuple((_string(k, "rename"), _string(v, "rename")) for k, v in renames.items())
                for key in ("grain_change", "protected_changes"):
                    if type(item.get(key, False)) is not bool:
                        raise DbtError(f"{key} must be a boolean.")
                    values[key] = item.get(key, False)
                if (values["drops"] or values["renames"] or values["grain_change"] or values["protected_changes"]) and not values["warnings"]:
                    raise DbtError("Breaking/protected changes require explicit warnings in the reviewed plan.")
                if action == "create" and index.resolve("ref", (values["name"],), {}) is not None:
                    raise DbtError("A planned new model collides with an existing ref name.")
                if action == "modify":
                    owner = index.resolve("ref", (values["name"],), {})
                    if owner is None or owner.path != path:
                        raise DbtError("Existing model binding is ambiguous or does not match its path.")
            elif Path(path).suffix not in {".yml", ".yaml"}:
                raise DbtError("Properties/source files must be YAML.")
            files.append(PlannedFile(**values))
        by_path = {f.path: f for f in files}
        if len(by_path) != len(files) or not model_names:
            raise DbtError("Plan distinct paths and at least one model.")
        raw_sources = data.get("sources", [])
        if not isinstance(raw_sources, list) or len(raw_sources) > 64:
            raise DbtError("Use a bounded sources list.")
        schema = self._evidence_schema()
        for item in raw_sources:
            if not isinstance(item, dict) or set(item) - {"path", "schema", "table", "catalog"}:
                raise DbtError("Invalid planned source fields.")
            source = PlannedSource(
                _string(item.get("path"), "path"),
                _string(item.get("schema"), "schema"),
                _string(item.get("table"), "table"),
                _string(item["catalog"], "catalog") if "catalog" in item else "",
            )
            if source.path not in by_path or by_path[source.path].kind == "model":
                raise DbtError("Every source needs a planned YAML path.")
            self._source_evidence(source, index, schema)
            sources.append(source)
        if len({(s.schema, s.table) for s in sources}) != len(sources):
            raise DbtError("Duplicate source plan.")
        models = {f.name: f for f in files if f.kind == "model"}
        bindings = {}
        preview = {}
        def view(path):
            return preview.get(path, self._before.get(path, new_before.get(path))) or self._reader(project, path)
        for source in sources:
            draft, logical, table = plan_source_table(project, view, source.schema, source.table,
                                                      path=source.path, draft_paths=tuple(by_path))
            if draft.path != source.path:
                raise DbtError("Source declaration resolved outside the planned file.")
            preview[draft.path] = DbtFile(draft.text, draft.before.revision, draft.before.bom)
            bindings[source.schema, source.table] = (source.path, logical, table)
        declared_sources = {"source:" + logical + "." + table for _, logical, table in bindings.values()}
        graph = {}
        for model in models.values():
            if model.schema_path not in by_path or by_path[model.schema_path].kind == "model":
                raise DbtError("Every model needs a planned properties YAML file.")
            graph[model.name] = []
            for dependency in model.depends_on:
                if dependency in models:
                    graph[model.name].append(dependency)
                elif dependency.startswith("source:"):
                    if dependency not in declared_sources:
                        parts = dependency[7:].split(".")
                        resource = index.resolve("source", tuple(parts), {}) if len(parts) == 2 else None
                        if resource is None:
                            raise DbtError(f"Unresolved planned dependency: {dependency}.")
                elif index.resolve("ref", (dependency,), {}) is None:
                    raise DbtError(f"Unresolved planned dependency: {dependency}.")
            if model.action == "modify":
                old = self._before[model.path].text
                fields, complete = self._projection(self._proof_index(index), model.name, schema)
                if not complete:
                    raise DbtError(f"{model.name}: existing output is partial/dynamic; cannot prove a safe contract change.")
                old_names = {f.column.name for f in fields}
                removed = old_names - set(model.columns)
                if removed != set(model.drops) | {k for k, _ in model.renames}:
                    raise DbtError(f"{model.name}: explicitly plan every removed/renamed output column.")
                if not set(dict(model.renames).values()) <= set(model.columns):
                    raise DbtError("Rename targets must appear in planned output columns.")
                if "incremental" in old or model.materialization == "incremental":
                    if not model.warnings:
                        raise DbtError("Incremental changes require a backfill/full-refresh and unique-key warning.")
                owner = index.resolve("ref", (model.name,), {})
                assert owner is not None
                omitted = [dep.name for dep in index.dependencies(owner.key, direction="downstream", transitive=True)
                           if dep.kind == "model" and dep.name not in models]
                if omitted:
                    raise DbtError("Include affected downstream models and their properties in the plan: " + ", ".join(omitted))
        # Include existing edges too: a new edge through an unchanged model can still form a cycle.
        for resource in index.resources.values():
            if resource.kind == "model" and resource.name not in graph:
                graph[resource.name] = [index.resources[k].name for k in index.upstream[resource.key]
                                        if index.resources[k].kind == "model"]
        ordered, visiting, visited = [], set(), set()
        def visit(name):
            if name in visiting:
                raise DbtError("The planned model DAG contains a cycle.")
            if name in visited:
                return
            visiting.add(name)
            for dep in graph.get(name, ()):
                visit(dep)
            visiting.remove(name)
            visited.add(name)
            if name in models:
                ordered.append(models[name].path)
        for name in models:
            visit(name)
        self.plan = WorkflowPlan(tuple(files), tuple(sources), tuple(ordered))
        self._before.update(new_before)
        self._disk.update({p: project.read(p, missing=True) for p in new_before})
        self._bindings = bindings
        self._failed = ""
        self.plan_text = self._render_plan()
        self.progress = "Plan ready for review; no files staged or saved."
        return {"planned": True, "model_paths": list(self.model_paths), "plan": self.plan_text,
                "source_bindings": [{"schema": s, "table": t, "path": p, "source": logical,
                                     "logical_table": table} for (s, t), (p, logical, table) in bindings.items()],
                "saved": False, "executed": False}

    def _source_evidence(self, source: PlannedSource, index: DbtIndex, schema: SchemaContext):
        if not self._live_refreshed:
            raise DbtError("Refresh live schema metadata before planning physical source inputs.")
        if source.catalog:
            self._permission("schema")
            table = self._catalog_table(source.catalog)
            parts = relation_parts(table.name, dialect=self.context.source.dialect)
            if parts is None:
                raise DbtError("The planned source schema/table differs from its resolved physical catalog identity.")
            if len(parts) == 1 and self.context.source.dialect in {"sqlite", "duckdb"}:
                parts = ("main", *parts)
            if len(parts) < 2 or tuple(parts[-2:]) != (source.schema, source.table):
                raise DbtError("The planned source schema/table differs from its resolved physical catalog identity.")
            return table.columns, schema.has_complete_columns(table)
        matches = [r for r in index.resources.values() if r.kind == "source" and r.relation
                   and (parts := relation_parts(r.relation, dialect=self.context.source.dialect)) is not None
                   and tuple(parts[-2:]) == (source.schema, source.table)]
        if len(matches) != 1:
            raise DbtError("Physical source is unknown or ambiguous; refresh live metadata or reuse local source evidence.")
        resource = matches[0]
        table = schema.table_by_name(resource.relation, dialect=self.context.source.dialect)
        return (table.columns, schema.has_complete_columns(table)) if table else (resource.columns, resource.columns_complete)

    def _render_plan(self) -> str:
        assert self.plan is not None
        def cell(value):
            return str(value).replace("|", "\\|").replace("\n", " ")
        rows = ["## dbt workflow plan", "", "| File | Action | Layer / grain | Keys / non-null | Materialization | Dependencies |",
                "| --- | --- | --- | --- | --- | --- |"]
        for file in self.plan.files:
            rows.append("| " + " | ".join(map(cell, (file.path, file.action, f"{file.layer} / {file.grain}",
                        ", ".join(file.keys) + (" / non-null: " + ", ".join(file.non_null) if file.non_null else ""),
                        file.materialization, ", ".join(file.depends_on)))) + " |")
            rows.extend(f"\n**{cell(file.name or file.path)} warning:** {cell(warning)}" for warning in file.warnings)
            if file.drops or file.renames or file.grain_change:
                rows.append(f"\nBreaking contract: drops={file.drops}, renames={file.renames}, grain_change={file.grain_change}.")
        rows.append("\nApply saves the reviewed files. Only hooks enabled in AI Settings run afterward.")
        return "\n".join(rows)

    def _view(self, path: str, drafts: dict[str, DbtDraft]) -> DbtFile:
        assert self._project is not None
        before = self._published.get(path, self._before.get(path))
        if before is None:
            before = self._reader(self._project, path)
        draft = drafts.get(path)
        return DbtFile(draft.text, before.revision, before.bom) if draft else before

    def _put(self, path: str, text: str, drafts: dict[str, DbtDraft]) -> None:
        assert self.plan is not None
        if len(text) > _MAX_FILE or any(ord(c) < 32 and c not in "\t\r\n" for c in text):
            raise DbtError("Draft exceeds its text budget or contains control characters.")
        before = self._published.get(path, self._before[path])
        model = next(f for f in self.plan.files if f.path == path)
        if text == before.text:
            drafts.pop(path, None)
        else:
            drafts[path] = DbtDraft(path, before, text, model.kind == "model" and not before.revision)

    def _stage_batch(self, raw: object) -> dict:
        if self.plan is None:
            raise DbtError("Accept a complete plan before staging any file.")
        self._fresh()
        assert self._project is not None and self._index is not None
        plan, project, index = self.plan, self._project, self._index
        operations = workflow_payload(raw, EDITS_SCHEMA, "edits")
        batch = json.dumps(operations, ensure_ascii=False, separators=(",", ":"))
        if batch == self._last_batch and not self._failed:
            return {"pending_apply": bool(self.drafts), "saved": False, "idempotent": True}
        test_changes = dict(self._test_changes)
        drafts, covered, staged = dict(self.drafts), set(self._covered), set(self._staged)
        models = {f.name: f for f in plan.files if f.kind == "model"}
        files = {f.path: f for f in plan.files}
        order = {path: position for position, path in enumerate(self.model_paths)}

        def stage_operation(operation: dict) -> None:
            kind = operation['kind']
            if kind == "source":
                if set(operation) - {"kind", "schema", "table", "columns"}:
                    raise DbtError("Unknown source operation fields.")
                source = next((s for s in plan.sources if (s.schema, s.table) ==
                               (operation.get("schema"), operation.get("table"))), None)
                if source is None:
                    raise DbtError("Source is outside the reviewed plan.")
                columns = self._columns(operation.get("columns"))
                evidence, _ = self._source_evidence(source, index, self._schema)
                known = {c.name: c for c in evidence}
                for column in columns:
                    field = known.get(column['name'])
                    if field is None or (column.get('data_type') and not _same_type(
                            column['data_type'], field.type, self.context.source.dialect)):
                        raise DbtError(f"Source column {column['name']!r} or its type lacks catalog evidence.")
                if any(c.get("tests") or c.get("data_tests") for c in columns):
                    raise DbtError("Plan model assertions against its grain; source merge only documents evidenced columns.")
                draft, logical, table = plan_source_table(project, lambda p: self._view(p, drafts),
                    source.schema, source.table, path=source.path, draft_paths=tuple(files))
                if (draft.path, logical, table) != self._bindings[source.schema, source.table]:
                    raise DbtError("Source binding changed after planning.")
                text = merge_source_columns(draft.text, logical, table, columns)
                self._put(source.path, text, drafts)
                staged.add(source.path)
            elif kind == "model":
                if set(operation) - {"kind", "path", "sql", "edits"}:
                    raise DbtError("Unknown model operation fields.")
                op_path = operation.get("path")
                model = files.get(op_path) if isinstance(op_path, str) else None
                if model is None or model.kind != "model":
                    raise DbtError("Model path is outside the reviewed plan.")
                for dependency in model.depends_on:
                    if dependency in models and models[dependency].path not in staged:
                        raise DbtError("Stage planned upstream models before their consumers.")
                current = self._view(model.path, drafts).text
                if model.action == "create" and not self._repairs:
                    text = operation.get("sql")
                    if not isinstance(text, str) or not text.strip() or "edits" in operation:
                        raise DbtError("New models need SQL text, not edit operations.")
                else:
                    if "sql" in operation:
                        raise DbtError("Existing models require exact edits; whole-file SQL replacement is not permitted.")
                    text = self._exact(current, operation.get("edits"))
                    if not model.protected_changes:
                        self._preserve(current, text)
                    self._grain_guard(model, current, text)
                self._put(model.path, text, drafts)
                self._validate_model(model, drafts)
                staged.add(model.path)
                covered.discard(model.name)
            elif kind == "properties":
                if set(operation) - {"kind", "model", "columns"}:
                    raise DbtError("Unknown properties operation fields.")
                op_model = operation.get("model")
                model = models.get(op_model) if isinstance(op_model, str) else None
                if model is None or model.path not in staged:
                    raise DbtError("Stage the planned model before merging its properties.")
                columns = self._columns(operation.get("columns"))
                if tuple(c["name"] for c in columns) != model.columns:
                    raise DbtError("Properties must cover every planned output column in order.")
                proof = self._proof_index(self._index_for(drafts))
                output, _ = self._projection(proof, model.name, self._schema)
                self._tests(model, columns, proof, output)
                text = merge_model_properties(self._view(model.schema_path, drafts).text, model.name, columns,
                                               renames=dict(model.renames), drops=model.drops)
                document, _ = _yaml_document(text, model.schema_path)
                merged = next(item for item in document.get("models", []) if item.get("name") == model.name)
                merged_columns = merged.get("columns", [])
                if {c["name"] for c in merged_columns} != set(model.columns):
                    raise DbtError("Merged properties retain stale/dropped columns outside the planned contract.")
                self._tests(model, merged_columns, proof, output)
                changes = self._test_report(model, merged_columns)
                test_changes[model.name] = tuple(dict.fromkeys((*test_changes.get(model.name, ()), *changes)))
                self._put(model.schema_path, text, drafts)
                covered.add(model.name)
                staged.add(model.schema_path)

        # JSON array order is not a dependency. Keep exact edits to the same model in submitted order.
        def rank(item):
            op = item[1]
            return -1 if op['kind'] == 'source' else order.get(op.get('path'), len(order))

        for position, operation in sorted(enumerate(operations), key=rank):
            try:
                stage_operation(operation)
            except DbtError as exc:
                target = operation.get('path') or operation.get('model') or operation.get('table')
                raise DbtError(f"edits[{position}] ({operation['kind']} {target!r}): {exc} "
                               "No changes from this batch were staged.") from None
        self.ensure_request_grants()
        self.drafts, self._covered, self._staged = drafts, covered, staged
        self._test_changes = test_changes
        self._last_batch, self._failed = batch, ""
        self.progress = f"Staged {len(drafts)} files for review; no files saved or SQL executed."
        return {"paths": list(drafts), "pending_apply": bool(drafts), "saved": False, "executed": False,
                "missing_models": [m.name for m in models.values() if m.path not in staged],
                "missing_properties": [m.name for m in models.values() if m.name not in covered]}

    @staticmethod
    def _columns(value: object) -> list[dict]:
        if not isinstance(value, list) or not 1 <= len(value) <= 256:
            raise DbtError("Use 1–256 column records.")
        seen = set()
        for column in value:
            if not isinstance(column, dict) or set(column) - {"name", "description", "data_type", "tests", "data_tests"}:
                raise DbtError("Invalid column record.")
            name = _string(column.get("name"), "column name")
            if name in seen:
                raise DbtError("Duplicate column record.")
            seen.add(name)
        return value

    @staticmethod
    def _exact(text: str, edits: object) -> str:
        if not isinstance(edits, list) or not 1 <= len(edits) <= 64:
            raise DbtError("Use 1–64 exact SQL replacements.")
        for edit in edits:
            if not isinstance(edit, dict) or set(edit) != {"old_text", "new_text"}:
                raise DbtError("Exact edits need old_text and new_text only.")
            old, new = edit["old_text"], edit["new_text"]
            if not isinstance(old, str) or not old or not isinstance(new, str) or text.count(old) != 1:
                raise DbtError("old_text must match exactly once in the current SQL.")
            text = text.replace(old, new, 1)
        return text

    def _preserve(self, before: str, after: str) -> None:
        dialect = self.context.source.dialect
        if protected_sections(before, dialect) != protected_sections(after, dialect):
            raise DbtError("Config, macros, incremental tags or comments changed without protected_changes in the plan.")

    def _grain_guard(self, model: PlannedFile, before: str, after: str) -> None:
        old = grain_signature(before, self.context.source.dialect)
        new = grain_signature(after, self.context.source.dialect)
        if old != new and not model.grain_change:
            raise DbtError("Grouping/join grain changed without grain_change and warnings in the plan.")

    def _materialization(self, model: PlannedFile, index: DbtIndex, ast) -> None:
        assert self._project is not None
        materialized = "view"
        config = self._project.config.get("models", {})
        absolute = self._project.root / model.path
        root = next((p for p in self._project.directories("model-paths", "models") if p in absolute.parents), None)
        if root is None:
            raise DbtError("Model is outside configured model paths.")
        for part in (self._project.name, *absolute.relative_to(root).with_suffix("").parts):
            if not isinstance(config, dict):
                break
            materialized = config.get("+materialized", config.get("materialized", materialized))
            config = config.get(part, {})
        if isinstance(config, dict):
            materialized = config.get("+materialized", config.get("materialized", materialized))
        for path in index.properties_paths:
            if not index.read(path).strip():
                continue
            data, _ = _yaml_document(index.read(path), path)
            for entry in data.get("models", []):
                if entry.get("name") == model.name and isinstance(entry.get("config"), dict):
                    materialized = entry["config"].get("materialized", materialized)
        for call in ast.find_all(nodes.Call):
            if isinstance(call.node, nodes.Name) and call.node.name == "config":
                values = [(kw.key, kw.value) for kw in call.kwargs]
                for arg in call.args:
                    if isinstance(arg, nodes.Dict):
                        values.extend((pair.key.value, pair.value) for pair in arg.items if isinstance(pair.key, nodes.Const))
                for key, value in values:
                    if key == "materialized":
                        if not isinstance(value, nodes.Const) or not isinstance(value.value, str):
                            raise DbtError("Dynamic materialization is unknown; cannot authorize a concrete materialization plan.")
                        materialized = value.value
        if materialized != model.materialization:
            raise DbtError("Effective SQL/project materialization differs from the reviewed plan.")

    def _validate_model(self, model: PlannedFile, drafts: dict[str, DbtDraft]) -> None:
        index = self._index_for(drafts)
        text = self._view(model.path, drafts).text
        calls = template_calls(text, strict=True)
        actual = set()
        for call in calls:
            resource = None if call.dynamic else index.resolve(call.kind, call.args, call.kwargs)
            if resource is None:
                raise DbtError("SQL contains an unresolved/dynamic model or source reference.")
            actual.add("source:" + resource.source + "." + resource.name if call.kind == "source" else resource.name)
        if actual != set(model.depends_on):
            raise DbtError("SQL dependencies differ from the reviewed plan.")
        try:
            ast = _JINJA.parse(text)
        except TemplateSyntaxError:
            raise DbtError("Invalid model Jinja syntax.") from None
        self._materialization(model, index, ast)
        macros = {m.name for m in index.macros if m.package == index.package}
        qualified = {m.package + "." + m.name for m in index.macros}
        builtin = {"ref", "source", "config", "is_incremental", "var", "env_var", "return", "log", "dbt.escape_single_quotes"}
        for call in ast.find_all(nodes.Call):
            node = call.node
            name = node.name if isinstance(node, nodes.Name) else (
                node.node.name + "." + node.attr if isinstance(node, nodes.Getattr) and isinstance(node.node, nodes.Name) else "")
            if name not in builtin | macros | qualified:
                raise DbtError(f"SQL calls an unresolved or dynamic macro ({name or 'unknown'}).")
        dialect = self.context.source.dialect
        variants = incremental_variants(text, dialect)
        proof = self._proof_index(index)
        fields, complete = self._projection(proof, model.name, self._schema)
        if complete and tuple(f.column.name for f in fields) != model.columns:
            raise DbtError("SQL output columns differ from the reviewed plan.")
        for variant in variants:
            variant, uses_this = this_relation(variant)
            schema = self._schema
            if uses_this:
                visibility = schema.pg_visibility
                if visibility is not None:
                    visibility = replace(visibility, complete_tables=visibility.complete_tables | {"__datapug_current_model"})
                schema = replace(schema, tables=(*schema.tables, TableDef("__datapug_current_model",
                                 columns=tuple(f.column for f in fields))), pg_visibility=visibility)
            result = analyze_file(proof, model.path, variant, dialect, schema)
            for diagnostic in result.diagnostics:
                if (diagnostic.severity == 'error' or 'known input schema' in diagnostic.message
                        or 'not found' in diagnostic.message.lower() or 'unknown column' in diagnostic.message.lower()):
                    raise DbtError('SQL evidence check: ' + diagnostic.message)
            if not complete or not result.complete:
                partial = [f.column.name for f in fields if getattr(f, 'partial', False)]
                detail = result.coverage_note or ('Unverified outputs: ' + ', '.join(partial[:8]) if partial else
                                                  'Check relation bindings and explicitly name derived outputs.')
                raise DbtError(f"SQL input/output evidence is incomplete. {detail}")
            if tuple(f.column.name for f in result.columns) != model.columns:
                raise DbtError("An incremental branch changes the planned output contract.")
            if model.action == "create" and result.stars:
                raise DbtError("New models must explicitly project columns, not SELECT *.")
            if any(h.catalog_name and h.catalog_name != "__datapug_current_model" for h in result.hovers) and not self._live_refreshed:
                raise DbtError("Refresh live schema metadata before authoring physical input dependencies.")
        resource = index.resolve("ref", (model.name,), {})
        if resource is None:
            raise DbtError("Model output binding is unresolved.")
        if any(dep.kind == "source" for dep in index.dependencies(resource.key, transitive=True)) and not self._live_refreshed:
            raise DbtError("Refresh live schema metadata before authoring source dependencies.")

    def _prior_columns(self, model: PlannedFile) -> dict[str, dict]:
        assert self._index is not None
        result = {}
        for path in self._index.properties_paths:
            text = self._index.read(path)
            if not text.strip():
                continue
            data, _ = _yaml_document(text, path)
            for entry in data.get("models", []):
                if entry.get("name") == model.name:
                    result.update({c["name"]: c for c in entry.get("columns", [])})
        for old, new in model.renames:
            if old in result:
                result[new] = result.pop(old)
        return result

    def _test_report(self, model: PlannedFile, columns: list[dict]) -> tuple[str, ...]:
        prior = self._prior_columns(model)
        changes = []
        def name(test):
            return test if isinstance(test, str) else next(iter(test))
        for column in columns:
            old = prior.get(column["name"], {})
            before = old.get("tests", []) + old.get("data_tests", [])
            for test in column.get("tests", []) + column.get("data_tests", []):
                if test not in before:
                    action = "updated" if any(name(t) == name(test) for t in before) else "added"
                    changes.append(f"{action} {name(test)}({column['name']})")
        return tuple(changes)

    def _tests(self, model: PlannedFile, columns: list[dict], index: DbtIndex, output) -> None:
        assert self.plan is not None
        fields = {f.column.name: f for f in output}
        prior = self._prior_columns(model)
        tests = 0
        for column in columns:
            old = prior.get(column["name"], {})
            old_assertions = old.get("tests", []) + old.get("data_tests", [])
            declared = column.get('data_type')
            if declared and declared != old.get('data_type'):
                field = fields.get(column['name'])
                actual = field.column.type if field else ''
                if not actual or not _same_type(declared, actual, self.context.source.dialect):
                    detail = f"SQL indicates {actual!r}" if actual else 'the SQL output type is unknown offline'
                    raise DbtError(f"{column['name']}.data_type: {detail}. Use the evidenced type or omit optional "
                                   "data_type on computed columns; keep their names, descriptions and tests.")
            if not isinstance(column.get("tests", []), list) or not isinstance(column.get("data_tests", []), list):
                raise DbtError("Column tests must be lists.")
            assertions = column.get("tests", []) + column.get("data_tests", [])
            tests += sum(test not in assertions for test in old_assertions)
            for assertion in assertions:
                tests += 1
                preserved = assertion in old_assertions
                assertion_name = assertion if isinstance(assertion, str) else next(iter(assertion), "") if isinstance(assertion, dict) else ""
                if preserved and assertion_name != "relationships":
                    continue
                if isinstance(assertion, str):
                    name, args = assertion, {}
                elif isinstance(assertion, dict) and len(assertion) == 1:
                    name, args = next(iter(assertion.items()))
                    args = args or {}
                    if not isinstance(args, dict):
                        raise DbtError("Test arguments must be mappings.")
                    args = args.get("arguments", args)
                    if not isinstance(args, dict):
                        raise DbtError("Test arguments must be mappings.")
                else:
                    raise DbtError("Invalid generic test.")
                if name == "not_null":
                    if column["name"] not in (*model.keys, *model.non_null):
                        raise DbtError("not_null needs a planned grain key or explicit non_null business/join/timestamp column.")
                elif name == "unique":
                    if model.keys != (column["name"],):
                        raise DbtError("unique needs the model's single-column grain key, not an invented constraint.")
                elif name == "relationships":
                    target, field = args.get("to"), args.get("field")
                    if not isinstance(target, str) or not isinstance(field, str):
                        raise DbtError("Relationships need a literal ref/source target and field.")
                    calls = template_calls(target if "{{" in target else "{{ " + target + " }}", strict=True)
                    if len(calls) != 1 or calls[0].dynamic or not calls[0].standalone:
                        raise DbtError("Relationship target must be one literal ref/source call.")
                    call = calls[0]
                    resource = index.resolve(call.kind, call.args, call.kwargs)
                    if resource is None:
                        raise DbtError("Relationship target does not resolve.")
                    table: TableDef | None = None
                    if resource.kind == "model":
                        target_fields, complete = self._projection(index, resource.name, self._schema)
                        known = {f.column.name for f in target_fields} if complete else set()
                    else:
                        table = self._schema.table_by_name(resource.relation, dialect=self.context.source.dialect) if resource.relation else None
                        known = {c.name for c in table.columns} if table else {c.name for c in resource.columns}
                    if field not in known:
                        raise DbtError("Relationship target column is unknown.")
                    planned_target = next((f for f in self.plan.files if f.kind == "model" and f.name == resource.name), None)
                    key_known = bool(planned_target and planned_target.keys == (field,))
                    if resource.kind == "source" and table is not None:
                        key_known = any(ix.unique and ix.valid and not ix.partial and ix.keys == (field,) for ix in table.indexes)
                    if not key_known and not preserved:
                        raise DbtError("Relationship target needs an evidenced or explicitly planned single-column grain key.")
                elif name == "accepted_values":
                    values = args.get("values")
                    field = fields.get(column['name'])
                    evidence = field.column.values if field else None
                    existing = self._declared_values(model.name, column["name"])
                    observed = []
                    for origin in field.origins if field else ():
                        owner = index.resources.get(origin.key)
                        relation = owner.relation if owner else origin.relation
                        catalog = self._schema.table_by_name(relation, dialect=self.context.source.dialect) if relation else None
                        relation = catalog.name if catalog else relation
                        observed.extend(self._profiles.get((relation, origin.column), ()))
                    sampled = bool(values and observed and all(v in observed for v in values)
                                   and all(v in values for v in observed)) if isinstance(values, list) else False
                    if not isinstance(values, list) or not values or (tuple(values) != evidence and values != existing and not sampled):
                        raise DbtError("accepted_values needs declared/catalog values or an actually observed sample domain.")
                    if sampled and not model.warnings:
                        raise DbtError("Sample-derived accepted_values requires a sampled/non-exhaustive plan warning.")
                else:
                    raise DbtError("Use evidence-bound unique, not_null, relationships or accepted_values tests.")
        if not tests:
            raise DbtError("Every changed model requires at least one evidence-based generic test.")

    def _declared_values(self, model: str, column: str):
        assert self._index is not None
        for path in self._index.properties_paths:
            data, _ = _yaml_document(self._index.read(path), path)
            for entry in data.get("models", []):
                if entry.get("name") == model:
                    for item in entry.get("columns", []):
                        if item.get("name") == column:
                            for test in item.get("tests", []) + item.get("data_tests", []):
                                if isinstance(test, dict) and "accepted_values" in test:
                                    args = test["accepted_values"]
                                    return args.get("arguments", args).get("values")
        return None

    def _complete(self) -> None:
        if self._failed:
            raise DbtError(self._failed)
        if self.plan is None:
            raise DbtError("A complete workflow plan is required.")
        assert self._project is not None
        for model in self.plan.files:
            if model.kind == "model":
                if model.path not in self._staged or model.name not in self._covered:
                    raise DbtError(f"{model.name} still needs staged SQL and complete schema/test coverage.")
                self._validate_model(model, self.drafts)
        if any(f.path not in self._staged for f in self.plan.files):
            raise DbtError("The staged bundle is missing a planned file operation.")
        validate_source_bindings(self._project, lambda p: self._view(p, self.drafts),
                                 tuple(f.path for f in self.plan.files), self._bindings)
        # Validate existing downstream consumers against the final overlay too.
        final = self._proof_index(self._index_for())
        paths = set(self.model_paths)
        for path in self.model_paths:
            for resource in final.for_path(path):
                paths.update(dep.path for dep in final.dependencies(resource.key, direction="downstream", transitive=True)
                             if dep.kind == "model")
        for path in paths - set(self.model_paths):
            result = analyze_file(final, path, final.read(path), self.context.source.dialect, self._schema)
            if not result.complete or any(d.severity == "error" or "known input schema" in d.message for d in result.diagnostics):
                raise DbtError("An existing downstream consumer is unresolved or broken; include it in the plan.")

    def proposal(self) -> AIProposal | None:
        self._review_grants()
        self._complete()
        self._fresh()
        assert self.plan is not None
        order = [f.path for f in self.plan.files if f.kind != "model"] + list(self.model_paths)
        drafts = tuple(self.drafts[p] for p in order if p in self.drafts)
        return AIProposal("", dbt_drafts=drafts) if drafts else None

    def validate_replacement(self, proposal: AIProposal) -> str | None:
        try:
            self._fresh()
            self._complete()
            if not proposal.dbt_drafts:
                raise DbtError("The workflow proposal has no authoritative file drafts.")
            seen = set()
            for draft in proposal.dbt_drafts:
                authoritative = self.drafts.get(draft.path)
                if draft.path in seen or authoritative is None or draft.text != authoritative.text:
                    raise DbtError("The reviewed workflow draft differs from the authoritative staged bundle.")
                seen.add(draft.path)
                if draft.before not in (authoritative.before, self._published.get(draft.path, authoritative.before)):
                    raise DbtError("The reviewed workflow draft baseline is stale.")
        except (DbtError, OSError) as exc:
            return str(exc) if isinstance(exc, DbtError) else "Cannot revalidate the workflow project."
        return None

    def record_publication(self, path: str, written: DbtFile) -> None:
        if not self.active:
            return
        if path not in self.drafts:
            raise DbtError("Publication is outside the authoritative workflow drafts.")
        self._published[path] = written
        self._written.add(path)

    def publication_complete(self, proposal: AIProposal) -> None:
        if {d.path for d in proposal.dbt_drafts} != set(self.drafts):
            raise DbtError("Publication completion requires the entire authoritative bundle.")
        for draft in proposal.dbt_drafts:
            written = self._published.get(draft.path)
            if written is None or written.text != draft.text:
                raise DbtError("The full reviewed workflow bundle has not been published.")
        for path, written in self._published.items():
            self._before[path] = self._disk[path] = written
        self._inventory = tuple(sorted(set(self._inventory) | set(self._published)))
        self.drafts.clear()
        self._published.clear()
        self._index = self._index_for()
        self._last_batch = ""
        self.progress = "Reviewed bundle saved; dbt validation has not run."

    def begin_repair(self, feedback: str) -> None:
        self._fresh()
        if self.plan is None or self.drafts or self._repairs >= 3:
            raise DbtError("Repair requires a fully published plan and at most three repair rounds.")
        if not isinstance(feedback, str) or not feedback.strip():
            raise DbtError("Repair requires actual validation failure feedback.")
        self._repairs += 1
        self._repair_feedback = feedback[:_PAGE]
        self._failed, self._last_batch = "", ""
        self.progress = f"Repair {self._repairs}/3: stage exact changes for normal review; nothing executed."

    def summary(self, statuses: dict[str, str] | None = None) -> str:
        statuses = statuses or {}
        rows = ["| Order | File | Change | State | Tests added/updated | Compile / run / test (scope) |",
                "| --- | --- | --- | --- | --- | --- |"]
        checks = " / ".join(statuses.get(check, "not-run") for check in ("compile", "run", "test"))
        if self.plan:
            order = {path: n for n, path in enumerate(self.model_paths)}
            for file in sorted(self.plan.files, key=lambda f: order.get(f.path, -1)):
                pending = file.path in self.drafts
                status = "pending review" if pending else "published" if file.path in self._written else "unchanged" if file.path in self._staged else "not staged"
                owners = ([file.name] if file.name else
                          [model.name for model in self.plan.files if model.schema_path == file.path])
                changes = [f"{owner}: {change}" if not file.name else change for owner in owners
                           for change in self._test_changes.get(owner, ())]
                tests = "; ".join(changes) or ("preserved" if any(owner in self._covered for owner in owners) else "—")
                change = ("Created" if file.action == "create" else "Modified") if pending or file.path in self._written else "Unchanged"
                lineage = str(order[file.path] + 1) if file.path in order else "—"
                rows.append(f"| {lineage} | {file.path.replace('|', chr(92) + '|')} | {change} | {status} | {tests.replace('|', chr(92) + '|')} | {checks} |")
            for file in self.plan.files:
                rows.extend("\n**Warning:** " + warning.replace("|", "\\|") for warning in file.warnings)
                if file.drops:
                    rows.append(f"\n{file.name}: dropped columns: " + ", ".join(file.drops) + ".")
                if file.renames:
                    rows.append(f"\n{file.name}: renamed columns: " + ", ".join(f"{old} → {new}" for old, new in file.renames) + ".")
                if file.grain_change:
                    rows.append(f"\n{file.name}: grain changed; planned grain: {file.grain}.")
        rows.append(f"\nParse: {statuses.get('parse', 'not-run')}; list: {statuses.get('list', 'not-run')}; "
                    f"build: {statuses.get('build', 'not-run')}. "
                    "Validation columns describe the selected model scope, including downstream compilation; "
                    "a scope failure does not mean every listed file failed.")
        return "\n".join(rows)