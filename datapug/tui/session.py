"""The TUI's headless core: registry, schema seam, palette data, runs, history.

Everything the widgets need to know is computed here in plain Python, so the
Textual layer stays a thin shell and the tests can drive a `Session` without a
terminal attached. Provider configuration is loaded from local settings; AI
transport lives in `datapug.ai`, while database networking stays in the engine.
"""

from __future__ import annotations

import os
import re
import time
from collections import OrderedDict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time as clock_time
from decimal import Decimal
from hashlib import sha256
from itertools import chain, islice
from math import isfinite
from os.path import normcase, normpath
from pathlib import Path
from sys import getsizeof
from threading import Event, Lock, RLock
from types import EllipsisType
from typing import TextIO, TypeGuard
from uuid import uuid4

from datapug.ai.client import AIConfig, AIUsage, UsageCallback
from datapug.completion.catalog import keywords_for
from datapug.completion.context import analyze
from datapug.completion.lineage import projection_origins
from datapug.completion.models import CompletionStyle
from datapug.credentials import CredentialError
from datapug.cte_selection import rendered_cte_query
from datapug.dbt import DbtError, DbtProject, has_query_jinja
from datapug.dbt_files import DbtFiles
from datapug.dbt_preferences import DbtPreferences
from datapug.dbt_profiles import DbtTarget, DbtTargetSettings, postgres_connection
from datapug.dbt_run import DbtRun, DbtRuntime
from datapug.managed_profile import ManagedProfile, PostgresConnection

from datapug.engine import (
    DataSource, EngineError, add_d1_source, add_parquet_source, add_postgres_source,
    cancel_source, close_source, column_values, execute_sql, explain_sql, export_query_csv, load,
    preflight_source, refresh_source_schema, transaction_open,
)
from datapug.engine.result_schema import wildcard_schema_drift
from datapug.formatting import DEFAULT_FORMATTING, FormattingProfile
from datapug.repo_formatting import (
    REPO_FORMATTER_MODE_KEYS,
    RepoFormatConfig,
    RepoFormatterMode,
    detect_repo_formatting,
    native_repo_format_config,
    repo_style_guidance,
)
from datapug.source_keys import POSTGRES_FIELDS, connection_template, is_d1_key, profile_key, split_workspace_key, workspace_key
from datapug.sql import (
    FnDef, PgVisibility, SQLDocument, SQLEdit, SchemaContext, SqlError, TableDef, copied_span, function_query,
    lex_sql, line_column, open_tables, parse_parameters, parse_sql, quote_identifier,
    relation_parts, statement_ranges, statement_spans, validate_function,
)
from datapug.storage import (
    AI_EXECUTION_MODES, AI_TOKEN_FIELDS, DEFAULT_AI_EXECUTION_MODE, DEFAULT_QUERY_TIMEOUT,
    MemoryStore, SettingsStore, WorkspaceStore,
    empty_ai_usage, no_saved_state, validate_query_timeout,
)
from datapug.schema_cache import SchemaCacheStore, SchemaSnapshot, capture_schema, physical_target

PREVIEW_ROW_CAP = 10000
"""Maximum buffered preview rows; never an implicit SQL LIMIT or full count."""

# A preview must not retain arbitrarily wide objects after its grid closes.
_SAMPLE_CACHE_BYTES = 4 * 1024 * 1024
_SAMPLE_COLUMN_BYTES = 256 * 1024
_SAMPLE_CELL_BYTES = 4096
_SAMPLE_COLUMNS = 256
_SAMPLE_SCAN_CELLS = 64 * 1024
_SAMPLE_TYPES = frozenset((type(None), bool, int, float, Decimal, str, bytes,
                           date, datetime, clock_time))
_ValueKey = tuple[str, str, str]
_Values = tuple[list[object], bool]


@dataclass(frozen=True)
class _ValueSample:
    result: _Values
    size: int


def _sample_scalar(value: object) -> bool:
    if type(value) not in _SAMPLE_TYPES:
        return False
    if isinstance(value, float):
        return isfinite(value)
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, str):
        return "\x00" not in value
    return True


def _sample_values(values: Iterable[object], limit: int, budget: int, capped: bool) -> _ValueSample:
    retained: list[object] = []
    seen: set[tuple[type, object]] = set()
    size = 0
    for value in values:
        kind = type(value)
        if kind not in _SAMPLE_TYPES and kind not in (list, tuple):
            continue
        cost = getsizeof(value) + 8
        if cost > _SAMPLE_CELL_BYTES:
            capped = True
            continue
        if kind in (list, tuple) and isinstance(value, (list, tuple)):
            # Bound the entire native array before inspecting strings or hashing.
            if not all(type(element) in _SAMPLE_TYPES for element in value):
                continue
            cost += sum(getsizeof(element) for element in value)
            if cost > _SAMPLE_CELL_BYTES:
                capped = True
                continue
            if not all(_sample_scalar(element) for element in value):
                continue
            value = tuple(value)
            key = (tuple, tuple((type(element), element) for element in value))
        else:
            if not _sample_scalar(value):
                continue
            key = (kind, value)
        if key in seen:
            continue
        if len(retained) == limit or size + cost > budget:
            capped = True
            break
        retained.append(value)
        seen.add(key)
        size += cost
    return _ValueSample((retained, capped), size)


def _same_value_owner(owner: DataSource, source: DataSource) -> bool:
    # Offline copies of this target can reuse memory; another live connection
    # (even to the same workspace) may have different visibility or credentials.
    return owner is source or (
        source.con is None and owner.dialect == source.dialect
        and physical_target(owner) == physical_target(source)
    )


def _merge_result_samples(outcome: RunOutcome, slots: dict[_ValueKey, list[int]],
                          previous: dict[_ValueKey, _ValueSample | _Values], limit: int) -> dict[_ValueKey, _ValueSample]:
    samples = {}
    budget = _SAMPLE_CACHE_BYTES
    # Duplicate-heavy previews must not walk every cell of a wide result.
    scan = max(1, _SAMPLE_SCAN_CELLS // len(slots))
    for key, ordinals in slots.items():
        prior = previous.get(key)
        if isinstance(prior, _ValueSample):
            retained, capped = prior.result  # Already inside the total sample byte budget.
        else:
            # Raw distinct reads may include thousands of unretainable cells.
            values, capped = prior or ((), False)
            retained = islice(values, scan)
            capped = capped or len(values) > scan
        observed = (row[i] for row in outcome.rows for i in ordinals)
        incomplete = capped or outcome.capped or len(outcome.rows) * len(ordinals) > scan
        sample = _sample_values(chain(islice(observed, scan), retained), limit,
                                min(budget, _SAMPLE_COLUMN_BYTES), incomplete)
        if sample.result[0]:
            samples[key] = sample
            budget -= sample.size
            if not budget:
                break
    return samples


# ---------------------------------------------------------------------------
# Source -> schema seam
# ---------------------------------------------------------------------------


def tables_of(source: DataSource) -> list[TableDef]:
    """Build the completion snapshot from cached metadata, without database IO."""
    return [TableDef(name=name, doc=entry.get("doc", ""),
                     columns=tuple(entry["columns"]),
                     foreign_keys=tuple(entry.get("foreign_keys", ())), kind=entry.get("kind", "table"),
                     indexes=tuple(entry.get("indexes", ())), partition_parent=entry.get("partition_parent"))
            for name, entry in source.datasets.items()]


def _source_id(hint: str, taken) -> str:
    """A stable, unique registry id derived from a human hint."""
    base = re.sub(r"[^a-z0-9]+", "-", hint.strip().lower()).strip("-") or "source"
    candidate = base
    suffix = 2
    while candidate in taken:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate




# ---------------------------------------------------------------------------
# Results of one run
# ---------------------------------------------------------------------------


@dataclass
class HistoryEntry:
    """One executed document, as the History tab lists it."""

    at: str
    source: str
    dialect: str
    rows: int
    ms: float
    doc: str
    target: str = ""

    @property
    def title(self) -> str:
        """The document's first non-empty line, for the History table."""
        for line in self.doc.split("\n"):
            if line.strip():
                return line.strip()
        return ""


@dataclass(frozen=True)
class ResultPage:
    """A position in the original expanded query, not a live cursor or transaction."""

    source: DataSource = field(repr=False)
    sql: str
    size: int
    offset: int


@dataclass(frozen=True)
class RunDiagnostic:
    """Only coordinates; start/end index the exact document supplied to run_all."""

    statement: int
    start: int | None
    end: int | None
    exact: bool
    expanded_line: int | None = None
    expanded_column: int | None = None
    line_only: bool = False

    def _describe(self, document: str, reason: str = "") -> str:
        parts = [f"statement {self.statement}"]
        if self.exact and self.start is not None:
            line, column = line_column(document, self.start)
            parts.append(f"submitted SQL line {line}, column {column}")
        elif self.line_only and self.start is not None:
            line, _ = line_column(document, self.start)
            parts.append(f"submitted template line {line}")
        if self.expanded_line is not None:
            parts.append(f"expanded SQL line {self.expanded_line}, column {self.expanded_column}")
        if reason:
            parts.append(reason)
        return " · ".join(parts)


_OriginEdits = tuple[Sequence[SQLEdit], ...]  # From isolated SQL back to the captured editor document.


def _authored_span(start: int, end: int, *layers: Sequence[SQLEdit], eof: bool) -> tuple[int, int] | None:
    # EOF belongs to the end of the preceding *executed* character, not to
    # following unexecuted whitespace, separators or a removed template tag.
    if eof and start == 0:
        return None
    span = (start - 1 if eof else start, end)
    for edits in layers:
        mapped = copied_span(span, edits)
        if mapped is None:
            return None
        span = mapped
    return (span[1], span[1]) if eof else span


@dataclass(frozen=True)
class _Submission:
    document: str
    number: int
    start: int
    end: int
    rendered: bool
    expanded_start: int
    local_edits: tuple[SQLEdit, ...]
    origin_edits: _OriginEdits

    def locate(self, sql: str, authored: str, dialect: str, position: int | None) -> tuple[RunDiagnostic, str]:
        changed = self.rendered or sql != authored
        valid_position = (position if type(position) is int and isinstance(position, int)
                          and 1 <= position <= len(sql) + 1 else None)
        if valid_position is not None:
            point = valid_position - 1
            # A position at a token's start identifies it. Within a literal,
            # comment, whitespace or at EOF the reported point alone is certain.
            end = point
            if point < len(sql):
                for token in lex_sql(sql, dialect=dialect):
                    if token.end > point:
                        if point == token.start and token.kind not in {"whitespace", "comment"}:
                            end = token.end
                        break
            at = self.expanded_start + point
            mapped = _authored_span(at, self.expanded_start + end, self.local_edits, *self.origin_edits,
                                    eof=point == len(sql))
            if mapped is None and point < end:
                # A token may straddle a template edit; its first character
                # can still prove the driver's point, not the whole token.
                mapped = _authored_span(at, at, self.local_edits, *self.origin_edits, eof=False)
            if mapped is not None and self.start <= mapped[0] <= mapped[1] <= self.end:
                diagnostic = RunDiagnostic(self.number, *mapped, True)
                return diagnostic, diagnostic._describe(self.document)

        line, column = line_column(sql, valid_position - 1) if valid_position is not None else (None, None)
        diagnostic = RunDiagnostic(self.number, self.start, self.end, False, line, column)
        reasons = []
        if changed:
            transformation = ("dbt rendered and saved functions expanded" if self.rendered and self.local_edits else
                              "dbt rendered" if self.rendered else "saved functions expanded")
            reasons.append(f"{transformation} this statement; the exact submitted SQL location is unknown")
        if valid_position is None:
            reasons.append("no usable SQL position was reported")
        return diagnostic, diagnostic._describe(self.document, "; ".join(reasons))


def _render_error(exc: Exception) -> str:
    if isinstance(exc, DbtError) and exc.run_message:
        return exc.run_message
    return "dbt could not render this query. Check the project, target, template and compiled artifacts."


class _RunSetupError(DbtError):
    """A fixed, user-facing message about a local workspace setting."""

    def __init__(self, message: str) -> None:
        super().__init__(message, run_message=message)


@dataclass
class RunOutcome:
    """One native statement's result; total is a buffered row-count lower bound."""

    status: str = ""
    error: str = ""
    ok: bool = False
    source: str = ""
    dialect: str = ""
    columns: list[str] = field(default_factory=list)
    dtypes: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    total: int = 0
    ms: float = 0.0
    sql: str = ""
    schema_changed: bool = False
    doc: str = ""
    page: ResultPage | None = None
    diagnostic: RunDiagnostic | None = None
    source_label: str = ""

    @property
    def capped(self) -> bool:
        """True when the preview buffer, not the document, decided the row count."""
        return bool(self.columns) and self.total > len(self.rows)


class ExplainQueryError(EngineError):
    def __init__(self, outcome: RunOutcome) -> None:
        super().__init__(outcome.error)
        self.outcome = outcome


@dataclass
class TxState:
    """A current engine-derived transaction snapshot, never persisted."""

    open: bool = False


# ---------------------------------------------------------------------------
# The session
# ---------------------------------------------------------------------------


class ConnectionEditError(EngineError):
    """An edit was not published; the message is safe to display."""


_PROFILE_FIELDS = {"postgres-live": POSTGRES_FIELDS, "d1-live": ("account_id", "database")}


def _profile_target(profile: dict) -> str:
    kind = profile["kind"]
    if kind == "parquet":
        return profile["path"]
    return profile_key({field: profile[field] for field in _PROFILE_FIELDS[kind]})


def _replace_profile(profiles: list[dict], key: str, replacement: dict) -> list[dict]:
    result = list(profiles)
    for index, profile in enumerate(result):
        if profile_key(profile) == key:
            result[index] = replacement
            break
    else:
        result.append(replacement)
    return result


class _MissingAIConfig(AIConfig):
    """Keep provider metadata editable while rejecting every network request."""

    def validate_connection(self) -> None:
        raise CredentialError("Saved AI credentials are unavailable. Unlock the OS vault or re-enter the key and headers in Settings → AI provider.")

    def validate(self) -> None:
        self.validate_connection()


@dataclass(frozen=True)
class DbtProjectConfig:
    """Authoring and runtime paths shared by all workspaces for one dbt project."""

    profiles_path: str = ""
    runtime_path: str = ""
    sources_path: str = ""

    @classmethod
    def _legacy(cls, state: dict) -> DbtProjectConfig:
        return cls(state.get("dbt_profiles_path", ""), state.get("dbt_runtime_path", ""),
                   state.get("dbt_sources_path", ""))


def project_bookmark(root: Path) -> dict[str, str]:
    key = "dbt:" + sha256(normcase(str(root)).encode("utf-8")).hexdigest()
    return {"id": key, "display": f"dbt · {root.name}", "kind": "disconnected", "path": ""}


def _empty_selection(state: dict) -> bool:
    return state.get("open_pages") == [] and not state.get("document_id")


class Session:
    """Native SQL workspace with source-scoped history and saved functions."""

    def __init__(
        self, sources: dict[str, DataSource] | None = None, *, data_dir: Path | None = None,
        dbt_root: Path | None = None,
    ) -> None:
        self.sources: dict[str, DataSource] = load() if not sources else dict(sources)
        self.active_id: str = next(iter(self.sources))
        self.dialect: str = self.source.dialect
        # UI-owned reservation: a background run/context lookup owns the shared
        # connection until its real work finishes. Headless
        # callers keep the synchronous run API and need no reservation.
        self.busy: str = ""
        self._value_cache: dict[_ValueKey, tuple[DataSource, _Values]] = {}
        self._value_samples: OrderedDict[_ValueKey, tuple[DataSource, _ValueSample]] = OrderedDict()
        self._value_sample_bytes = 0
        self._value_cache_lock = RLock()
        # Serialize merges with other publishers, without blocking typing or clear.
        self._value_sample_writer = Lock()
        self.value_cache_epoch = 0
        # Definitions load without parsing bodies or connecting to their source.
        self._memory = MemoryStore(data_dir)
        saved_functions = self._memory.document["functions"]
        self._source_functions: dict[str, dict[str, FnDef]] = {
            key: {item["name"]: FnDef(
                name=item["name"], params=tuple(item["params"]), body=item["body"], doc=item["description"],
                param_types=tuple(item.get("param_types", ())),
            ) for item in definitions}
            for key, definitions in saved_functions.items()
        }
        self.postgres_profiles: list[dict[str, str]] = self._memory.document["postgres_profiles"]
        self.d1_profiles: list[dict[str, str]] = self._memory.document["d1_profiles"]
        self._session_only = {profile_key(profile) for profile in chain(self.postgres_profiles, self.d1_profiles)
                              if profile.get("remember") is False}
        self._settings = SettingsStore(self._memory.path.parent)
        settings = self._settings.document
        if settings["source"] in self.sources:
            self.active_id = settings["source"]
            self.dialect = self.source.dialect
        self.intellisense: bool = settings["intellisense"]
        self.default_rows: int = settings["default_rows"]
        self.value_cache_enabled: bool = settings["value_cache_enabled"]
        self.value_cache_limit: int = settings["value_cache_limit"]
        self.pane_visibility: dict[str, bool] = dict(settings["panes"])
        self.pane_sizes: dict[str, int] = dict(settings["pane_sizes"])
        self.ai_provider_revision = 0
        self.ai_schema_permission_revision = 0
        self.ai_execution_permission_revision = 0
        self.omp_transport_factory = None  # Test seam for deterministic OMP RPC harnesses.
        self.ai_credentials_missing = self._settings.ai_credentials_missing
        self.ai_config = self.ai_provider_config(self.active_ai_provider) if self.active_ai_provider else AIConfig()
        self._workspace = WorkspaceStore(self._memory.path.parent)
        # The disk writer may take the state lock, never the other way around.
        self._workspace_lock = RLock()
        self._workspace_write_lock = RLock()
        self._repo_format_lock = RLock()
        self._repo_format_cache: dict[tuple[str, str, str, str, str], RepoFormatConfig] = {}
        self._history_grant_revisions: dict[str, int] = {}
        self._workspace_revision = 0
        self._written_workspace_revision = -1
        self.workspace = deepcopy(self._workspace.document)
        # Canonicalize legacy paths lazily, never on startup or on every editor event.
        self._dbt_roots: dict[str, str] = {p["home"]: p["home"] for p in self.workspace["dbt_projects"].values()}
        self._dbt_password_grants: dict[str, tuple[str, Path, str, DbtTarget, DbtRuntime]] = {}
        empty = _empty_selection(self.workspace["source_workspaces"].get(self.workspace["source"], {}))
        if not empty:
            if self.workspace["document"] is None:
                self.workspace["document"] = ""
            self.workspace["document_id"] = self.workspace["document_id"] or uuid4().hex
        self.workspace_error = self._workspace.error
        self._workspace_notice = ""
        self._history = [HistoryEntry(**entry) for entry in self.workspace["history"]]
        self._source_history: dict[str, list[HistoryEntry]] = {}
        for entry in self._history:
            if not entry.target:
                # Saved identities outrank reusable registry slugs. Ambiguous
                # legacy rows stay durable but belong to no active workspace.
                owners = [key for key, saved in self.workspace["sources"].items()
                          if saved["id"] == entry.source]
                entry.target = (owners[0] if len(owners) == 1 else
                                self.source_key(entry.source) if not owners else "")
            if entry.target:
                self._source_history.setdefault(entry.target, []).append(entry)
        self.workspace["history"] = [asdict(entry) for entry in self._history]
        self._completion_usage: dict[str, tuple[int, HistoryEntry | None, SchemaContext,
                                                dict[tuple[str, str, str], int]]] = {}
        self._schema_snapshots: dict[str, tuple[DataSource, dict, SchemaContext]] = {}
        self._schema_cache = SchemaCacheStore(self._memory.path.parent)
        self.offer_setup_guide = sources is None and dbt_root is None and no_saved_state(
            self._memory, self._settings, self._workspace, self._schema_cache,
        )
        self._schema_cache_lock = RLock()
        self._cached_schemas = dict(self._schema_cache.snapshots)
        self._hydrated_schemas: dict[str, tuple[DataSource, SchemaSnapshot, dict]] = {}
        self.metadata_cache_warning = self._schema_cache.error
        for source in self.sources.values():
            if source.con is not None:
                self.cache_source_schema(source)
        if not empty and not self.workspace["pages"]:
            seen: set[tuple[str, str, str]] = set()
            for entry in reversed(self._history):
                if not entry.target:
                    continue
                identity = (entry.doc, entry.target, entry.dialect)
                if identity in seen or identity == (
                    self.workspace["document"], self.workspace["source"], self.workspace["dialect"],
                ):
                    continue
                seen.add(identity)
                self.workspace["pages"].append({
                    "id": uuid4().hex, "title": "", "document": entry.doc,
                    "cursor": [0, 0], "source": identity[1], "dialect": entry.dialect,
                })
        if self.workspace["source"]:
            self.restore_source(self.workspace["source"])
        else:
            selected = settings["source"]
            if (selected in self.sources or any(self.source_key(name) == selected for name in self.sources)
                    or self.saved_source_profile(selected) is not None or selected in self.workspace["sources"]):
                self.restore_source(selected)
            else:
                self.refresh_schema()
            self.workspace["source"] = self.source_key()
            self.workspace["dialect"] = self.dialect
        source_workspaces = self.workspace["source_workspaces"]
        draft = self.workspace["function_draft"]
        draft_source = (draft["source"] or self.workspace["source"]) if draft is not None else None
        source_workspaces.setdefault(self.workspace["source"], {
            "document_id": self.workspace["document_id"], "function_draft": None,
            "active_view": self.workspace["active_view"] if draft_source in (None, self.workspace["source"]) else "workspace",
        })
        if draft is not None:
            draft = {**draft, "source": draft_source}
            state = source_workspaces.setdefault(draft_source, {
                "document_id": "", "function_draft": None, "active_view": self.workspace["active_view"],
            })
            if state["function_draft"] is None:
                state["function_draft"] = deepcopy(draft)
        selected_workspace = source_workspaces[self.workspace["source"]]
        self.workspace["function_draft"] = deepcopy(selected_workspace["function_draft"])
        self.workspace["active_view"] = selected_workspace["active_view"]
        if dbt_root is not None:
            self._start_dbt_workspace(dbt_root)

    def _start_dbt_workspace(self, root: Path) -> None:
        """Restore a project-only workspace without rebinding a native SQL source."""
        bookmark = project_bookmark(root)
        key = bookmark["id"]
        workspace = self.workspace
        workspace["sources"][key] = bookmark
        self.restore_source(key)
        state = workspace["source_workspaces"].setdefault(key, {
            "document_id": "", "function_draft": None, "active_view": "workspace",
        })
        state.update(dbt_project_dir=str(root), dbt_enabled=True)
        page = next((item for item in workspace["pages"]
                     if item["source"] == key and item["id"] == state["document_id"]), None)
        document, page_id, cursor = None, "", [0, 0]
        if page is not None:
            document, page_id, cursor = page["document"], page["id"], page["cursor"]
        elif not _empty_selection(state):
            document, page_id = "", uuid4().hex
        workspace.update(source=key, dialect=self.dialect, explorer_tab="dbt", active_view="workspace",
                         document=document, document_id=page_id, cursor=cursor,
                         function_draft=deepcopy(state["function_draft"]))
        self.pane_visibility["schema"] = True

    @property
    def dbt_project_dir(self) -> str:
        """The selected source workspace's project home; reading never opens it."""
        state = self.workspace["source_workspaces"].get(self.source_key(), {})
        return state.get("dbt_project_dir", "")

    @property
    def dbt_enabled(self) -> bool:
        """Whether this source workspace may use the dbt integration."""
        state = self.workspace["source_workspaces"].get(self.source_key(), {})
        return state.get("dbt_enabled", bool(state.get("dbt_project_dir")))

    @property
    def dbt_preferences(self) -> DbtPreferences:
        """Capture the active source workspace's model-generation preferences."""
        state = self.workspace["source_workspaces"].get(self.source_key(), {})
        return DbtPreferences(**state.get("dbt_preferences", {}))

    def _dbt_root(self, home: str, *, resolve: bool = True) -> str:
        if not home.strip():
            return ""  # Never treat an unconfigured workspace as the current directory.
        if home not in self._dbt_roots:
            if not resolve:
                return normpath(home)  # Don't probe disabled projects during another workspace's startup.
            try:
                self._dbt_roots[home] = str(Path(home).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                return ""  # Unresolvable legacy paths must not prevent opening Settings.
        return self._dbt_roots[home]

    def _legacy_dbt_configs(self, key: str, *, selecting: bool = False) -> dict[str, DbtProjectConfig]:
        # Empty paths are also the defaults populated for old, unconfigured bookmarks.
        choices = {}
        for source, state in self.workspace["source_workspaces"].items():
            if not (state.get("dbt_profiles_path") or state.get("dbt_runtime_path") or state.get("dbt_sources_path")):
                continue
            resolve = selecting or state.get("dbt_enabled", True)
            if normcase(self._dbt_root(state.get("dbt_project_dir", ""), resolve=resolve)) == key:
                choices[source] = DbtProjectConfig._legacy(state)
        return choices

    def dbt_project_config(self, home: str, source_key: str | None = None) -> DbtProjectConfig:
        """Use a shared choice, or only an unambiguous or source-owned legacy choice."""
        source = self.source_key() if source_key is None else source_key
        state = self.workspace["source_workspaces"].get(source, {})
        key = normcase(self._dbt_root(home, resolve=state.get("dbt_enabled", True)))
        if not key:
            return DbtProjectConfig._legacy(state) if state.get("dbt_project_dir", "") == home else DbtProjectConfig()
        config = self.workspace["dbt_projects"].get(key, {}).get("config")
        if config is not None and any(config.values()):
            return DbtProjectConfig(**config)
        # A later legacy import can bring explicit paths to a default-only project.
        legacy = self._legacy_dbt_configs(key)
        choices = set(legacy.values())
        return choices.pop() if len(choices) == 1 else legacy.get(source, DbtProjectConfig())

    def dbt_project_homes(self) -> tuple[str, ...]:
        """Include unattached shared projects and legacy homes, once per directory."""
        homes = {key: project["home"] for key, project in self.workspace["dbt_projects"].items()}
        for state in self.workspace["source_workspaces"].values():
            if root := self._dbt_root(state.get("dbt_project_dir", "")):
                homes.setdefault(normcase(root), root)
        return tuple(sorted(homes.values(), key=str.casefold))

    def dbt_project_updates(self, workspaces: dict, source_key: str, home: str,
                            config: DbtProjectConfig | None = None, *, link: str = "") -> dict:
        """Prepare one workspace save. The caller owns the edited states and target override."""
        root = self._dbt_root(home)
        if home and not root:
            raise ValueError("Invalid dbt project directory.")
        key = normcase(root)
        previous = self.workspace["source_workspaces"].get(source_key, {})
        old_root = self._dbt_root(previous.get("dbt_project_dir", ""))
        projects = dict(self.workspace["dbt_projects"])
        updates = {"source_workspaces": workspaces}

        # Retain a legacy project even when its last workspace switches away.
        old_key = normcase(old_root)
        if old_key and old_key != key and old_key not in projects:
            choices = set(self._legacy_dbt_configs(old_key, selecting=True).values())
            if len(choices) <= 1:
                projects[old_key] = {"home": old_root, "config": asdict(choices.pop()) if choices else None, "links": {}}

        local = DbtProjectConfig()
        if key:
            project = projects.get(key, {"home": root, "config": None, "links": {}})
            if config is not None:
                # An explicit Save (including a reset to defaults) settles the
                # competing legacy choices. A target switch alone never does.
                for source in self._legacy_dbt_configs(key, selecting=True):
                    if source in workspaces and source != source_key:
                        workspaces[source] = {**workspaces[source], "dbt_profiles_path": "",
                                              "dbt_runtime_path": "", "dbt_sources_path": ""}
            elif not any((project["config"] or {}).values()):
                # Consult the *original* states: a retargeted destination may still
                # carry its former project's legacy paths in the caller's copy.
                legacy = self._legacy_dbt_configs(key, selecting=True)
                choices = set(legacy.values())
                if len(choices) == 1 and project["config"] is None:
                    config = choices.pop()
                elif choices:
                    # Linking an output is not permission to resolve a conflict.
                    local = legacy.get(source_key) or legacy.get(self.source_key(), local)
            if config is not None:
                project = {**project, "config": asdict(config)}
            if link:
                project = {**project, "links": {**project["links"], link: source_key}}
            projects[key] = project
        elif link:
            raise ValueError("Choose a dbt project before linking an output.")

        workspaces[source_key] = {**workspaces[source_key], "dbt_profiles_path": local.profiles_path,
                                  "dbt_runtime_path": local.runtime_path, "dbt_sources_path": local.sources_path}
        if projects != self.workspace["dbt_projects"]:
            updates["dbt_projects"] = projects
        return updates

    def dbt_link(self, home: str, protection_key: str) -> str:
        project = self.workspace["dbt_projects"].get(normcase(self._dbt_root(home)), {})
        return project.get("links", {}).get(protection_key, "")

    def dbt_target_settings(self, home: str, source_id: str | None = None) -> DbtTargetSettings:
        key = self.source_key(source_id)
        state = self.workspace["source_workspaces"].get(key, {})
        selected = state.get("dbt_project_dir", "")
        resolve = state.get("dbt_enabled", True)
        root = self._dbt_root(home, resolve=resolve)
        matches = home == selected or (root and normcase(root) == normcase(self._dbt_root(selected, resolve=resolve)))
        override = state.get("dbt_target_override", "") if matches else ""
        return DbtTargetSettings(self.dbt_project_config(home, key).profiles_path, override)

    @property
    def dbt_sources_path(self) -> str:
        return self.dbt_project_config(self.dbt_project_dir).sources_path

    @property
    def dbt_runtime_path(self) -> str:
        return self.dbt_project_config(self.dbt_project_dir).runtime_path

    def native_protected(self, source: DataSource | None = None) -> bool:
        source = self.source if source is None else source
        return self.workspace["source_workspaces"].get(self._source_identity(source), {}).get("native_protected", False)

    def native_destination(self, *, compact: bool = False) -> str:
        source = self.source
        if self.source_key().startswith("dbt:"):
            return "none (project-only workspace)"
        if source.dialect != "postgres":
            return source.display
        profile = source.postgres or self.saved_source_profile(source.id) or {}
        return self.postgres_destination(profile, compact=compact)

    @staticmethod
    def postgres_destination(profile: dict, *, compact: bool = False) -> str:
        def field(name: str) -> str:
            value = profile.get(name)
            return value if isinstance(value, str) and value.isprintable() else "unknown"
        if compact:
            return f"{field('database')} / {field('schema')}"
        return f"database {field('database')} · schema {field('schema')} · login role {field('user')}"

    def check_dbt_dispatch(self, target: DbtTarget | None) -> None:
        if target and target.protection_key in self.workspace["protected_dbt_outputs"]:
            raise DbtError(f"PROTECTED dbt target {target.name!r}: command blocked. "
                           "Project macros and hooks cannot be guaranteed read-only. Choose an unprotected target.")

    def _paired_dbt_login(self, run: DbtRun) -> dict | None:
        """Only a private, unchanged output paired with this exact native login is eligible."""
        target, key = run.target, self.source_key()
        if (not self.dbt_enabled or not target or not target.missing_password_env
                or self.dbt_link(str(run.root), target.protection_key) != key):
            return None
        saved = next((p for p in self.postgres_profiles if profile_key(p) == key), None)
        if saved is None or saved.get("credentials_missing"):
            return None
        try:
            profile = ManagedProfile.review(DbtFiles(run.root), self.storage_path)
            if (profile.path.parent != target.profiles_dir or profile.name != target.profile
                    or profile.revision != target.profile_revision or profile.project_revision != run.project_revision):
                return None
            # The build schema may differ. Server, database, login and TLS must not.
            route = postgres_connection(target, os.environ)
            expected = PostgresConnection.from_template({"kind": "postgres-live", **route})
            if expected != PostgresConnection.from_template({"kind": "postgres-live", **saved}):
                return None
            if (self.source.kind == "postgres-live" and
                    expected != PostgresConnection.from_template({"kind": "postgres-live", **self.source.postgres})):
                return None
        except (DbtError, OSError):
            return None
        return saved

    def dbt_password_granted(self, root: Path, revision: str, target: DbtTarget, runtime: DbtRuntime) -> bool:
        return self._dbt_password_grants.get(target.protection_key) == (self.source_key(), root, revision, target, runtime)

    def can_share_dbt_password(self, run: DbtRun) -> bool:
        return run.verb == "debug" and self._paired_dbt_login(run) is not None

    def approve_dbt_password(self, run: DbtRun) -> None:
        """Remember consent, not a password. Never inherit consent from the workspace pairing alone."""
        self.check_dbt_dispatch(run.target)
        if not run.target or not self.can_share_dbt_password(run):
            raise DbtError("The paired PostgreSQL login or profile changed. Reopen dbt debug.")
        self._dbt_password_grants[run.target.protection_key] = (
            self.source_key(), run.root, run.project_revision, run.target, run.runtime,
        )

    def _dbt_password(self, run: DbtRun) -> str:
        self.check_dbt_dispatch(run.target)
        if (run.target and self.dbt_password_granted(run.root, run.project_revision, run.target, run.runtime)
                and (saved := self._paired_dbt_login(run)) is not None):
            return saved["password"]
        raise DbtError("The paired PostgreSQL login or profile changed. Reopen dbt debug.")

    def with_dbt_password(self, run: DbtRun) -> DbtRun:
        """Bind only an approved interactive dbt command, never a shell, task, or chat request."""
        target = run.target
        if target and target.missing_password_env and not run.dispatch_guard:
            if self.dbt_password_granted(run.root, run.project_revision, target, run.runtime):
                return replace(run, password_provider=self._dbt_password)
            if run.verb != "debug" and self.dbt_link(str(run.root), target.protection_key) == self.source_key():
                raise DbtError(f"{target.password_env} is not set. Run dbt debug to review the connection password "
                               "or set the variable before starting DataPug.")
        return run

    def project_postgres_choices(self) -> dict[str, tuple[str, str]]:
        choices = {}
        labels: set[str] = set()
        duplicates: set[str] = set()
        for label, source_id, dialect in self._source_choices():
            if dialect != "postgres":
                continue
            source = self.sources.get(source_id)
            profile = source.postgres if source and source.kind == "postgres-live" else self.saved_source_profile(source_id)
            if not profile or not profile.get("database") or not profile.get("host"):
                continue
            key = self.source_key(source_id)
            display = label.replace(profile["host"], "[host]")
            if secret := profile.get("password"):
                display = display.replace(secret, "[redacted]")
            caption = f"{display} · {self.postgres_destination(profile)}"
            if caption in labels:
                duplicates.add(caption)
            labels.add(caption)
            choices[key] = (caption, source_id)
        for key, (caption, source_id) in choices.items():
            if caption in duplicates:
                fingerprint = sha256(key.encode("utf-8")).hexdigest()[:8]
                choices[key] = (f"{caption} · workspace {fingerprint}", source_id)
        return choices

    def dbt_project(self, directory: str, source: DataSource | None = None) -> DbtProject:
        source = self.source if source is None else source
        project = DbtFiles(directory)
        settings = self.dbt_target_settings(str(project.root), source.id)
        target = settings.resolve(project.root, project.config, for_artifacts=True)
        if target and target.adapter == source.dialect == "postgres":
            database = (source.postgres or self.saved_source_profile(source.id) or {}).get("database", "")
            if target.database and database and target.database != database:
                raise DbtError(f"dbt target {target.name!r} uses database {target.database!r}, but this workspace "
                               f"uses {database!r}. Check the dbt target.")
        return DbtProject(project.root, dialect=source.dialect, target=target)

    @property
    def history(self) -> list[HistoryEntry]:
        """Newest-first history for the active connection, including target scopes."""
        return self.history_for()

    def history_for(self, source_id: str | None = None) -> list[HistoryEntry]:
        """Read one stable target's history without switching the active source."""
        key = self.source_key(source_id)
        history = self._source_history.get(key)
        if history is None:
            history = self._source_history[key] = []
        return history

    @property
    def fns(self) -> dict[str, FnDef]:
        """Definitions for the active source, including temporary target scopes."""
        return self.functions_for()

    def functions_for(self, source_id: str | None = None) -> dict[str, FnDef]:
        """Read one stable target's library without switching the active source."""
        key = self.source_key(source_id)
        functions = self._source_functions.get(key)
        if functions is None:
            functions = self._source_functions[key] = {}
        return functions

    @property
    def storage_path(self) -> Path:
        """The local JSON file containing functions and public connection metadata."""
        return self._memory.path

    @property
    def settings_path(self) -> Path:
        """The editable JSON file containing preferences and AI configuration."""
        return self._settings.path

    @property
    def memory_error(self) -> str:
        """An actionable startup read error, or an empty string."""
        return "\n".join(error for error in (self._memory.error, self._settings.error, self.workspace_error) if error)

    @property
    def credential_warning(self) -> str:
        """Sanitized migration, unavailable-vault, and cleanup status."""
        return "\n".join(dict.fromkeys(warning for warning in (
            self._memory.credential_warning, self._settings.credential_warning,
        ) if warning))

    @property
    def ai_auto_accept(self) -> bool:
        """Whether complete, validated AI proposals may update unchanged drafts."""
        return self._settings.document["ai_auto_accept"]

    def chat_history_grant(self, source_key: str | None = None) -> int | None:
        """The workspace's current grant, or None. Regranting never revives an old request."""
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            state = self.workspace["source_workspaces"].get(key, {})
            return self._history_grant_revisions.get(key, 0) if state.get("ai_allow_query_history") is True else None

    def set_chat_history_access(self, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise ValueError("Invalid workspace chat history permission.")
        key = self.source_key()
        with self._workspace_lock:
            if (self.chat_history_grant(key) is not None) == enabled:
                return
            self._history_grant_revisions[key] = self._history_grant_revisions.get(key, 0) + 1
            states = dict(self.workspace["source_workspaces"])
            state = states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"})
            states[key] = {**state, "ai_allow_query_history": enabled}
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            # A failed grant must stay off. A failed revocation stays off in memory and is retried on save.
            if enabled:
                with self._workspace_lock:
                    states = dict(self.workspace["source_workspaces"])
                    states[key] = {**states[key], "ai_allow_query_history": False}
                    self.stage_workspace(source_workspaces=states)
            raise

    def trusted_task_fingerprints(self, source_key: str | None = None) -> frozenset[str]:
        """Return workspace-scoped trusted project task SHA-256 fingerprints."""
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            state = self.workspace["source_workspaces"].get(key, {})
            items = state.get("trusted_tasks", ())
            return frozenset(item for item in items if isinstance(item, str))

    def is_task_trusted(self, fingerprint: str, source_key: str | None = None) -> bool:
        return bool(fingerprint) and fingerprint in self.trusted_task_fingerprints(source_key)

    def trust_task(self, fingerprint: str, source_key: str | None = None) -> None:
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
            raise ValueError("Invalid task trust fingerprint.")
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            state = states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"})
            previous = list(state.get("trusted_tasks", []))
            if fingerprint in previous:
                return
            updated = [*previous, fingerprint][-128:]
            states[key] = {**state, "trusted_tasks": updated}
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            with self._workspace_lock:
                states = dict(self.workspace["source_workspaces"])
                state = states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"})
                if previous:
                    states[key] = {**state, "trusted_tasks": previous}
                else:
                    restored = dict(state)
                    restored.pop("trusted_tasks", None)
                    states[key] = restored
                self.stage_workspace(source_workspaces=states)
            raise

    def revoke_trusted_tasks(self, source_key: str | None = None) -> None:
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            state = states.get(key)
            if not state or "trusted_tasks" not in state:
                return
            updated = dict(state)
            updated.pop("trusted_tasks", None)
            states[key] = updated
            self.stage_workspace(source_workspaces=states)
        self.flush_workspace()

    @property
    def repo_formatter_mode(self) -> RepoFormatterMode:
        state = self.workspace["source_workspaces"].get(self.source_key(), {})
        mode = state.get("repo_formatter_mode", "auto")
        return mode if mode in REPO_FORMATTER_MODE_KEYS else "auto"

    @property
    def repo_formatter_executable(self) -> str:
        state = self.workspace["source_workspaces"].get(self.source_key(), {})
        value = state.get("repo_formatter_executable", "")
        return value if isinstance(value, str) else ""

    @property
    def repo_format_on_autosave(self) -> bool:
        state = self.workspace["source_workspaces"].get(self.source_key(), {})
        value = state.get("repo_format_on_autosave", True)
        return value if isinstance(value, bool) else True

    def set_repo_formatter_settings(
        self,
        *,
        mode: RepoFormatterMode | None = None,
        executable: str | None = None,
        format_on_autosave: bool | None = None,
        source_key: str | None = None,
    ) -> None:
        if mode is not None and mode not in REPO_FORMATTER_MODE_KEYS:
            raise ValueError("Invalid repository formatter mode.")
        if executable is not None and not isinstance(executable, str):
            raise ValueError("Invalid repository formatter executable.")
        if format_on_autosave is not None and type(format_on_autosave) is not bool:
            raise ValueError("Invalid format-on-autosave preference.")
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            previous_state = deepcopy(states.get(key))
            state = dict(states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"}))
            if mode is not None:
                if mode == "auto":
                    state.pop("repo_formatter_mode", None)
                else:
                    state["repo_formatter_mode"] = mode
            if executable is not None:
                cleaned = executable.strip()
                if cleaned:
                    state["repo_formatter_executable"] = cleaned
                else:
                    state.pop("repo_formatter_executable", None)
            if format_on_autosave is not None:
                if format_on_autosave:
                    state.pop("repo_format_on_autosave", None)
                else:
                    state["repo_format_on_autosave"] = False
            states[key] = state
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            with self._workspace_lock:
                states = dict(self.workspace["source_workspaces"])
                if previous_state is None:
                    states.pop(key, None)
                else:
                    states[key] = previous_state
                self.stage_workspace(source_workspaces=states)
            raise
        self.invalidate_repo_formatting()

    def trusted_formatter_fingerprints(self, source_key: str | None = None) -> frozenset[str]:
        """Return workspace-scoped trusted repo formatter CLI SHA-256 fingerprints."""
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            state = self.workspace["source_workspaces"].get(key, {})
            items = state.get("trusted_formatters", ())
            return frozenset(item for item in items if isinstance(item, str))

    def is_formatter_trusted(self, fingerprint: str, source_key: str | None = None) -> bool:
        return bool(fingerprint) and fingerprint in self.trusted_formatter_fingerprints(source_key)

    def trust_formatter(self, fingerprint: str, source_key: str | None = None) -> None:
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
            raise ValueError("Invalid formatter trust fingerprint.")
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            state = states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"})
            previous = list(state.get("trusted_formatters", []))
            if fingerprint in previous:
                return
            updated = [*previous, fingerprint][-32:]
            states[key] = {**state, "trusted_formatters": updated}
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            with self._workspace_lock:
                states = dict(self.workspace["source_workspaces"])
                state = states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"})
                if previous:
                    states[key] = {**state, "trusted_formatters": previous}
                else:
                    restored = dict(state)
                    restored.pop("trusted_formatters", None)
                    states[key] = restored
                self.stage_workspace(source_workspaces=states)
            raise

    def revoke_trusted_formatters(self, source_key: str | None = None) -> None:
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            state = states.get(key)
            if not state or "trusted_formatters" not in state:
                return
            updated = dict(state)
            updated.pop("trusted_formatters", None)
            states[key] = updated
            self.stage_workspace(source_workspaces=states)
        self.flush_workspace()

    def _repo_format_dir_key(self, file_path: str) -> str:
        norm = file_path.replace("\\", "/").strip("/")
        if not norm:
            return ""
        parent = Path(norm).parent.as_posix()
        return "" if parent == "." else parent

    def invalidate_repo_formatting(self, home: str = "") -> None:
        with self._repo_format_lock:
            if not home:
                self._repo_format_cache.clear()
            else:
                self._repo_format_cache = {
                    k: v for k, v in self._repo_format_cache.items() if k[1] != home
                }

    def cached_repo_formatting(self, home: str = "", *, file_path: str = "") -> RepoFormatConfig | None:
        """Zero-I/O lookup of cached repo formatting config for the active dbt workspace."""
        if not self.dbt_enabled:
            return None
        target_home = home or self.dbt_project_dir
        if not target_home:
            return None
        key = self.source_key()
        mode = self.repo_formatter_mode
        exe = self.repo_formatter_executable
        folder = self._repo_format_dir_key(file_path)
        with self._repo_format_lock:
            exact = self._repo_format_cache.get((key, target_home, folder, mode, exe))
            if exact is not None:
                return exact
            if folder:
                return self._repo_format_cache.get((key, target_home, "", mode, exe))
            return None

    def refresh_repo_formatting(
        self,
        home: str = "",
        *,
        file_path: str = "",
        repo_root: Path | None = None,
        source_key: str | None = None,
    ) -> RepoFormatConfig | None:
        """Read-only repo config scan (safe to call from a background thread)."""
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            state = self.workspace["source_workspaces"].get(key, {})
            enabled = state.get("dbt_enabled", bool(state.get("dbt_project_dir")))
            target_home = home or state.get("dbt_project_dir", "")
            mode = state.get("repo_formatter_mode", "auto")
            if mode not in REPO_FORMATTER_MODE_KEYS:
                mode = "auto"
            exe = state.get("repo_formatter_executable", "")
            if not isinstance(exe, str):
                exe = ""
        if not enabled or not target_home:
            return None
        user_profile = self.formatting_profile(self.dialect)
        try:
            config = detect_repo_formatting(
                target_home,
                repo_root=repo_root,
                file_path=file_path,
                mode=mode,
                executable_override=exe,
                user_profile=user_profile,
            )
        except (DbtError, OSError, ValueError):
            config = native_repo_format_config(Path(target_home), user_profile, mode=mode)
        folder = self._repo_format_dir_key(file_path)
        with self._repo_format_lock:
            self._repo_format_cache[(key, target_home, folder, mode, exe)] = config
            if not folder:
                # Re-evaluating project root clears stale subfolder entries for the same project.
                for cache_key in list(self._repo_format_cache):
                    if cache_key[0] == key and cache_key[1] == target_home and cache_key[2]:
                        self._repo_format_cache.pop(cache_key, None)
        return config

    def effective_formatting_profile(
        self,
        dialect: str,
        *,
        dbt_context: bool = False,
        file_path: str = "",
    ) -> FormattingProfile:
        """Return repo-matched profile when editing in a configured dbt project, else dialect profile."""
        user_profile = self.formatting_profile(dialect)
        if not dbt_context or not self.dbt_enabled:
            return user_profile
        cached = self.cached_repo_formatting(file_path=file_path)
        if cached is None or not cached.is_repo_managed:
            return user_profile
        return replace(cached.profile, format_as_you_type=user_profile.format_as_you_type)

    def completion_style(
        self,
        dialect: str,
        *,
        dbt_context: bool = False,
        file_path: str = "",
    ) -> CompletionStyle:
        """Return zero-I/O completion casing hints matching active formatting profile."""
        profile = self.effective_formatting_profile(dialect, dbt_context=dbt_context, file_path=file_path)
        cached = self.cached_repo_formatting(file_path=file_path) if (dbt_context and self.dbt_enabled) else None
        hints = cached.hints if (cached is not None and cached.is_repo_managed) else None
        return CompletionStyle(
            keyword_case=profile.keyword_case,
            type_case=profile.type_case,
            function_case=hints.function_case if hints is not None else "preserve",
            literal_case=hints.literal_case if hints is not None else "preserve",
        )

    def repo_style_note(self, *, home: str = "", file_path: str = "") -> str:
        """Return sanitized fixed-vocabulary AI style guidance when repo formatting is active."""
        if not self.dbt_enabled:
            return ""
        cached = self.cached_repo_formatting(home=home, file_path=file_path)
        return repo_style_guidance(cached)

    @property
    def ai_allow_sample_data(self) -> bool:
        """Whether AI tools may read sample records from the current source."""
        return self._settings.document["ai_allow_sample_data"]

    @property
    def ai_allow_schema_refreshes(self) -> bool:
        """Whether AI tools may look up source schema metadata."""
        return self._settings.document["ai_allow_schema_refreshes"]

    @property
    def ai_test_queries(self) -> bool:
        """Whether to check final AI query drafts and attempt SQL repairs."""
        return self._settings.document["ai_test_queries"]

    @property
    def ai_allow_query_execution(self) -> bool:
        """Whether checks may run a query rather than only prepare it."""
        return self._settings.document["ai_allow_query_execution"]

    @property
    def ai_dbt_hooks_authorized(self) -> bool:
        """Explicit authorization for configured post-AI dbt hooks (independent of native SQL checks)."""
        return self._settings.document["ai_dbt_hooks_authorized"]

    @property
    def ai_post_hooks(self) -> tuple[str, ...]:
        """Ordered dbt commands to request after AI file publication; empty means save only."""
        return tuple(self._settings.document["ai_post_hooks"])

    @property
    def omp_bin(self) -> str:
        """Configured OMP executable override (empty means DATAPUG_OMP_BIN or PATH)."""
        return self._settings.document["omp_bin"]

    @property
    def ai_task_elapsed_seconds(self) -> int:
        return self._settings.document["ai_task_elapsed_seconds"]

    @property
    def ai_sandbox_cpus(self) -> int:
        return self._settings.document["ai_sandbox_cpus"]

    @property
    def ai_sandbox_memory_mb(self) -> int:
        return self._settings.document["ai_sandbox_memory_mb"]

    @property
    def ai_sandbox_command_timeout(self) -> int:
        return self._settings.document["ai_sandbox_command_timeout"]

    def ai_execution_mode(self, source_key: str | None = None) -> str:
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            mode = self.workspace["source_workspaces"].get(key, {}).get("ai_execution_mode", DEFAULT_AI_EXECUTION_MODE)
            return mode if mode in AI_EXECUTION_MODES else DEFAULT_AI_EXECUTION_MODE

    def set_ai_execution_mode(self, mode: str, source_key: str | None = None) -> None:
        if mode not in AI_EXECUTION_MODES:
            raise ValueError("Choose overlay, sandbox, or trusted_host execution mode.")
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            prev = deepcopy(states.get(key))
            state = dict(states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"}))
            if mode == DEFAULT_AI_EXECUTION_MODE:
                state.pop("ai_execution_mode", None)
            else:
                state["ai_execution_mode"] = mode
            states[key] = state
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            with self._workspace_lock:
                states = dict(self.workspace["source_workspaces"])
                if prev is None:
                    states.pop(key, None)
                else:
                    states[key] = prev
                self.stage_workspace(source_workspaces=states)
            raise
        self.ai_execution_permission_revision += 1

    def ai_sandbox_network(self, source_key: str | None = None) -> bool:
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            return self.workspace["source_workspaces"].get(key, {}).get("ai_sandbox_network") is True

    def set_ai_sandbox_network(self, enabled: bool, source_key: str | None = None) -> None:
        if type(enabled) is not bool:
            raise ValueError("Invalid sandbox network preference.")
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            prev = deepcopy(states.get(key))
            state = dict(states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"}))
            if enabled:
                state["ai_sandbox_network"] = True
            else:
                state.pop("ai_sandbox_network", None)
            states[key] = state
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            with self._workspace_lock:
                states = dict(self.workspace["source_workspaces"])
                if prev is None:
                    states.pop(key, None)
                else:
                    states[key] = prev
                self.stage_workspace(source_workspaces=states)
            raise
        self.ai_execution_permission_revision += 1

    def ai_additional_roots(self, source_key: str | None = None) -> tuple[str, ...]:
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            raw = self.workspace["source_workspaces"].get(key, {}).get("ai_additional_roots", ())
            return tuple(item for item in raw if isinstance(item, str) and item.strip())

    def set_ai_additional_roots(self, roots: Sequence[str], source_key: str | None = None) -> None:
        cleaned = list(dict.fromkeys(item.strip() for item in roots if isinstance(item, str) and item.strip()))
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            prev = deepcopy(states.get(key))
            state = dict(states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"}))
            if cleaned:
                state["ai_additional_roots"] = cleaned
            else:
                state.pop("ai_additional_roots", None)
            states[key] = state
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            with self._workspace_lock:
                states = dict(self.workspace["source_workspaces"])
                if prev is None:
                    states.pop(key, None)
                else:
                    states[key] = prev
                self.stage_workspace(source_workspaces=states)
            raise
        self.ai_execution_permission_revision += 1

    def ai_isolated_target(self, source_key: str | None = None) -> str:
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            val = self.workspace["source_workspaces"].get(key, {}).get("ai_isolated_target", "")
            return val if isinstance(val, str) else ""

    def set_ai_isolated_target(self, target_name: str, source_key: str | None = None) -> None:
        cleaned = target_name.strip()
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            prev = deepcopy(states.get(key))
            state = dict(states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"}))
            if cleaned:
                state["ai_isolated_target"] = cleaned
            else:
                state.pop("ai_isolated_target", None)
            states[key] = state
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            with self._workspace_lock:
                states = dict(self.workspace["source_workspaces"])
                if prev is None:
                    states.pop(key, None)
                else:
                    states[key] = prev
                self.stage_workspace(source_workspaces=states)
            raise
        self.ai_execution_permission_revision += 1

    def ai_dbt_target_grants(self, source_key: str | None = None) -> dict[str, tuple[str, ...]]:
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            raw = self.workspace["source_workspaces"].get(key, {}).get("ai_dbt_target_grants", {})
            if not isinstance(raw, dict):
                return {}
            return {k: tuple(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, list)}

    def set_ai_dbt_target_grants(self, grants: Mapping[str, Sequence[str]], source_key: str | None = None) -> None:
        normalized = {k: list(dict.fromkeys(v)) for k, v in grants.items() if k and v}
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            prev = deepcopy(states.get(key))
            state = dict(states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"}))
            if normalized:
                state["ai_dbt_target_grants"] = normalized
            else:
                state.pop("ai_dbt_target_grants", None)
            states[key] = state
            self.stage_workspace(source_workspaces=states)
        try:
            self.flush_workspace()
        except ValueError:
            with self._workspace_lock:
                states = dict(self.workspace["source_workspaces"])
                if prev is None:
                    states.pop(key, None)
                else:
                    states[key] = prev
                self.stage_workspace(source_workspaces=states)
            raise
        self.ai_execution_permission_revision += 1

    @property
    def ai_completion(self) -> bool:
        """Whether typing pauses may request provider SQL completion proposals."""
        return self._settings.document["ai_completion"]

    @property
    def ai_auto_document_pages(self) -> bool:
        """Whether successful SQL runs automatically document blank page details in the background."""
        return self._settings.document["ai_auto_document_pages"]

    @property
    def entry_screen(self) -> bool:
        """Whether startup plays the optional terminal entry animation."""
        return self._settings.document["entry_screen"]

    @property
    def setup_guide(self) -> str:
        """The last explicitly saved guide outcome (empty if never dismissed)."""
        return self._settings.document["setup_guide"]

    @property
    def update_mode(self) -> str:
        """Disable startup checks if the saved update preference could not be read."""
        return "off" if self._settings.error else self._settings.document["update_mode"]

    def auto_update_authorized(self) -> bool:
        """A queued update needs explicit consent that is still current at exit."""
        return self.update_mode == "auto" and self._settings.matches_saved_snapshot()

    @property
    def completion_keys(self) -> dict[str, str]:
        """The effective IntelliSense shortcuts, independent of the workspace."""
        return dict(self._settings.document["completion_keys"])

    @property
    def keybindings(self) -> dict[str, str]:
        """Custom keybinding overrides across Query Editing, Lineage, Menus, and Global scopes."""
        return dict(self._settings.document["keybindings"])

    @property
    def keymap(self) -> dict[str, str]:
        """Combined effective keymap applied to Textual widgets."""
        return {**self.completion_keys, **self.keybindings}

    @property
    def theme(self) -> str:
        """The saved application palette, independent of the current workspace."""
        return self._settings.document["theme"]

    @property
    def ai_remember_key(self) -> bool:
        """Whether the selected provider's key and headers may enter the OS vault."""
        return self._ai_provider(self.active_ai_provider)["remember"] if self.active_ai_provider else True

    @property
    def ai_providers(self) -> list[dict]:
        """Saved provider profiles, including session-only secrets, as isolated copies."""
        return deepcopy(self._settings.document["ai_providers"])

    @property
    def active_ai_provider(self) -> str:
        return self._settings.document["ai_active_provider"]

    def _ai_provider(self, provider_id: str) -> dict:
        for profile in self._settings.document["ai_providers"]:
            if profile["id"] == provider_id:
                return profile
        raise ValueError("The selected AI provider is not registered.")

    def ai_provider_missing_secrets(self, provider_id: str) -> frozenset[str]:
        self._ai_provider(provider_id)
        return frozenset(self._settings.missing_ai_credentials.get(provider_id, ()))

    def ai_provider_config(self, provider_id: str) -> AIConfig:
        profile = self._ai_provider(provider_id)
        config_type = _MissingAIConfig if self.ai_provider_missing_secrets(provider_id) else AIConfig
        return config_type(**profile["config"])

    def _save_provider_settings(self, document: dict) -> None:
        before = (self.active_ai_provider, asdict(self.ai_config), self.ai_credentials_missing)
        shared = self.ai_allow_schema_refreshes
        execution = (
            self.ai_test_queries, self.ai_allow_query_execution, self.ai_dbt_hooks_authorized,
            self.ai_post_hooks, self.omp_bin, self.ai_task_elapsed_seconds,
            self.ai_sandbox_cpus, self.ai_sandbox_memory_mb, self.ai_sandbox_command_timeout,
        )
        self._settings.save(document)
        if shared != self.ai_allow_schema_refreshes:
            self.ai_schema_permission_revision += 1
        if execution != (
            self.ai_test_queries, self.ai_allow_query_execution, self.ai_dbt_hooks_authorized,
            self.ai_post_hooks, self.omp_bin, self.ai_task_elapsed_seconds,
            self.ai_sandbox_cpus, self.ai_sandbox_memory_mb, self.ai_sandbox_command_timeout,
        ):
            self.ai_execution_permission_revision += 1
        self.ai_credentials_missing = self._settings.ai_credentials_missing
        self.ai_config = self.ai_provider_config(self.active_ai_provider) if self.active_ai_provider else AIConfig()
        after = (self.active_ai_provider, asdict(self.ai_config), self.ai_credentials_missing)
        if before != after:
            self.ai_provider_revision += 1

    def save_ai_provider(
        self, name: str, config: AIConfig, *, provider_id: str | None = None, remember: bool = True,
    ) -> str:
        """Atomically create/update and activate a named provider without network IO."""
        document = deepcopy(self._settings.document)
        if provider_id is not None:
            self._ai_provider(provider_id)
        else:
            provider_id = str(uuid4())
        profile = {"id": provider_id, "name": name, "config": asdict(config), "remember": remember}
        for index, previous in enumerate(document["ai_providers"]):
            if previous["id"] == provider_id:
                document["ai_providers"][index] = profile
                break
        else:
            document["ai_providers"].append(profile)
        document["ai_active_provider"] = provider_id
        self._save_provider_settings(document)
        return provider_id

    def select_ai_provider(self, provider_id: str) -> None:
        self._ai_provider(provider_id)
        if provider_id != self.active_ai_provider:
            self._save_provider_settings({**self._settings.document, "ai_active_provider": provider_id})

    def delete_ai_provider(self, provider_id: str) -> None:
        self._ai_provider(provider_id)
        document = deepcopy(self._settings.document)
        document["ai_providers"] = [profile for profile in document["ai_providers"] if profile["id"] != provider_id]
        if document["ai_active_provider"] == provider_id:
            document["ai_active_provider"] = document["ai_providers"][0]["id"] if document["ai_providers"] else ""
        self._save_provider_settings(document)

    def formatting_profile(self, dialect: str) -> FormattingProfile:
        overrides = self._settings.document["formatting"].get(dialect)
        return FormattingProfile(**overrides) if overrides else DEFAULT_FORMATTING

    @property
    def completion_auto_from(self) -> bool:
        return self._settings.document["completion_auto_from"]

    @property
    def completion_auto_cte_from(self) -> bool:
        return self._settings.document["completion_auto_cte_from"]

    @property
    def completion_qualify_columns(self) -> bool:
        return self._settings.document["completion_qualify_columns"]

    def update_settings(
        self, *, intellisense: bool | None = None,
        completion_keys: dict[str, str] | None = None,
        keybindings: dict[str, str] | None = None,
        completion_auto_from: bool | None = None,
        completion_auto_cte_from: bool | None = None,
        completion_qualify_columns: bool | None = None,
        panes: dict[str, bool] | None = None, source: str | None = None,
        dialect: str | None = None, ai: AIConfig | None = None,
        default_rows: int | None = None, ai_auto_accept: bool | None = None,
        ai_allow_sample_data: bool | None = None,
        ai_allow_schema_refreshes: bool | None = None,
        ai_test_queries: bool | None = None,
        ai_allow_query_execution: bool | None = None,
        ai_dbt_hooks_authorized: bool | None = None,
        ai_post_hooks: tuple[str, ...] | list[str] | EllipsisType = ...,
        ai_completion: bool | None = None,
        ai_auto_document_pages: bool | None = None,
        omp_bin: str | None = None,
        ai_task_elapsed_seconds: int | None = None,
        ai_sandbox_cpus: int | None = None,
        ai_sandbox_memory_mb: int | None = None,
        ai_sandbox_command_timeout: int | None = None,
        pane_sizes: dict[str, int] | None = None,
        value_cache_enabled: bool | None = None,
        value_cache_limit: int | None = None,
        entry_screen: bool | None = None,
        setup_guide: str | None = None,
        update_mode: str | EllipsisType = ...,
        theme: str | None = None,
        formatting: dict[str, FormattingProfile] | None = None,
        remember_ai_key: bool | None = None,
    ) -> None:
        """Save explicit preference changes before applying them to the session.

        Temporary source contexts and unsaved provider forms never call this.
        A failed write leaves both the live state and the saved file untouched.
        """
        document = deepcopy(self._settings.document)
        if intellisense is not None:
            document["intellisense"] = intellisense
        if completion_keys is not None:
            document["completion_keys"] = completion_keys
        if keybindings is not None:
            document["keybindings"] = keybindings
        if completion_auto_from is not None:
            document["completion_auto_from"] = completion_auto_from
        if completion_auto_cte_from is not None:
            document["completion_auto_cte_from"] = completion_auto_cte_from
        if completion_qualify_columns is not None:
            document["completion_qualify_columns"] = completion_qualify_columns
        if entry_screen is not None:
            document["entry_screen"] = entry_screen
        if setup_guide is not None:
            document["setup_guide"] = setup_guide
        if update_mode is not ...:
            document["update_mode"] = update_mode
        if theme is not None:
            document["theme"] = theme
        if formatting is not None:
            document["formatting"].update({key: asdict(profile) for key, profile in formatting.items()})
        if panes is not None:
            document["panes"] = {**document["panes"], **panes}
        if pane_sizes is not None:
            document["pane_sizes"] = {**document["pane_sizes"], **pane_sizes}
        if source is not None:
            if source not in self.sources:
                raise ValueError("The selected data source is not registered.")
            document["source"] = self.source_key(source)
        intrinsic = self.sources[source].dialect if source is not None else self.source.dialect
        if dialect is not None and dialect != intrinsic:
            raise ValueError("SQL dialect is intrinsic to the selected source.")
        if ai is not None or remember_ai_key is not None:
            if self.active_ai_provider:
                profile = next(profile for profile in document["ai_providers"] if profile["id"] == self.active_ai_provider)
            else:
                profile = {"id": str(uuid4()), "name": "Default", "config": asdict(AIConfig()), "remember": True}
                document["ai_providers"].append(profile)
                document["ai_active_provider"] = profile["id"]
            if ai is not None:
                profile["config"] = asdict(ai)
            if remember_ai_key is not None:
                profile["remember"] = remember_ai_key
        if default_rows is not None:
            document["default_rows"] = default_rows
        if ai_auto_accept is not None:
            document["ai_auto_accept"] = ai_auto_accept
        if ai_allow_sample_data is not None:
            document["ai_allow_sample_data"] = ai_allow_sample_data
        if ai_allow_schema_refreshes is not None:
            document["ai_allow_schema_refreshes"] = ai_allow_schema_refreshes
        if ai_test_queries is not None:
            document["ai_test_queries"] = ai_test_queries
        if ai_allow_query_execution is not None:
            document["ai_allow_query_execution"] = ai_allow_query_execution
        if ai_dbt_hooks_authorized is not None:
            document["ai_dbt_hooks_authorized"] = ai_dbt_hooks_authorized
        if ai_post_hooks is not ...:
            document["ai_post_hooks"] = ai_post_hooks
        if ai_completion is not None:
            document["ai_completion"] = ai_completion
        if ai_auto_document_pages is not None:
            document["ai_auto_document_pages"] = ai_auto_document_pages
        if omp_bin is not None:
            document["omp_bin"] = omp_bin
        if ai_task_elapsed_seconds is not None:
            document["ai_task_elapsed_seconds"] = ai_task_elapsed_seconds
        if ai_sandbox_cpus is not None:
            document["ai_sandbox_cpus"] = ai_sandbox_cpus
        if ai_sandbox_memory_mb is not None:
            document["ai_sandbox_memory_mb"] = ai_sandbox_memory_mb
        if ai_sandbox_command_timeout is not None:
            document["ai_sandbox_command_timeout"] = ai_sandbox_command_timeout
        if value_cache_enabled is not None:
            document["value_cache_enabled"] = value_cache_enabled
        if value_cache_limit is not None:
            document["value_cache_limit"] = value_cache_limit
        self._save_provider_settings(document)
        if setup_guide:
            self.offer_setup_guide = False
        with self._value_cache_lock:
            enabled = self._settings.document["value_cache_enabled"]
            limit = self._settings.document["value_cache_limit"]
            if (enabled, limit) != (self.value_cache_enabled, self.value_cache_limit):
                self.value_cache_enabled, self.value_cache_limit = enabled, limit
                self.clear_value_cache()
        if intellisense is not None:
            self.intellisense = intellisense
        if panes is not None:
            self.pane_visibility = dict(self._settings.document["panes"])
        if pane_sizes is not None:
            self.pane_sizes = dict(self._settings.document["pane_sizes"])
        if source is not None:
            self.set_active(source)
        if default_rows is not None:
            self.default_rows = default_rows

    def open_page_ids(self) -> list[str]:
        """Return this source's open drafts, least recently active first."""
        workspace = self.workspace
        source = self.source_key()
        state = workspace["source_workspaces"].get(source, {})
        if "open_pages" in state:
            if not state["open_pages"]:
                return []
            valid = {p["id"] for p in workspace["pages"] if p["source"] == source}
            return [key for key in state["open_pages"] if key in valid]

        selected = state.get("document_id")
        active = None
        pinned = []
        for page in workspace["pages"]:
            if page["id"] == selected:
                active = page
            elif page["source"] == source and page.get("pinned"):
                pinned.append(page["id"])
        if active is not None:
            if active["source"] == source and any(active.get(field) for field in
                                                  ("document", "dbt_file", "title", "description", "pinned")):
                pinned.append(active["id"])
        elif (selected and source == workspace["source"] and selected == workspace["document_id"]
              and workspace["document"]):
            # A legacy draft may exist only in the top-level editor snapshot.
            pinned.append(selected)
        return pinned

    def save_workspace(self, **changes) -> None:
        self.stage_workspace(**changes)
        self.flush_workspace()

    def stage_workspace(self, *, dbt_views: dict[str, str | bool] | None = None,
                        dbt_file: dict[str, str] | None = None,
                        open_pages: list[str] | None = None,
                        page_details: Mapping[str, str | bool] | None = None, **changes) -> None:
        """Publish a new in-memory snapshot without waiting for the disk writer."""
        with self._workspace_lock:
            document = {**self.workspace, **deepcopy(changes)}
            if document["document"] is not None:
                page = next((page for page in document["pages"]
                             if page["id"] == document["document_id"]), None)
                snapshot = {"title": "", "description": "", **(page or {}), **(page_details or {}),
                            "id": document["document_id"], **{key: deepcopy(document[key]) for key in
                            ("document", "cursor", "source", "dialect")}}
                if dbt_views is not None:
                    snapshot["dbt_views"] = dict(dbt_views)
                if dbt_file is not None:
                    snapshot["dbt_file"] = dict(dbt_file)
                document["pages"] = [snapshot if item["id"] == snapshot["id"] else item
                                     for item in document["pages"]]
                if page is None:
                    document["pages"].append(snapshot)
            source_workspaces = deepcopy(document["source_workspaces"])
            state = source_workspaces.setdefault(document["source"], {
                "document_id": "", "function_draft": None, "active_view": "workspace",
            })
            state["document_id"] = document["document_id"]
            state["active_view"] = document["active_view"]
            if open_pages is not None:
                state["open_pages"] = open_pages.copy()
            if "function_draft" in changes:
                draft = document["function_draft"]
                key = draft["source"] if draft is not None else document["source"]
                state = source_workspaces.setdefault(key, {
                    "document_id": "", "function_draft": None, "active_view": "workspace",
                })
                state["function_draft"] = deepcopy(draft)
                state["active_view"] = document["active_view"]
            document["source_workspaces"] = source_workspaces
            sources = dict(document["sources"])
            for source in self.sources.values():
                if source.con is not None:
                    sources[self.source_key(source.id)] = {
                        "id": source.id, "display": source.display, "kind": source.kind,
                        "path": source.connection_key if source.kind == "parquet" else "",
                    }
            document["sources"] = sources
            self.workspace = document
            self._workspace_revision += 1

    @contextmanager
    def guard_dbt_files(self, home: str, *paths: str, folders: tuple[str, ...] = ()) -> Iterator[None]:
        """Serialize a reviewed file change and its nested save with other workspace writers."""
        with self._workspace_write_lock, ExitStack() as guard:
            with self._workspace_lock:
                pages = self.workspace["pages"]
            try:
                guard.enter_context(self._workspace.guard_project_files(home, paths, pages, folders=folders))
            except ValueError as exc:
                raise DbtError(str(exc)) from None
            except OSError:
                raise DbtError("Could not lock or read the workspace. No project files were changed.") from None
            yield

    def flush_workspace(self) -> None:
        """Serialize writers, then capture the latest snapshot; no state lock during I/O."""
        with self._workspace_write_lock:
            with self._workspace_lock:
                revision = self._workspace_revision
                if not self.workspace_error and (revision == self._written_workspace_revision
                                                 or self.workspace == self._workspace.document):
                    self._written_workspace_revision = revision
                    return
                document = deepcopy(self.workspace)
            try:
                self._workspace.save(document)
            except ValueError as exc:
                self.workspace_error = str(exc)
                raise
            with self._workspace_lock:
                self.workspace = self._include_workspace_recoveries(self.workspace)
            self._written_workspace_revision = revision
            self.workspace_error = ""

    def _include_workspace_recoveries(self, workspace: dict) -> dict:
        published = self._workspace.include_recovered_pages(workspace)
        if published is not workspace:
            self._workspace_notice = "Another session edited the same page. Open Pages to compare the Recovered copy."
        return published

    def take_workspace_notice(self) -> str:
        with self._workspace_lock:
            notice, self._workspace_notice = self._workspace_notice, ""
            return notice

    def ai_usage(self, source_key: str | None = None) -> dict:
        """Read counters using a stable workspace key, not a reusable source slug."""
        key = self.source_key() if source_key is None else source_key
        with self._workspace_lock:
            return deepcopy(self.workspace["ai_usage"].get(key, empty_ai_usage()))

    def _record_ai_usage(self, source_key: str, kind: str, increments: dict[str, int]) -> None:
        if not increments:
            return
        with self._workspace_lock:
            usage = deepcopy(self.workspace["ai_usage"])
            counts = usage.setdefault(source_key, empty_ai_usage())[kind]
            for field, amount in increments.items():
                counts[field] += amount
            self.stage_workspace(ai_usage=usage)
        try:
            self.flush_workspace()
        except ValueError:
            # Accounting failure cannot fail or retry a provider call.
            pass

    def ai_usage_recorder(self, source_key: str, kind: str) -> UsageCallback:
        """One recorder per logical submission; count the first chat dispatch as a turn."""
        first = True

        def record(event: str, usage: AIUsage | None) -> None:
            nonlocal first
            if event == "request":
                self._record_ai_usage(source_key, kind, {"requests": 1, **({"turns": 1} if first and kind == "chat" else {})})
                first = False
            elif event == "usage" and usage is not None:
                increments = {}
                for field in AI_TOKEN_FIELDS:
                    if (value := getattr(usage, field)) is not None:
                        increments[field] = value
                        increments[field + "_requests"] = 1
                if increments:
                    increments["usage_requests"] = 1
                    self._record_ai_usage(source_key, kind, increments)

        return record

    def record_ai_accept(self, source_key: str, kind: str, *, automatic: bool = False) -> None:
        """Count an applied proposal once, separately from who chose to apply it."""
        self._record_ai_usage(source_key, kind, {"accepts": 1, "auto_accepts" if automatic else "manual_accepts": 1})

    def load_chats(self) -> dict[str, dict]:
        """Return independent saved conversations, never executable request state."""
        with self._workspace_lock:
            return deepcopy(self.workspace["chats"])

    def load_chat(self, key: str) -> dict | None:
        with self._workspace_lock:
            return deepcopy(self.workspace["chats"].get(key))

    def save_chat(self, key: str, chat: dict | None) -> None:
        with self._workspace_lock:
            chats = dict(self.workspace["chats"])
            if chat is None:
                chats.pop(key, None)
            else:
                chats[key] = deepcopy(chat)
            self.stage_workspace(chats=chats)
        self.flush_workspace()

    def delete_chats(self, keys: list[str]) -> None:
        """Keep removals in memory on failure, so later autosaves cannot revive them."""
        with self._workspace_lock:
            removed = set(keys)
            self.stage_workspace(chats={key: chat for key, chat in self.workspace["chats"].items()
                                        if key not in removed})
        self.flush_workspace()

    def _record_history(self, entry: HistoryEntry, outcome: RunOutcome) -> None:
        with self._workspace_lock:
            self._history.insert(0, entry)
            self.history_for(entry.target).insert(0, entry)
            self.stage_workspace(history=[asdict(item) for item in self._history])
        try:
            self.flush_workspace()
        except ValueError as exc:
            # SQL already ran; a disk error must not suggest retrying it.
            outcome.status += f" · history not saved: {exc}"


    @staticmethod
    def _source_identity(source: DataSource) -> str:
        if source.workspace_key:
            return source.workspace_key
        return workspace_key(physical_target(source) or source.id, source.workspace_id)

    def source_key(self, source_id: str | None = None) -> str:
        source_id = self.active_id if source_id is None else source_id
        source = self.sources.get(source_id)
        return self._source_identity(source) if source is not None else source_id

    def source_connected(self, source_id: str | None = None) -> bool:
        source = self.sources.get(self.active_id if source_id is None else source_id)
        return source is not None and source.con is not None and not getattr(source.con, "closed", False)

    def preflight_run(self, source: DataSource) -> bool:
        """Check a captured Run target in its reserved worker, before user SQL.

        True permits one dispatch, False permits reconnect, EngineError stops
        the submission. The caller rechecks cancellation and target identity
        after this check and any reconnect. Never call as a post-error retry.
        """
        if self.sources.get(source.id) is not source:
            raise EngineError("Run target changed; nothing was executed")
        return preflight_source(source)


    def restore_source(self, key: str, *, activate: bool = True) -> str:
        """Restore saved target identity without opening a file or connection."""
        key = self.source_key(key)
        source_id = next((name for name in self.sources if self.source_key(name) == key), None)
        if source_id is None:
            saved = self.workspace["sources"].get(key, {})
            profile = self.saved_source_profile(key)
            label = (profile.get("display") if profile else None) or saved.get("display") or key
            is_parquet = saved.get("kind") == "parquet" or (profile and profile.get("kind") == "parquet")
            is_d1 = saved.get("kind") == "d1-live" or is_d1_key(key)
            target, _ = split_workspace_key(key)
            if profile:
                target = _profile_target(profile)
            if self._memory.error and not is_parquet:
                target = ""  # A possibly retargeted network profile could not be loaded.
            dialect = "sqlite" if is_d1 else "duckdb" if is_parquet else "postgres"
            if key.startswith("dbt:"):
                dialect = self.workspace["source_workspaces"].get(key, {}).get("dbt_dialect", dialect)
            source_id = key
            self.sources[key] = DataSource(
                id=key, display=f"{label} · disconnected", doc="Reconnect explicitly to use this target.",
                kind="disconnected", dialect=dialect,
                connection_key=target, workspace_key=key,
            )
        self._hydrate_cached_schema(self.sources[source_id])
        if activate:
            self.set_active(source_id)
        return source_id




    def _save_memory(self, fns: dict[str, FnDef],
                     postgres_profiles: list[dict[str, str]] | None = None,
                     d1_profiles: list[dict[str, str]] | None = None,
                     *, persistent: str | None = None) -> None:
        functions = {**self._source_functions, self.source_key(): fns}
        durable = {}
        for group, profiles in (
            ("postgres_profiles", self.postgres_profiles if postgres_profiles is None else postgres_profiles),
            ("d1_profiles", self.d1_profiles if d1_profiles is None else d1_profiles),
        ):
            saved = {profile_key(profile): profile for profile in self._memory.document[group]}
            durable[group] = []
            for profile in profiles:
                identity = profile_key(profile)
                if identity in self._session_only and identity != persistent:
                    if identity in saved:
                        durable[group].append(saved[identity])
                else:
                    durable[group].append(profile)
        self._memory.save({key: [
            {"name": fn.name, "params": list(fn.params), "body": fn.body, "description": fn.doc,
             **({"param_types": list(fn.param_types)} if fn.param_types else {})}
            for fn in definitions.values()
        ] for key, definitions in functions.items()}, **durable)



    def remembers_credentials(self, profile: dict) -> bool:
        return profile.get("remember", True) and profile_key(profile) not in self._session_only

    def remember_postgres(self, profile: dict[str, str], *, persist: bool = True) -> None:
        """Keep credentials session-only unless explicitly remembered."""
        profile = {key: value for key, value in profile.items() if key not in ("kind", "remember")}
        profile["port"] = str(int(profile["port"]))
        profile = self._memory.validate_profile(profile)
        identity = profile_key(profile)
        profiles = _replace_profile(self.postgres_profiles, identity, profile)
        if persist:
            self._save_memory(self.fns, profiles, persistent=identity)
            self._session_only.discard(identity)
        else:
            self._session_only.add(identity)
        self.postgres_profiles = profiles


    def remember_d1(self, profile: dict[str, str], *, persist: bool = True) -> None:
        """Remember a resolved D1 target; later saves never promote session secrets."""
        profile = {key: value for key, value in profile.items() if key not in ("kind", "remember")}
        profile = self._memory.validate_d1_profile(profile)
        profile["display"] = profile["display"].replace(profile["api_token"], "[redacted]")
        identity = profile_key(profile)
        profiles = _replace_profile(self.d1_profiles, identity, profile)
        if persist:
            self._save_memory(self.fns, d1_profiles=profiles, persistent=identity)
            self._session_only.discard(identity)
        else:
            self._session_only.add(identity)
        self.d1_profiles = profiles

    # -- the active source --------------------------------------------------

    @property
    def source(self) -> DataSource:
        """The active datasource."""
        return self.sources[self.active_id]


    def saved_source_profile(self, source_id: str) -> dict | None:
        """Resolve an explicit reconnect request without contacting its target."""
        source_id = self.source_key(source_id)
        for kind, profiles in (("postgres-live", self.postgres_profiles), ("d1-live", self.d1_profiles)):
            for profile in profiles:
                if profile_key(profile) == source_id:
                    return {**profile, "kind": kind}
        saved = self.workspace["sources"].get(source_id, {})
        target, workspace_id = split_workspace_key(source_id)
        scope = {"workspace_id": workspace_id} if workspace_id else {}
        if saved.get("kind") == "parquet" and saved["path"]:
            if saved["path"] != target:
                scope["workspace_key"] = source_id
            return {"kind": "parquet", "path": saved["path"], "display": saved["display"], **scope}
        if is_d1_key(source_id):
            _, account_id, database = target.split(":")
            return {"kind": "d1-live", "account_id": account_id, "database": database,
                    "api_token": "", "display": saved.get("display", database), "credentials_missing": True, **scope}
        if workspace_id and saved.get("kind") == "postgres-live":
            template = connection_template(source_id, saved["kind"], saved["display"])
            if template is not None:
                return {**template, **scope, "password": "", "credentials_missing": True}
        return None

    def connection_templates(self) -> dict[str, dict]:
        """Public connection fields only, even when the profile contains a decrypted login."""
        targets = {key: template for key, saved in self.workspace["sources"].items()
                   if (template := connection_template(key, saved["kind"], saved["display"], saved["path"])) is not None}
        for kind, profiles in (("postgres-live", self.postgres_profiles), ("d1-live", self.d1_profiles)):
            for profile in profiles:
                targets[profile_key(profile)] = {"kind": kind, "display": profile["display"],
                                                 **{field: profile[field] for field in _PROFILE_FIELDS[kind]}}
        for source in self.sources.values():
            if source.kind == "disconnected":
                continue
            key = self._source_identity(source)
            fields = source.postgres if source.kind == "postgres-live" else source.d1
            if source.kind in _PROFILE_FIELDS and all(field in fields for field in _PROFILE_FIELDS[source.kind]):
                targets[key] = {"kind": source.kind, "display": source.display,
                                **{field: fields[field] for field in _PROFILE_FIELDS[source.kind]}}
            elif template := connection_template(key, source.kind, source.display, source.connection_key):
                targets[key] = template
        return targets

    def connection_edit_profile(self, key: str) -> tuple[dict, bool]:
        """Read a fresh form draft without changing the active workspace or opening a driver."""
        template = self.connection_templates().get(key)
        if template is None:
            raise ConnectionEditError("This connection is no longer configured.")
        kind = template["kind"]
        if kind == "parquet":
            return template, False
        secret = "password" if kind == "postgres-live" else "api_token"
        profiles = self.postgres_profiles if kind == "postgres-live" else self.d1_profiles
        saved = next((item for item in profiles if profile_key(item) == key), None)
        if saved is not None:
            template[secret] = saved[secret]
            if saved.get("credentials_missing"):
                template["credentials_missing"] = True
            return template, self.remembers_credentials(saved)
        source = next((s for s in self.sources.values() if self._source_identity(s) == key), None)
        template[secret] = getattr(source.con, "api_token", "") if source and kind == "d1-live" else ""
        if not template[secret]:
            template["credentials_missing"] = True
        return template, False

    def apply_connection_edit(self, key: str, source: DataSource, profile: dict, *, remember: bool) -> None:
        """Publish a tested handle only after its one authoritative store commits.

        On failure the caller still owns the new handle; the registry and the
        previous connection (including its transaction) are untouched.
        """
        current, _ = self.connection_edit_profile(key)
        if (source.kind != current["kind"] or profile.get("kind") != source.kind
                or source.con is None or getattr(source.con, "closed", False)
                or any(source is item or source.con is item.con for item in self.sources.values())):
            raise ConnectionEditError("A newly connected source of the original type is required.")
        originals = [s for s in self.sources.values() if self._source_identity(s) == key]
        original = next((s for s in originals if s.id == self.active_id), next(iter(originals), None))
        saved_id = self.workspace["sources"].get(key, {}).get("id") or key
        source_id = original.id if original else saved_id
        if not original and source_id in self.sources:
            source_id = self.next_source_id(source.kind)
        source.workspace_key = key
        source.workspace_id = split_workspace_key(key)[1]
        with ExitStack() as locks:
            if self.busy:
                raise ConnectionEditError("A connection is busy. Wait for the operation to finish, then save again.")
            for item in originals:
                if not item._lock.acquire(blocking=False):
                    raise ConnectionEditError("This connection is busy. Wait for the operation to finish, then save again.")
                locks.callback(item._lock.release)
                if transaction_open(item):
                    raise ConnectionEditError("Commit or roll back the open transaction before editing this connection.")
            try:
                if source.kind != "parquet":
                    self._save_edited_profile(key, source, profile, current, remember=remember)
                elif not source.connection_key:
                    raise ConnectionEditError("A connected local Parquet file is required.")
                # Network profiles own their public fields and vault references
                # in memory.json. Parquet has no login; its path lives in workspace.json.
                record = {"id": source_id, "display": source.display, "kind": source.kind,
                          "path": source.connection_key if source.kind == "parquet" else ""}
                with self._workspace_write_lock, self._workspace_lock:
                    document = {**self.workspace, "sources": {**self.workspace["sources"], key: record}}
                    if source.kind == "parquet":
                        self._workspace.save(document)
                        document = self._include_workspace_recoveries(document)
                    self.workspace = document
                    self._workspace_revision += 1
                    if source.kind == "parquet":
                        self._written_workspace_revision = self._workspace_revision
            except (ConnectionEditError, CredentialError):
                raise
            except Exception:
                raise ConnectionEditError("Could not save the connection. Check its details and local storage, then retry.") from None
            source.id = source_id
            with self._value_cache_lock:
                self.clear_value_cache(key)
                for item in originals:
                    self._schema_snapshots.pop(item.id, None)
                    self._hydrated_schemas.pop(item.id, None)
                    if item.id != source_id:
                        del self.sources[item.id]
                self.sources[source_id] = source
            for item in originals:
                try:
                    close_source(item)
                except Exception:
                    pass  # The replacement has committed; never report a failed save now.
        self.cache_source_schema(source)
        if source_id == self.active_id:
            self.refresh_schema()

    def _save_edited_profile(self, key: str, source: DataSource, entered: dict, current: dict, *, remember: bool) -> None:
        postgres = source.kind == "postgres-live"
        group, secret = ("postgres_profiles", "password") if postgres else ("d1_profiles", "api_token")
        fields = source.postgres if postgres else source.d1
        # Never copy arbitrary form or driver metadata to disk. D1 names must
        # already have been resolved to a UUID, and PG defaults normalized.
        profile = {field: fields[field] for field in _PROFILE_FIELDS[source.kind]}
        profile.update(display=source.display, workspace_key=key)
        if source.workspace_id:
            profile["workspace_id"] = source.workspace_id
        profile[secret] = entered[secret]
        if entered.get("credentials_missing") or (current.get("credentials_missing") and not profile[secret]):
            raise CredentialError("Re-enter missing credentials before saving the connection.")
        durable = self._memory.document[group]
        previous = next((p for p in durable if profile_key(p) == key), {})
        for value in (profile[secret], current.get(secret), previous.get(secret)):
            if value:
                profile["display"] = profile["display"].replace(value, "[redacted]")
        if postgres:
            profile["port"] = str(int(profile["port"]))
            profile = self._memory.validate_profile(profile)
        else:
            profile = self._memory.validate_d1_profile(profile)
        if not remember:
            profile["remember"] = False
        updated = _replace_profile(getattr(self, group), key, profile)
        # Start from the committed profiles, not the session-only credentials
        # for other workspaces. MemoryStore removes the old reference after commit.
        self._memory.save(self._memory.document["functions"], **{group: _replace_profile(durable, key, profile)})
        setattr(self, group, updated)
        (self._session_only.discard if remember else self._session_only.add)(key)
        source.display = profile["display"]

    def bind_connection_scope(self, source: DataSource, profile: dict) -> None:
        """Assign an unregistered handle its saved scope, or a free scope for a reused address."""
        source.workspace_key = profile.get("workspace_key", "")
        source.workspace_id = profile.get("workspace_id", "")
        key = self._source_identity(source)
        configured = self.saved_source_profile(key)
        if configured and configured.get("workspace_key") == key and _profile_target(configured) != physical_target(source):
            # Add can reuse saved fields, but only an explicit edit may move that workspace.
            source.workspace_key = ""
            source.workspace_id = uuid4().hex
        if source.kind == "parquet" and (source.workspace_key or source.workspace_id
                or (source.id in self.sources and self.source_key(source.id) != self._source_identity(source))):
            # File-derived engine IDs can collide even when the workspaces differ.
            source.id = self.next_source_id(source.display)

    def _source_choices(self) -> list[tuple[str, str, str]]:
        """Display label, selector ID and native dialect; no target needs to be opened."""
        choices = [(source.display, source.id, source.dialect) for source in self.sources.values()]
        listed = {self.source_key(name) for name in self.sources}
        for profiles, dialect in ((self.postgres_profiles, "postgres"), (self.d1_profiles, "sqlite")):
            for profile in profiles:
                key = profile_key(profile)
                if key not in listed:
                    choices.append((f"{profile['display']} · disconnected", key, dialect))
                    listed.add(key)
        for key, saved in self.workspace["sources"].items():
            if key in listed:
                continue
            kind = saved["kind"]
            if kind in {"parquet", "d1-live"} or key.startswith("dbt:") or split_workspace_key(key)[1]:
                dialect = "duckdb" if kind == "parquet" else "sqlite" if kind == "d1-live" else "postgres"
                if key.startswith("dbt:"):
                    dialect = self.workspace["source_workspaces"].get(key, {}).get("dbt_dialect", dialect)
                choices.append((f"{saved['display']} · disconnected", key, dialect))
        return choices

    def source_options(self) -> list[tuple[str, str]]:
        return [(label, source_id) for label, source_id, _ in self._source_choices()]

    def setup_source_options(self, kind: str | None = None) -> dict[str, str]:
        """Live handles and saved native workspaces, without opening any of them."""
        options = {source.id: source.display for source in self.sources.values()
                   if (kind is None or source.kind == kind) and self.source_connected(source.id)}
        live_keys = {self.source_key(source_id) for source_id in options}
        for key, template in self.connection_templates().items():
            if key not in live_keys and (kind is None or template["kind"] == kind):
                options[key] = f"{template['display']} · disconnected"
        return options

    def setup_reconnect_profile(self, source_id: str) -> dict:
        key = self.source_key(source_id)
        profile, remember = self.connection_edit_profile(key)
        target, scope = split_workspace_key(key)
        if scope:
            profile["workspace_id"] = scope
        if _profile_target(profile) != target:
            profile["workspace_key"] = key
        return {**profile, "remember": remember}

    def remove_project_bookmark(self, key: str) -> None:
        """Remove an inactive project from the picker, retaining files and source-scoped drafts."""
        if not key.startswith("dbt:") or key == self.source_key():
            raise ValueError("Select another workspace before removing a project.")
        bookmarks = dict(self.workspace["sources"])
        bookmarks.pop(key, None)
        self.save_workspace(sources=bookmarks)
        for source_id in tuple(self.sources):
            if self.source_key(source_id) == key:
                self.clear_value_cache(source_id)
                self._schema_snapshots.pop(source_id, None)
                self.sources.pop(source_id)

    def page_copy_targets(self) -> dict[str, tuple[str, str]]:
        """Other configured workspaces, keyed by durable identity rather than a registry slug."""
        current = self.source_key()
        targets = {}
        for label, source_id, dialect in self._source_choices():
            key = self.source_key(source_id)
            if key == current:
                continue
            source = self.sources.get(source_id)
            if source_id == "postgres" and source and source.kind == "disconnected" and not source.connection_key:
                continue  # The blank startup placeholder is not a configured destination.
            targets[key] = (label, dialect)
        return targets

    def set_active(self, source_id: str) -> None:
        """Point the session at another registered source and capture its schema."""
        if source_id not in self.sources:
            raise KeyError(source_id)
        self.active_id = source_id
        self.dialect = self.source.dialect
        self.refresh_schema()

    @contextmanager
    def target_source(self, source_id: str | None = None) -> Iterator[None]:
        """Use a source for synchronous editor work, then restore the workspace.

        Never hold this scope across an await: the session's active source changes.
        """
        if source_id is None or source_id == self.active_id:
            self._restore_schema_snapshot()
            yield
            return
        active_id, dialect = self.active_id, self.dialect
        try:
            self.active_id = source_id
            self.dialect = self.source.dialect
            self._restore_schema_snapshot()
            yield
        finally:
            self.active_id, self.dialect = active_id, dialect
            self._restore_schema_snapshot()

    def register(self, source: DataSource, activate: bool = True) -> None:
        """Register an explicitly built source, replacing its disconnected target."""
        key = self._source_identity(source)
        connected = source.con is not None and not getattr(source.con, "closed", False)
        placeholders = [name for name in self.sources if not self.source_connected(name) and self.source_key(name) == key]
        was_active = self.active_id in placeholders
        closed_previous: DataSource | None = None
        with self._value_cache_lock:
            for name in placeholders:
                if connected:
                    self.clear_value_cache(name)
                del self.sources[name]
            previous = self.sources.get(source.id)
            if previous is not None and previous is not source:
                if connected or self._source_identity(previous) != key:
                    self.clear_value_cache(source.id)
                closed_previous = previous
            self.sources[source.id] = source
        if closed_previous is not None:
            close_source(closed_previous)
        self.cache_source_schema(source)
        if activate:
            self.set_active(source.id)
        elif was_active:
            self.set_active(source.id)
        elif source.id == self.active_id:
            self.refresh_schema()

    def cache_source_schema(self, source: DataSource) -> None:
        """Save completed native discovery, never from completion's snapshot path."""
        if self.sources.get(source.id) is not source:
            return
        try:
            snapshot = capture_schema(source)
            if snapshot is None:
                return
            key = self._source_identity(source)
            with self._schema_cache_lock:
                if self.sources.get(source.id) is not source:
                    return
                self._cached_schemas[key] = snapshot
                self._schema_cache.save_snapshot(key, snapshot)
                self.metadata_cache_warning = ""
        except ValueError as exc:
            self.metadata_cache_warning = "Metadata cache not saved: " + str(exc)
        except Exception:
            self.metadata_cache_warning = "Metadata cache could not be saved; live metadata remains available."

    def _cached_schema_for(self, source: DataSource) -> SchemaSnapshot | None:
        snapshot = self._cached_schemas.get(self._source_identity(source))
        # Legacy snapshots without an address cannot establish which target produced them.
        if (snapshot is not None and snapshot.dialect == source.dialect and snapshot.physical_target
                and snapshot.physical_target == physical_target(source)):
            return snapshot
        return None

    def _hydrate_cached_schema(self, source: DataSource) -> None:
        """Attach last-known catalog metadata to an offline source, without I/O."""
        if source.con is not None and not getattr(source.con, "closed", False):
            return
        source.pg_visibility = PgVisibility()
        snapshot = self._cached_schema_for(source)
        if snapshot is None:
            return
        hydrated = self._hydrated_schemas.get(source.id)
        if (hydrated is not None and hydrated[0] is source and hydrated[1] is snapshot
                and hydrated[2] is source.datasets and source.routines is snapshot.routines
                and source.objects is snapshot.objects):
            return
        source.datasets = snapshot.datasets()
        source.routines = snapshot.routines
        source.objects = snapshot.objects
        source.default_schema = snapshot.default_schema
        source.server_version = snapshot.server_version
        self._hydrated_schemas[source.id] = (source, snapshot, source.datasets)

    def schema_cache_info(self, source_id: str | None = None) -> str:
        source = self.sources.get(self.active_id if source_id is None else source_id)
        if source is None:
            return ""
        if self.source_key(source.id).startswith("dbt:") and source.datasets:
            return "SQLite dbt project metadata snapshot · may be stale; use Refresh schema after external changes"
        if self.source_connected(source.id):
            if source.kind == 'postgres-live' and source.datasets and not source.pg_visibility.search_path:
                return "Cached metadata · search path unknown"
            return ""
        snapshot = self._cached_schema_for(source)
        if snapshot is None:
            return ""
        detail = " · search path unknown" if source.dialect == "postgres" else ""
        return f"Cached metadata from {snapshot.captured_at} · may be stale{detail}"

    def reload_schema(self, source: DataSource, *, namespace: str | None = None) -> None:
        """Worker-only native discovery for a captured, still-registered target."""
        with source._lock:
            if self.sources.get(source.id) is not source or not self.source_connected(source.id):
                raise EngineError("Schema refresh requires the original live connection")
            try:
                if namespace is None:
                    refresh_source_schema(source)
                else:
                    refresh_source_schema(source, namespace=namespace)
            except Exception:
                if source is self.source and source.kind == 'postgres-live':
                    self.refresh_schema()  # Previous catalog remains cached; bare binding is unknown.
                raise
        if self.sources.get(source.id) is not source or not self.source_connected(source.id):
            raise EngineError("Schema refresh requires the original live connection")
        self.clear_value_cache(source.id)
        self.cache_source_schema(source)  # Only committed, non-temporary metadata persists.
        if source is self.source:
            self.refresh_schema()

    def refresh_schema(self) -> None:
        """Replace this session's snapshot; in-flight parses retain the old one."""
        source = self.source
        self._hydrate_cached_schema(source)
        self.schema = SchemaContext(
            tables=tuple(tables_of(source)), fns=tuple(self.fns.values()),
            default_schema=source.default_schema or source.postgres.get("schema"),
            routines=source.routines,
            objects=source.objects,
            pg_visibility=source.pg_visibility if source.dialect == 'postgres' else None,
            dialect=source.dialect,
        )
        self._schema_snapshots[source.id] = (source, source.datasets, self.schema)

    def _restore_schema_snapshot(self) -> None:
        """Switch completion targets without rebuilding unchanged catalog metadata."""
        source = self.source
        self._hydrate_cached_schema(source)
        cached = self._schema_snapshots.get(source.id)
        if (cached is not None and cached[0] is source and cached[1] is source.datasets
                and cached[2].routines is source.routines
                and cached[2].objects is source.objects
                and (source.dialect != 'postgres' or cached[2].pg_visibility == source.pg_visibility)
                and cached[2].fns == tuple(self.fns.values())
                and cached[2].default_schema == (source.default_schema or source.postgres.get("schema"))):
            self.schema = cached[2]
        else:
            self.refresh_schema()


    # -- palette data -------------------------------------------------------


    def column_reference(self, doc: str, dataset: str, column: str, *, offset: int) -> str:
        """Rebind an explorer field through the caret's actual query scope."""
        context = analyze(doc, offset, self.schema, dialect=self.source.dialect)
        for relation in context.relations:
            for field in relation.fields:
                if field.table == dataset and field.column == column:
                    prefix = relation.reference + "." if relation.reference and context.clause != "identifier" else ""
                    return prefix + quote_identifier(field.name)
        if context.clause == "identifier":
            return quote_identifier(column)
        parts = relation_parts(dataset, dialect=self.source.dialect) or (dataset,)
        return ".".join(quote_identifier(part) for part in (*parts, column))

    def completion_usage(self) -> dict[tuple[str, str, str], int]:
        """Rank cached relation/column/function offers by successful SQL history."""
        target = self.source_key()
        history, schema = self.history, self.schema
        size = len(history)
        head = history[0] if size else None
        cached = self._completion_usage.get(target)
        new_rows = size
        previous_usage = None
        if cached is not None and (cached[2] is schema or (
                cached[2].default_schema == schema.default_schema and cached[2].pg_visibility == schema.pg_visibility
                and cached[2].tables == schema.tables)):
            count, previous_head, _, ranks = cached
            added = size - count
            if added >= 0 and (not count or history[added] is previous_head):
                if not added:
                    if cached[2] is not schema:
                        self._completion_usage[target] = (size, head, schema, ranks)
                    return ranks
                new_rows = added
                previous_usage = ranks
        # History is newest first. Parse only the prepended rows; an older
        # rank shifts by their count unless a new entry already ranks it.
        usage: dict[tuple[str, str, str], int] = {}
        tables: dict[str, TableDef | None] = {}
        for rank, entry in enumerate(islice(history, new_rows)):
            try:
                tokens = [token for token in lex_sql(entry.doc, dialect=entry.dialect)
                          if token.kind not in {"whitespace", "comment"}]
            except SqlError:
                continue
            words = {token.text.lower() for token in tokens if token.kind == "word"}
            native_keywords = set(keywords_for(entry.dialect))
            for token in tokens:
                if token.kind == "word":
                    upper = token.text.upper()
                    if upper in native_keywords:
                        usage.setdefault(("keyword", "", upper), rank)
            quoted = {(relation_parts(token.text, dialect=entry.dialect) or (token.text,))[0]
                      for token in tokens if token.kind == "quoted_identifier"}
            for opened in open_tables(entry.doc, dialect=entry.dialect):
                if opened.dataset not in tables:
                    tables[opened.dataset] = schema.table_by_name(opened.dataset, dialect=self.source.dialect)
                table = tables[opened.dataset]
                usage.setdefault(("dataset", "", table.name if table else opened.dataset), rank)
                if table is not None:
                    for column in table.columns:
                        if column.name in quoted or column.name.lower() in words:
                            usage.setdefault(("column", table.name, column.name), rank)
            for token, following in zip(tokens, tokens[1:]):
                if token.kind == "word" and following.text == "(":
                    usage.setdefault(("function", "", token.text), rank)
                    folded = token.text.casefold()
                    if folded != token.text:
                        usage.setdefault(("function", "", folded), rank)
        if previous_usage:
            for key, rank in previous_usage.items():
                usage.setdefault(key, rank + new_rows)
        self._completion_usage[target] = (size, head, schema, usage)
        return usage



    # -- saved table-valued functions --------------------------------------

    def save_fn(self, name: str, params_text: str, body: str, doc: str) -> FnDef:
        """Validate expansion offline, persist, then replace the live definition."""
        fn = self.validate_fn(name, params_text, body, doc)
        functions = dict(self.fns)
        functions[fn.name] = fn
        self._save_memory(functions)
        self.fns[fn.name] = fn  # replacing keeps definition order; a new name appends
        self.refresh_schema()
        return fn

    def validate_fn(self, name: str, params_text: str, body: str, doc: str) -> FnDef:
        """Check function lexical/expansion rules, not server syntax or schemas."""
        params, param_types = parse_parameters(params_text)
        fn = FnDef(name=name.strip(), params=params, body=body, doc=doc.strip(), param_types=param_types)
        validate_function(fn, self.fns, dialect=self.source.dialect)
        return fn

    def install_quality_functions(self) -> int:
        """Install this dialect's SQL library atomically, without executing SQL."""
        from datapug.quality import quality_functions

        functions = dict(self.fns)
        existing = {name.casefold(): fn for name, fn in functions.items()}
        additions = []
        for fn in quality_functions(self.source.dialect):
            previous = existing.get(fn.name.casefold())
            if previous is not None:
                if previous != fn:
                    raise SqlError(f'Function "{fn.name}" already exists; rename it before installing the quality library.')
                continue
            additions.append(fn)
            functions[fn.name] = fn
        for fn in additions:
            validate_function(fn, functions, dialect=self.source.dialect)
        if additions:
            self._save_memory(functions)
            self.fns.update({fn.name: fn for fn in additions})
            self.refresh_schema()
        return len(additions)

    def delete_fn(self, name: str) -> None:
        """Persist deletion before removing the function from the live registry."""
        if name not in self.fns:
            return
        functions = dict(self.fns)
        del functions[name]
        self._save_memory(functions)
        del self.fns[name]
        self.refresh_schema()


    def fn_preview(self, name: str, args_text: str = "", *, source_id: str | None = None) -> RunOutcome:
        """Preview one source's function without switching the visible workspace."""
        source = self.sources[self.active_id if source_id is None else source_id]
        functions = dict(self.functions_for(source.id))
        try:
            fn = functions.get(name)
            if fn is None:
                raise SqlError(f"Unknown saved function: {name}")
            sql = function_query(fn, args_text, functions, dialect=source.dialect)
        except SqlError as exc:
            return RunOutcome(status=str(exc), error=str(exc))
        return self._run_statement(sql, f"SELECT * FROM {fn.name}({args_text})", record=False, source=source,
                                   readonly=self.native_protected(source))

    @property
    def cached_value_columns(self) -> int:
        """The number of columns with in-memory samples or distinct reads."""
        with self._value_cache_lock:
            return len(self._value_cache.keys() | self._value_samples.keys())

    def clear_value_cache(self, source_id: str | None = None) -> None:
        """Forget values and prevent reads already in flight from republishing them."""
        with self._value_cache_lock:
            if source_id is None:
                self._value_cache.clear()
                self._value_samples.clear()
                self._value_sample_bytes = 0
            else:
                target = self.source_key(source_id)
                self._value_cache = {
                    key: entry for key, entry in self._value_cache.items()
                    if key[0] != target
                }
                for key in tuple(self._value_samples):
                    if key[0] == target:
                        self._forget_value_sample(key)
            self.value_cache_epoch += 1

    def _forget_value_sample(self, key: _ValueKey) -> None:
        entry = self._value_samples.pop(key, None)
        if entry is not None:
            self._value_sample_bytes -= entry[1].size

    def cached_values(self, source: DataSource, dataset: str, column: str) -> _Values | None:
        """Read completion values without touching a connection."""
        with self._value_cache_lock:
            if not self.value_cache_enabled:
                return None
            entry = self._completion_entry((self._source_identity(source), dataset, column), source)
            return entry.result if isinstance(entry, _ValueSample) else entry

    def _completion_entry(self, key: _ValueKey, source: DataSource) -> _ValueSample | _Values | None:
        sample = self._value_samples.get(key)
        if sample is not None and _same_value_owner(sample[0], source):
            return sample[1]
        entry = self._value_cache.get(key)
        return entry[1] if entry is not None and _same_value_owner(entry[0], source) else None

    def cached_distinct_values(self, source: DataSource, dataset: str, column: str) -> _Values | None:
        """Only explicit distinct reads satisfy the explorer's column inspection."""
        with self._value_cache_lock:
            if not self.value_cache_enabled:
                return None
            entry = self._value_cache.get((self._source_identity(source), dataset, column))
            return entry[1] if entry is not None and _same_value_owner(entry[0], source) else None

    def distinct_values(
        self, source: DataSource, dataset: str, column: str, *, epoch: int | None = None,
    ) -> tuple[list[object], bool]:
        """Inspect one bounded, typed distinct projection, reusing successful reads."""
        with self._value_cache_lock:
            if epoch is not None and epoch != self.value_cache_epoch:
                raise EngineError("Value cache changed before this read started.")
            cached = self.cached_distinct_values(source, dataset, column)
            if cached is not None:
                return cached
            limit = self.value_cache_limit
            epoch = self.value_cache_epoch
            enabled = self.value_cache_enabled
        values = column_values(source, dataset, column, limit)
        with self._value_sample_writer, self._value_cache_lock:
            if (enabled and self.value_cache_enabled and epoch == self.value_cache_epoch
                    and self.sources.get(source.id) is source):
                key = (self._source_identity(source), dataset, column)
                self._value_cache[key] = (source, values)
                self._forget_value_sample(key)
        return values

    def _observe_result_values(self, source: DataSource, outcome: RunOutcome,
                               origins: tuple[tuple[str, str] | None, ...], catalog: dict,
                               *, epoch: int, limit: int) -> None:
        if len(origins) != len(outcome.columns):
            return
        identity = self._source_identity(source)
        slots: dict[_ValueKey, list[int]] = {}
        for ordinal, origin in enumerate(origins):
            if origin is not None:
                key = (identity, *origin)
                if key in slots or len(slots) < _SAMPLE_COLUMNS:
                    slots.setdefault(key, []).append(ordinal)
        if not slots:
            return
        with self._value_sample_writer:
            with self._value_cache_lock:
                if (not self.value_cache_enabled or self.value_cache_epoch != epoch
                        or self.sources.get(source.id) is not source or source.datasets is not catalog):
                    return
                previous = {}
                for key in slots:
                    entry = self._completion_entry(key, source)
                    if entry is not None:
                        previous[key] = entry
            samples = _merge_result_samples(outcome, slots, previous, limit)
            with self._value_cache_lock:
                if (not self.value_cache_enabled or self.value_cache_epoch != epoch
                        or self.sources.get(source.id) is not source or source.datasets is not catalog):
                    return
                for key, sample in samples.items():
                    self._forget_value_sample(key)
                    while (len(self._value_samples) >= _SAMPLE_COLUMNS
                           or self._value_sample_bytes + sample.size > _SAMPLE_CACHE_BYTES):
                        _, (_, evicted) = self._value_samples.popitem(last=False)
                        self._value_sample_bytes -= evicted.size
                    self._value_samples[key] = (source, sample)
                    self._value_sample_bytes += sample.size


    # -- building sources (the add-source modal's engine edge) --------------

    def next_source_id(self, hint: str) -> str:
        """A registry id for a new source, kept unique against the live registry."""
        return _source_id(hint, self.sources)


    def build_parquet_source(self, path: str, display: str = "") -> DataSource:
        """Build a lazy local source without registering or persisting anything."""
        return add_parquet_source(path, display)


    def build_postgres_source(
        self, *, host: str, database: str, user: str, password: str,
        port: int = 5432, schema: str = "public", sslmode: str = "prefer", display: str | None = None,
    ) -> DataSource:
        """Build a real PostgreSQL source; Test does not register or persist it."""
        hint = display or database or "postgres-live"
        if password:
            hint = hint.replace(password, "redacted")
        return add_postgres_source(
            self.next_source_id(hint),
            host=host, port=port, database=database, user=user, password=password,
            schema=schema, sslmode=sslmode, display=display,
        )

    def build_d1_source(
        self, *, account_id: str, database: str, api_token: str, display: str = "",
    ) -> DataSource:
        """Build the native HTTP source without registration or credential persistence."""
        hint = display or database or "d1-live"
        if api_token:
            hint = hint.replace(api_token, "redacted")
        return add_d1_source(
            self.next_source_id(hint), account_id=account_id, database=database,
            api_token=api_token, display=display or None,
        )

    def tx_state(self) -> TxState:
        """Read actual connection state, including transactions opened outside Run."""
        return TxState(open=transaction_open(self.source))

    def cancel(self, source_id: str | None = None) -> None:
        """Request cancellation without releasing the shared connection owner."""
        cancel_source(self.sources[self.active_id if source_id is None else source_id])

    def execution_error(
        self, exc: Exception, *, operation: str = "Query",
    ) -> str:
        """Only safe engine/SQL errors may cross the driver/UI boundary."""
        if isinstance(exc, (EngineError, SqlError, CredentialError)):
            return str(exc)
        return f"{operation} failed. Check the SQL, connection and permissions; driver details are withheld to protect credentials."

    def parse(self, doc: str, *, source: DataSource | None = None) -> SQLDocument:
        """Expand saved functions and split native SQL; no server validation or IO."""
        source = self.source if source is None else source
        return parse_sql(doc, self._source_functions.get(self._source_identity(source), {}), dialect=source.dialect)

    def compile(self, doc: str, *, dbt_home: str = "", dbt_path: str = "",
                dbt_preview: str | None = None) -> RunOutcome:
        """Preview rendered SQL and expanded native functions, without execution."""
        source = self.source
        outcome = RunOutcome(source=source.id, dialect=source.dialect, doc=doc)
        prepared = self._prepare_query(doc, source, dbt_home, dbt_path, dbt_preview)
        if isinstance(prepared, RunOutcome):
            return prepared
        document, _, _ = prepared
        outcome.ok = True
        outcome.sql = document.sql
        outcome.status = (f"expanded SQL · {source.dialect} · {len(document.statements)} statements"
                          " · server syntax/schema not validated")
        return outcome

    def _native_query(self, doc: str, source: DataSource, dbt_home: str, dbt_path: str,
                      dbt_preview: str | None, *, edits: list[SQLEdit] | None = None,
                      authored_model: bool = False) -> tuple[str, bool]:
        if (not authored_model and dbt_preview is None
                and not has_query_jinja(doc, dialect=source.dialect, dbt_file=bool(dbt_path))):
            return doc, False
        state = self.workspace["source_workspaces"].get(self._source_identity(source), {})
        home = state.get("dbt_project_dir", "")
        if not state.get("dbt_enabled", bool(home)):
            raise _RunSetupError("dbt is disabled in Settings → Workspace Settings.")
        directory = dbt_home or home
        if not directory:
            raise _RunSetupError("Set a project home in Settings → Workspace Settings before running dbt Jinja.")
        target = source.postgres or self.saved_source_profile(source.id) or {}
        project = self.dbt_project(directory, source)
        if dbt_preview is not None:
            if dbt_preview != project.artifact_key:
                raise _RunSetupError("This SQL preview is stale for the workspace's dbt target. Switch back to dbt and render again.")
            if not authored_model:
                return doc, False
        return project.render_query(doc, database=target.get("database", ""), path=dbt_path, edits=edits), True

    def explain_query(self, source: DataSource, doc: str, *, dbt_home: str = "", dbt_path: str = "",
                      dbt_preview: str | None = None, cte_name: str | None = None, cancel_event: Event) -> dict:
        """Plan one query in the worker, without updating rows or Run history."""
        prepared = self._prepare_query(doc, source, dbt_home, dbt_path, dbt_preview, cte_name=cte_name)
        if isinstance(prepared, RunOutcome):
            raise ExplainQueryError(prepared)
        document, rendered, edits = prepared
        if len(document.statements) != 1:
            raise EngineError("Select one read-only query to explain.")
        if cancel_event.is_set():
            raise EngineError("Query planning cancelled")
        sql, submission = next(self._submissions(doc, source, document, rendered, edits))
        try:
            result = explain_sql(source, sql, timeout=self.query_timeout(source))
        except EngineError as exc:
            diagnostic, location = submission.locate(sql, doc[submission.start:submission.end], source.dialect, exc.position)
            message = f"{exc} · {location}"
            raise ExplainQueryError(RunOutcome(error=message, status=message, doc=doc, sql=sql, source=source.id,
                                               dialect=source.dialect, diagnostic=diagnostic)) from None
        if cancel_event.is_set():
            raise EngineError("Query planning cancelled")
        return result

    def run(self, doc: str, record: bool = True) -> RunOutcome:
        """Execute the document and return its first outcome; use run_all for all."""
        return self.run_all(doc, record=record)[0]

    def _prepare_query(self, doc: str, source: DataSource, dbt_home: str, dbt_path: str,
                       dbt_preview: str | None, *, cte_name: str | None = None,
                       ) -> tuple[SQLDocument, bool, _OriginEdits] | RunOutcome:
        dbt_edits: list[SQLEdit] = []
        try:
            native, is_dbt = self._native_query(doc, source, dbt_home, dbt_path, dbt_preview, edits=dbt_edits,
                                                authored_model=cte_name is not None)
        except (DbtError, OSError) as exc:
            # Project, YAML and template errors can contain paths, variable values
            # or snippets. They are not SQL positions and do not belong in status.
            message = _render_error(exc)
            span = exc.run_span if isinstance(exc, DbtError) else None
            diagnostic = None
            if (isinstance(exc, DbtError) and isinstance(span, tuple) and len(span) == 2 and all(type(i) is int for i in span)
                    and 0 <= span[0] <= span[1] <= len(doc)):
                diagnostic = RunDiagnostic(1, *span, not exc.line_only, line_only=exc.line_only)
                message += " · " + diagnostic._describe(doc)
            elif isinstance(exc, DbtError) and exc.expanded_location is not None:
                diagnostic = RunDiagnostic(1, 0, len(doc), False, *exc.expanded_location)
                message += " · " + diagnostic._describe(doc, "the rendered SQL has no exact authored location")
            else:
                message += " No exact submitted SQL span is available for this render failure."
            return RunOutcome(status=f"not executed · {message}", error=message, source=source.id,
                              dialect=source.dialect, doc=doc, diagnostic=diagnostic)
        origin_edits: _OriginEdits = (dbt_edits,)
        if cte_name is not None:
            try:
                selected = rendered_cte_query(native, cte_name, dialect=source.dialect)
            except SqlError as exc:
                return RunOutcome(status=f"not executed · {exc}", error=str(exc), source=source.id,
                                  dialect=source.dialect, doc=doc)
            native = selected.sql
            origin_edits = (selected.edits, dbt_edits)
        document = self.parse(native, source=source)
        if document.errors:
            first = document.errors[0]
            diagnostic = None
            if first.span is None:
                location = "no submitted SQL position is available for this expansion error"
            elif first.in_definition:
                ranges = ((0, len(doc)),) if is_dbt else statement_ranges(doc, dialect=source.dialect)
                for number, (a, b) in enumerate(ranges, 1):
                    if is_dbt or a <= first.span[0] < b:
                        diagnostic = RunDiagnostic(number, a, b, False)
                        break
                reason = "check the saved function definition; the failing expression is not in the submitted SQL"
                location = diagnostic._describe(doc, reason) if diagnostic is not None else reason
            elif is_dbt:
                span = _authored_span(*first.span, *origin_edits, eof=first.span == (len(native), len(native)))
                if span is not None:
                    diagnostic = RunDiagnostic(1, *span, True)
                    location = diagnostic._describe(doc)
                else:
                    line, column = line_column(native, first.span[0])
                    diagnostic = RunDiagnostic(1, 0, len(doc), False, line, column)
                    location = diagnostic._describe(doc, "dbt rendered this statement; the exact submitted SQL location is unknown")
            else:
                start, end = first.span
                # The prefix is valid even when the next token is unterminated.
                # Only completed, nonempty native statements count toward the ordinal.
                prefix = lex_sql(doc[:start], dialect=source.dialect)
                number = 1 + sum(span.terminator is not None for span in statement_spans(prefix, dialect=source.dialect))
                diagnostic = RunDiagnostic(number, start, end, True)
                location = diagnostic._describe(doc)
            message = f"{first.message} · {location}"
            return RunOutcome(status=f"not executed · {message}", error=message, source=source.id,
                              dialect=source.dialect, doc=doc, diagnostic=diagnostic)
        return document, is_dbt, origin_edits

    @staticmethod
    def _submissions(doc, source, document, is_dbt, origin_edits):
        if is_dbt:
            ranges = ((0, len(doc)),)  # dbt render accepts one model, not a script.
        elif document.edits:
            ranges = statement_ranges(doc, dialect=source.dialect)
        else:
            ranges = document.ranges
        for number, (sql, (start, end)) in enumerate(zip(document.statements, ranges, strict=True), 1):
            yield sql, _Submission(doc, number, start, end, is_dbt, document.ranges[number - 1][0],
                                   document.edits, origin_edits)

    def run_all(self, doc: str, record: bool = True, *, paged_read: bool | None = None,
                cancel_event: Event | None = None, dbt_home: str = "", dbt_path: str = "",
                dbt_preview: str | None = None, cte_name: str | None = None,
                source: DataSource | None = None) -> list[RunOutcome]:
        """Execute statements in order, stopping at the first server error.

        A named CTE is isolated after rendering the full model and always runs as a guarded read.

        dbt Jinja is rendered offline before parsing. Conversion,
        lexical and expansion errors prevent execution. Native SQL transaction
        boundaries are exactly those authored; successful earlier statements are
        not silently rolled back when a later statement fails.

        By default each read is paged and writes run once. True requires a
        single guarded read; False explicitly requests driver-native execution.
        A per-submission event stops queued statements; native interruption of
        the in-flight statement is separate and does not release ownership.
        """
        source = self.source if source is None else source
        if self.sources.get(source.id) is not source:
            message = "Run target changed; nothing was executed"
            return [RunOutcome(status=message, error=message, source=source.id, dialect=source.dialect, doc=doc)]
        if cte_name is not None or self.native_protected(source):
            paged_read = True  # Even an explicit driver-native Run must require one guarded read.
        prepared = self._prepare_query(doc, source, dbt_home, dbt_path, dbt_preview, cte_name=cte_name)
        if isinstance(prepared, RunOutcome):
            return [prepared]
        document, is_dbt, origin_edits = prepared
        if not document.statements:
            return [RunOutcome(ok=True, status="nothing to run", source=source.id,
                               dialect=source.dialect, doc=doc)]
        if paged_read and len(document.statements) != 1:
            message = "Select one read-only statement to page through. Nothing was executed."
            return [RunOutcome(status=message, error=message, source=source.id, dialect=source.dialect, doc=doc)]
        if source.con is None or getattr(source.con, "closed", False):
            message = "The saved target is disconnected. Reconnect it or explicitly select another source before running."
            return [RunOutcome(status=message, error=message, source=source.id, dialect=source.dialect, doc=doc)]
        outcomes = []
        for sql, submission in self._submissions(doc, source, document, is_dbt, origin_edits):
            text = doc[submission.start:submission.end]
            if cancel_event is not None and cancel_event.is_set():
                message = "Run cancelled; remaining statements were not executed"
                outcomes.append(RunOutcome(status=message, error=message, source=source.id,
                                           dialect=source.dialect, doc=text))
                break
            outcome = self._run_statement(sql, text, record=record, source=source,
                                          readonly=paged_read is True, page_reads=paged_read is None,
                                          submission=submission, history_doc=sql if cte_name is not None else None)
            outcomes.append(outcome)
            if outcome.error:
                break
        return outcomes

    def has_query_timeout_setting(self) -> bool:
        source = self.source
        return source.kind == "postgres-live" or (source.dialect == "postgres" and bool(source.connection_key)
                                                   and not self.source_key().startswith("dbt:"))

    def query_timeout(self, source: DataSource) -> int:
        if source.dialect != "postgres":
            return DEFAULT_QUERY_TIMEOUT
        state = self.workspace["source_workspaces"].get(self._source_identity(source), {})
        return state.get("query_timeout_seconds", DEFAULT_QUERY_TIMEOUT)

    def set_query_timeout(self, source: DataSource, seconds: int) -> None:
        value = validate_query_timeout(seconds)
        if source is not self.source or not self.has_query_timeout_setting():
            raise ValueError("Select the original PostgreSQL workspace before changing its timeout.")
        with self._workspace_lock:
            states = dict(self.workspace["source_workspaces"])
            key = self._source_identity(source)
            state = states.get(key, {"document_id": "", "function_draft": None, "active_view": "workspace"})
            states[key] = {**state, "query_timeout_seconds": value}
            self.stage_workspace(source_workspaces=states)
        self.flush_workspace()

    def has_result_source(self, page: ResultPage | None) -> TypeGuard[ResultPage]:
        return page is not None and page.source is self.source and self.source_connected()

    def export_result_csv(self, page: ResultPage, output: TextIO) -> int:
        """Export the tab's expanded read, never the editor, script or a replacement source."""
        if not self.has_result_source(page):
            raise EngineError("Full export requires the result's original connection")
        return export_query_csv(page.source, page.sql, output, d1_page_size=page.size, timeout=self.query_timeout(page.source))

    def result_page(self, previous: RunOutcome, direction: int) -> RunOutcome:
        """Re-read one page on demand, never the editor, script or a replacement source."""
        page = previous.page
        if page is None or not self.has_result_source(page):
            raise EngineError("This result is not pageable on the current connection")
        if direction not in (-1, 1) or (direction == 1 and not previous.capped) or (direction == -1 and not page.offset):
            raise EngineError("No page in that direction")
        return self._run_statement(page.sql, previous.doc, record=False, source=page.source,
                                   readonly=True, size=page.size, offset=page.offset + direction * page.size)

    def _run_statement(self, sql: str, doc: str, *, record: bool,
                       source: DataSource | None = None, readonly=False, page_reads=True, size=None, offset=0,
                       submission: _Submission | None = None, history_doc: str | None = None) -> RunOutcome:
        source = self.source if source is None else source
        if size is None:
            size = min(self.default_rows or PREVIEW_ROW_CAP, PREVIEW_ROW_CAP)
        catalog = source.datasets
        with self._value_cache_lock:
            value_epoch = self.value_cache_epoch if self.value_cache_enabled else None
            value_limit = self.value_cache_limit
        try:
            result = execute_sql(source, sql, max_rows=size, readonly=readonly, offset=offset, page_reads=page_reads,
                                 timeout=self.query_timeout(source))
        except Exception as exc:
            message = self.execution_error(exc)
            diagnostic = None
            if submission is not None:
                position = exc.position if isinstance(exc, EngineError) else None
                diagnostic, location = submission.locate(sql, doc, source.dialect, position)
                message = f"{message} · {location}"
            if source is self.source and (not self.source_connected(source.id) or
                                          (source.kind == 'postgres-live' and self.schema.pg_visibility != source.pg_visibility)):
                self.refresh_schema()
            return RunOutcome(status=message, error=message, source=source.id,
                              dialect=source.dialect, sql=sql, doc=doc, diagnostic=diagnostic)
        publish_epoch = None
        drift = (not result["schema_changed"] and source.datasets is catalog
                 and self.sources.get(source.id) is source
                 and wildcard_schema_drift(sql, source.dialect, catalog, result))
        schema_changed = result["schema_changed"] or drift
        if not schema_changed:
            with self._value_cache_lock:
                if self.sources.get(source.id) is source:
                    current = value_epoch == self.value_cache_epoch
                    if not result.get("readonly", readonly):
                        self.clear_value_cache(source.id)
                    if current and source.datasets is catalog:
                        publish_epoch = self.value_cache_epoch
        schema_warning = ""
        if schema_changed:
            try:
                if source.catalog_namespace is None:
                    self.reload_schema(source)
                else:
                    self.reload_schema(source, namespace=source.catalog_namespace)
                schema_warning = self.metadata_cache_warning
                if drift:
                    # Discovery invalidates the old value pool once. A user-initiated
                    # Clear or settings change at any point still revokes this result.
                    catalog = source.datasets
                    if fields := result.get("pg_fields"):
                        result["origins"] = source.pg_field_origins(fields, len(result["columns"]))
                    if (value_epoch is not None and result["rows"] and result.get("can_observe_values")
                            and not wildcard_schema_drift(sql, source.dialect, catalog, result)):
                        with self._value_cache_lock:
                            if self.value_cache_epoch == value_epoch + 1:
                                publish_epoch = self.value_cache_epoch
                    schema_warning = " · ".join(filter(None, ("Catalog refreshed from query result", schema_warning)))
            except Exception as exc:
                # The SQL already succeeded; a metadata failure must not invite
                # retrying a write or conceal its successful result/history.
                if self.sources.get(source.id) is source:
                    self.clear_value_cache(source.id)
                    if source.kind == 'postgres-live' and result['schema_changed']:
                        # A successful role/ACL change can make the old catalog
                        # private. Never offer it as a fallback to the new role.
                        with source._lock:
                            if source.datasets is catalog:
                                source.datasets, source.routines, source.objects = {}, (), ()
                                if source is self.source:
                                    self.refresh_schema()
                schema_warning = "schema not refreshed: " + self.execution_error(
                    exc, operation="Schema refresh",
                )
        outcome = RunOutcome(
            ok=True, source=source.id, source_label=source.display, dialect=source.dialect,
            columns=result["columns"], dtypes=result["dtypes"], rows=result["rows"],
            total=result["total"], ms=result["ms"], sql=result["sql"],
            schema_changed=schema_changed, doc=doc,
            page=ResultPage(source, sql, size, offset) if result["pageable"] and (readonly or page_reads) else None,
        )
        outcome.status = " · ".join(part for part in (
            result["status"], self._status_for(outcome), result.get("preview_warning", ""), schema_warning,
        ) if part)
        if publish_epoch is not None and outcome.rows and result.get("can_observe_values"):
            origins = result.get("origins")
            if origins is None and source.dialect in {"sqlite", "duckdb"}:
                origins = projection_origins(outcome.sql, source.dialect, catalog, outcome.columns)
            if origins is not None:
                self._observe_result_values(source, outcome, origins, catalog,
                                            epoch=publish_epoch, limit=value_limit)
        if record:
            self._record_history(HistoryEntry(
                at=time.strftime("%Y-%m-%d %H:%M:%S%z"), source=source.id,
                dialect=source.dialect, rows=outcome.total, ms=outcome.ms,
                doc=doc if history_doc is None else history_doc, target=self._source_identity(source),
            ), outcome)
        return outcome

    @staticmethod
    def _status_for(outcome: RunOutcome) -> str:
        metrics = f"{outcome.ms:.1f} ms · {outcome.dialect}"
        if not outcome.columns:
            # The command tag (e.g. UPDATE 4) describes the write. There is
            # no result set to count, even when rows were changed.
            return metrics
        extent = f"{len(outcome.rows)} rows"
        if outcome.page is not None and (outcome.page.offset or outcome.capped):
            start = outcome.page.offset
            extent = f"rows {start + 1:,}–{start + len(outcome.rows):,}" if outcome.rows else f"no rows at offset {start:,}"
        status = f"{extent} · {metrics}"
        if outcome.capped:
            status += " · more rows available (preview capped; full count not scanned)"
        return status
