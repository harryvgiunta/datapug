"""Lineage graph impact overlay, column table diffs, and source diffs.

Maps active diffs (``GIT_DIFF``, ``AI_REVIEW``, or ``BRANCH_COMPARE``) onto dbt
lineage nodes, compares column definitions (YAML schema docs/tests + parsed SQL
projections), compares ``sources`` YAML metadata, and propagates transitive
``Downstream Impacted`` status without ever running dbt or touching the worktree.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any, Literal

import yaml

from datapug_dbt.dbt import DbtError, _artifact_directory, _load_manifest, _yaml
from datapug_dbt.dbt_analysis import analyze_native_sql
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex, DbtResource, template_calls, template_declarations
from datapug_dbt.dbt_lineage import LineageGraph
from datapug_dbt.dbt_profiles import DbtTarget, DbtTargetSettings
from datapug.diff_state import DiffMode, DiffStateManager
from datapug.line_patch import LinePatch
from datapug.shadow_git import FileDiff, ShadowGit
from datapug.sql import SchemaContext, lex_sql
from datapug_dbt.yaml_review import EntryKey, changed_entries

_JINJA_CONFIG = re.compile(r"\{\{[-+]?\s*config\s*\([\s\S]*?\)\s*[-+]?\}\}", re.IGNORECASE)
_JINJA_REF = re.compile(r"\{\{[-+]?\s*ref\s*\(([\s\S]*?)\)\s*[-+]?\}\}", re.IGNORECASE)
_JINJA_SRC = re.compile(r"\{\{[-+]?\s*source\s*\(([\s\S]*?)\)\s*[-+]?\}\}", re.IGNORECASE)
_JINJA_EXPR = re.compile(r"\{\{[\s\S]*?\}\}")
_JINJA_BLOCK = re.compile(r"\{%[\s\S]*?%\}")
_JINJA_COMMENT = re.compile(r"\{#[\s\S]*?#\}")
_MACRO_CALL_RE = re.compile(r"\{\{[-+]?\s*(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)\s*\(")
_SOURCE_CONFIG_FIELDS = (
    "database",
    "schema",
    "identifier",
    "freshness",
    "loaded_at_field",
    "description",
    "loader",
    "config",
)


class NodeDiffStatus(str, Enum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    DOWNSTREAM_IMPACTED = "downstream_impacted"
    UNCHANGED = "unchanged"


ColumnDiffStatus = Literal[
    "added",
    "removed",
    "renamed",
    "type_changed",
    "docs_or_tests_changed",
    "unchanged",
]


@dataclass(frozen=True, slots=True)
class ColumnSpec:
    name: str
    data_type: str = ""
    description: str = ""
    tests: tuple[str, ...] = ()
    position: int = 0
    origin: str = ""  # "yaml", "sql", or "sql+yaml"


@dataclass(frozen=True, slots=True)
class ColumnDiff:
    name: str
    status: ColumnDiffStatus
    old_name: str = ""
    old_type: str = ""
    new_type: str = ""
    old_description: str = ""
    new_description: str = ""
    added_tests: tuple[str, ...] = ()
    removed_tests: tuple[str, ...] = ()
    breaking: bool = False

    @property
    def summary(self) -> str:
        if self.status == "added":
            return f"+ {self.name}" + (f" ({self.new_type})" if self.new_type else "")
        if self.status == "removed":
            return f"- {self.name} [BREAKING]"
        if self.status == "renamed":
            return f"~ {self.old_name} → {self.name} [BREAKING]"
        if self.status == "type_changed":
            return f"~ {self.name}: {self.old_type or '?'} → {self.new_type or '?'}"
        if self.status == "docs_or_tests_changed":
            parts: list[str] = []
            if self.added_tests:
                parts.append("+" + ",".join(self.added_tests))
            if self.removed_tests:
                parts.append("-" + ",".join(self.removed_tests))
            if self.old_description != self.new_description:
                parts.append("desc changed")
            return f"~ {self.name} ({'; '.join(parts)})" if parts else f"~ {self.name}"
        return self.name


@dataclass(frozen=True, slots=True)
class SourceDiff:
    source_name: str
    table_name: str
    path: str
    status: Literal["added", "modified", "deleted"]
    changed_fields: tuple[tuple[str, str, str], ...] = ()  # (field, old_val, new_val)
    column_diffs: tuple[ColumnDiff, ...] = ()
    source_level_changed: bool = False
    downstream_keys: tuple[str, ...] = ()

    @property
    def full_name(self) -> str:
        return f"{self.source_name}.{self.table_name}" if self.table_name else self.source_name


@dataclass(frozen=True, slots=True)
class MacroChange:
    path: str
    macro_names: tuple[str, ...]
    status: str
    caller_names: tuple[str, ...] = ()
    caller_keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EdgeDiff:
    """Before/after topology change for a single dependency edge."""

    source_key: str
    target_key: str
    status: Literal["added", "removed", "rewired"]
    source_name: str = ""
    target_name: str = ""
    detail: str = ""


@dataclass(frozen=True, slots=True)
class NodeImpact:
    key: str
    name: str
    kind: str
    path: str
    status: NodeDiffStatus
    properties_path: str = ""
    source_name: str = ""
    file_diff: FileDiff | None = None
    column_diffs: tuple[ColumnDiff, ...] = ()
    source_diff: SourceDiff | None = None
    impacted_by: tuple[str, ...] = ()
    baseline_source: str = ""  # "manifest", "raw_sql", or ""
    former_upstream: tuple[str, ...] = ()
    former_downstream: tuple[str, ...] = ()

    @property
    def has_breaking_column_change(self) -> bool:
        return any(col.breaking for col in self.column_diffs)

    @property
    def badge(self) -> str:
        return {
            NodeDiffStatus.ADDED: "[+]",
            NodeDiffStatus.MODIFIED: "[~]",
            NodeDiffStatus.DELETED: "[-]",
            NodeDiffStatus.DOWNSTREAM_IMPACTED: "[!]",
            NodeDiffStatus.UNCHANGED: "",
        }[self.status]


@dataclass(frozen=True, slots=True)
class ReviewSelection:
    """Sidebar inputs, independent of the active editor/lineage comparison."""

    mode: DiffMode
    files: Mapping[str, FileDiff]
    proposals: Mapping[str, LinePatch] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LineageImpactReport:
    mode: DiffMode
    label: str
    base_ref: str
    target_ref: str
    node_impacts: Mapping[str, NodeImpact]
    deleted_nodes: tuple[NodeImpact, ...]
    source_diffs: tuple[SourceDiff, ...]
    macro_changes: tuple[MacroChange, ...]
    file_diffs: Mapping[str, FileDiff]
    yaml_changed_entries: Mapping[str, tuple[tuple[str, str, str], ...]]  # path -> ((group, name, status), ...)
    config_files_changed: tuple[str, ...] = ()
    edge_diffs: tuple[EdgeDiff, ...] = ()
    baseline_incomplete: bool = False
    baseline_notes: tuple[str, ...] = ()
    ai_yaml_entries: dict[str, frozenset[EntryKey]] = field(default_factory=dict)

    @property
    def added_count(self) -> int:
        return sum(1 for n in self.node_impacts.values() if n.status == NodeDiffStatus.ADDED)

    @property
    def modified_count(self) -> int:
        return sum(1 for n in self.node_impacts.values() if n.status == NodeDiffStatus.MODIFIED)

    @property
    def deleted_count(self) -> int:
        direct_deleted = {n.key for n in self.node_impacts.values() if n.status == NodeDiffStatus.DELETED}
        extra_deleted = sum(1 for n in self.deleted_nodes if n.key not in direct_deleted)
        return len(direct_deleted) + extra_deleted

    @property
    def downstream_count(self) -> int:
        return sum(1 for n in self.node_impacts.values() if n.status == NodeDiffStatus.DOWNSTREAM_IMPACTED)

    @property
    def breaking_column_count(self) -> int:
        return sum(
            1
            for n in (*self.node_impacts.values(), *self.deleted_nodes)
            for col in n.column_diffs
            if col.breaking
        )

    def summary_text(self) -> str:
        parts = []
        if self.added_count:
            parts.append(f"+{self.added_count} added")
        if self.modified_count:
            parts.append(f"~{self.modified_count} modified")
        if self.deleted_count:
            parts.append(f"-{self.deleted_count} deleted")
        if self.downstream_count:
            parts.append(f"!{self.downstream_count} impacted")
        if self.breaking_column_count:
            parts.append(f"{self.breaking_column_count} breaking col")
        return " · ".join(parts) if parts else "No impacted dbt nodes"

    def impact_for(self, key: str) -> NodeImpact | None:
        return self.node_impacts.get(key)

    def ai_file_diff(self, key: str, node_path: str) -> FileDiff | None:
        """Only a direct AI edit to the node's own file is reviewable from its card."""
        if self.mode != DiffMode.AI_REVIEW or not node_path:
            return None
        impact = self.impact_for(key)
        if not impact or impact.status not in {NodeDiffStatus.ADDED, NodeDiffStatus.MODIFIED}:
            return None
        file = impact.file_diff
        if not file or file.path != node_path or file.externally_modified or file.binary or not file.hunks:
            return None
        return file


_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _safe_yaml_dict(text: str | None) -> dict[str, Any]:
    if not text or not text.strip():
        return {}
    try:
        loaded = yaml.load(text, Loader=_YAML_LOADER)
        return loaded if isinstance(loaded, dict) else {}
    except (yaml.YAMLError, RecursionError, ValueError, TypeError):
        return {}


def _normalize_test_entry(entry: object) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict) and entry:
        key = next(iter(entry.keys()))
        val = entry[key]
        if isinstance(val, dict):
            return f"{key}({json.dumps(val, sort_keys=True, default=str)})"
        return f"{key}({val})"
    return str(entry)


def _extract_column_specs_from_yaml(entry: Mapping[str, Any]) -> dict[str, ColumnSpec]:
    cols = entry.get("columns")
    if isinstance(cols, dict):
        cols = list(cols.values())
    if not isinstance(cols, list):
        return {}
    result: dict[str, ColumnSpec] = {}
    for pos, raw in enumerate(cols):
        if not isinstance(raw, dict):
            continue
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        dtype = str(raw.get("data_type") or "").strip()
        desc = str(raw.get("description") or "").strip()
        raw_tests = list(raw.get("tests") or []) + list(raw.get("data_tests") or [])
        tests = tuple(sorted({_normalize_test_entry(t) for t in raw_tests if t is not None}))
        result[name.casefold()] = ColumnSpec(
            name=name.strip(),
            data_type=dtype,
            description=desc,
            tests=tests,
            position=pos,
            origin="yaml",
        )
    return result


def _strip_jinja_for_projection(sql: str) -> str:
    cleaned = _JINJA_COMMENT.sub(" ", sql)
    cleaned = _JINJA_CONFIG.sub(" ", cleaned)
    counter = 0

    def _ref_sub(match: re.Match[str]) -> str:
        nonlocal counter
        counter += 1
        return f"__dbt_ref_{counter}"

    def _src_sub(match: re.Match[str]) -> str:
        nonlocal counter
        counter += 1
        return f"__dbt_src_{counter}"

    cleaned = _JINJA_REF.sub(_ref_sub, cleaned)
    cleaned = _JINJA_SRC.sub(_src_sub, cleaned)
    cleaned = _JINJA_BLOCK.sub(" ", cleaned)
    cleaned = _JINJA_EXPR.sub("__dbt_expr", cleaned)
    return cleaned


def _has_select_wildcard(sql: str, *, dialect: str = "postgres") -> bool:
    """Return True if the SQL contains a SELECT * or alias.* wildcard projection."""
    try:
        tokens = tuple(t for t in lex_sql(sql, dialect=dialect, allow_incomplete=True) if t.kind not in {"whitespace", "comment"})
    except Exception:
        return "*" in sql
    for i, tok in enumerate(tokens):
        if tok.text == "*":
            prev = tokens[i - 1].text.upper() if i > 0 else ""
            if prev in {"SELECT", "DISTINCT", "ALL", ",", "."}:
                return True
    return False


@lru_cache(maxsize=512)
def _extract_sql_columns_lru(sql: str, dialect: str) -> tuple[tuple[tuple[str, ColumnSpec], ...], bool]:
    cleaned = _strip_jinja_for_projection(sql)
    result: dict[str, ColumnSpec] = {}
    has_star = _has_select_wildcard(cleaned, dialect=dialect)
    try:
        analysis = analyze_native_sql(cleaned, dialect, SchemaContext())
        for pos, item in enumerate(analysis.columns):
            name = (item.column.name or "").strip()
            if not name or name == "*":
                has_star = True
                continue
            result[name.casefold()] = ColumnSpec(
                name=name,
                data_type=(item.column.type or "").strip(),
                position=pos,
                origin="sql",
            )
    except Exception:
        pass
    return tuple(result.items()), bool(result) and not has_star


def extract_sql_columns(sql: str | None, *, dialect: str = "postgres") -> tuple[dict[str, ColumnSpec], bool]:
    """Extract projected output columns from a SQL model offline.

    Returns ``(columns_by_folded_name, projection_complete)``.
    """
    if not sql or not sql.strip():
        return {}, False
    items, complete = _extract_sql_columns_lru(sql, dialect)
    return dict(items), complete


def merge_column_specs(
    sql_cols: Mapping[str, ColumnSpec],
    yaml_cols: Mapping[str, ColumnSpec],
    *,
    sql_has_star: bool = False,
) -> dict[str, ColumnSpec]:
    """Combine SQL projected columns with YAML schema documentation/types/tests.

    When explicit non-wildcard SQL projections are extracted, they are
    authoritative for which output columns exist (catching columns removed from
    SQL even if schema.yml was left stale), while YAML enriches types/docs/tests.
    """
    merged: dict[str, ColumnSpec] = {}
    pos = 0
    for key, sql_col in sql_cols.items():
        ycol = yaml_cols.get(key)
        if ycol is not None:
            merged[key] = ColumnSpec(
                name=ycol.name or sql_col.name,
                data_type=ycol.data_type or sql_col.data_type,
                description=ycol.description,
                tests=ycol.tests,
                position=pos,
                origin="sql+yaml",
            )
        else:
            merged[key] = ColumnSpec(
                name=sql_col.name,
                data_type=sql_col.data_type,
                position=pos,
                origin="sql",
            )
        pos += 1
    if not sql_cols or sql_has_star:
        for key, ycol in yaml_cols.items():
            if key not in merged:
                merged[key] = ColumnSpec(
                    name=ycol.name,
                    data_type=ycol.data_type,
                    description=ycol.description,
                    tests=ycol.tests,
                    position=pos,
                    origin="yaml",
                )
                pos += 1
    return merged


def diff_columns(
    old_cols: Mapping[str, ColumnSpec],
    new_cols: Mapping[str, ColumnSpec],
) -> tuple[ColumnDiff, ...]:
    """Compare column definitions between base and target versions.

    Flags Added, Removed (breaking), Renamed (breaking), Type-changed, and
    Modified tests/descriptions.
    """
    diffs: list[ColumnDiff] = []
    common_keys = [k for k in new_cols if k in old_cols]
    only_old = [old_cols[k] for k in old_cols if k not in new_cols]
    only_new = [new_cols[k] for k in new_cols if k not in old_cols]

    # Detect probable renames (matching ordinal position with compatible type/description,
    # or unambiguous 1-to-1 replacement at same ordinal position).
    matched_old: set[str] = set()
    matched_new: set[str] = set()
    for ocol in only_old:
        candidates = [
            ncol for ncol in only_new
            if ncol.name.casefold() not in matched_new and ncol.position == ocol.position
        ]
        if len(candidates) == 1:
            ncol = candidates[0]
            same_type = bool(ocol.data_type and ncol.data_type and ocol.data_type.lower() == ncol.data_type.lower())
            same_desc = bool(ocol.description and ncol.description and ocol.description == ncol.description)
            sole_swap = len(only_old) == 1 and len(only_new) == 1
            if same_type or same_desc or sole_swap:
                matched_old.add(ocol.name.casefold())
                matched_new.add(ncol.name.casefold())
                added_tests = tuple(sorted(set(ncol.tests) - set(ocol.tests)))
                removed_tests = tuple(sorted(set(ocol.tests) - set(ncol.tests)))
                diffs.append(
                    ColumnDiff(
                        name=ncol.name,
                        status="renamed",
                        old_name=ocol.name,
                        old_type=ocol.data_type,
                        new_type=ncol.data_type,
                        old_description=ocol.description,
                        new_description=ncol.description,
                        added_tests=added_tests,
                        removed_tests=removed_tests,
                        breaking=True,
                    )
                )

    for ocol in only_old:
        if ocol.name.casefold() not in matched_old:
            diffs.append(
                ColumnDiff(
                    name=ocol.name,
                    status="removed",
                    old_name=ocol.name,
                    old_type=ocol.data_type,
                    old_description=ocol.description,
                    removed_tests=ocol.tests,
                    breaking=True,
                )
            )

    for ncol in only_new:
        if ncol.name.casefold() not in matched_new:
            diffs.append(
                ColumnDiff(
                    name=ncol.name,
                    status="added",
                    new_type=ncol.data_type,
                    new_description=ncol.description,
                    added_tests=ncol.tests,
                    breaking=False,
                )
            )

    for key in common_keys:
        ocol = old_cols[key]
        ncol = new_cols[key]
        type_changed = (ocol.data_type.lower() != ncol.data_type.lower()) and bool(ocol.data_type or ncol.data_type)
        added_tests = tuple(sorted(set(ncol.tests) - set(ocol.tests)))
        removed_tests = tuple(sorted(set(ocol.tests) - set(ncol.tests)))
        desc_changed = ocol.description != ncol.description
        if type_changed:
            diffs.append(
                ColumnDiff(
                    name=ncol.name,
                    status="type_changed",
                    old_name=ocol.name,
                    old_type=ocol.data_type,
                    new_type=ncol.data_type,
                    old_description=ocol.description,
                    new_description=ncol.description,
                    added_tests=added_tests,
                    removed_tests=removed_tests,
                    breaking=bool(ocol.data_type and ncol.data_type),
                )
            )
        elif added_tests or removed_tests or desc_changed:
            diffs.append(
                ColumnDiff(
                    name=ncol.name,
                    status="docs_or_tests_changed",
                    old_name=ocol.name,
                    old_type=ocol.data_type,
                    new_type=ncol.data_type,
                    old_description=ocol.description,
                    new_description=ncol.description,
                    added_tests=added_tests,
                    removed_tests=removed_tests,
                    breaking=False,
                )
            )

    order = {"removed": 0, "renamed": 1, "type_changed": 2, "added": 3, "docs_or_tests_changed": 4, "unchanged": 5}
    return tuple(sorted(diffs, key=lambda d: (order[d.status], d.name.casefold())))


def _stringify_field(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, default=str)
    return str(value)


def _extract_sources_map_from_doc(data: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Return ``(group_configs, table_entries)`` from a parsed dbt sources YAML mapping."""
    raw_sources = data.get("sources")
    if not isinstance(raw_sources, list):
        return {}, {}
    groups: dict[str, dict[str, Any]] = {}
    tables: dict[tuple[str, str], dict[str, Any]] = {}
    for src in raw_sources:
        if not isinstance(src, dict):
            continue
        sname = src.get("name")
        if not isinstance(sname, str) or not sname.strip():
            continue
        sname = sname.strip()
        group_cfg = {k: src.get(k) for k in _SOURCE_CONFIG_FIELDS if k in src}
        groups[sname] = group_cfg
        raw_tables = src.get("tables")
        if isinstance(raw_tables, list):
            for tbl in raw_tables:
                if not isinstance(tbl, dict):
                    continue
                tname = tbl.get("name")
                if not isinstance(tname, str) or not tname.strip():
                    continue
                tname = tname.strip()
                merged = dict(group_cfg)
                for field in _SOURCE_CONFIG_FIELDS:
                    if field in tbl:
                        merged[field] = tbl[field]
                merged["columns"] = _extract_column_specs_from_yaml(tbl)
                merged["_raw_table"] = tbl
                tables[(sname, tname)] = merged
    return groups, tables


def _extract_sources_map(text: str | None) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Return ``(group_configs, table_entries)`` from a dbt sources YAML document."""
    return _extract_sources_map_from_doc(_safe_yaml_dict(text))


def diff_sources_yaml(
    path: str,
    old_text: str | None,
    new_text: str | None,
    *,
    _old_doc: Mapping[str, Any] | None = None,
    _new_doc: Mapping[str, Any] | None = None,
) -> tuple[SourceDiff, ...]:
    """Parse changes in a dbt ``sources`` YAML file."""
    old_groups, old_tables = _extract_sources_map_from_doc(_old_doc) if _old_doc is not None else _extract_sources_map(old_text)
    new_groups, new_tables = _extract_sources_map_from_doc(_new_doc) if _new_doc is not None else _extract_sources_map(new_text)
    if not old_groups and not new_groups:
        return ()

    group_changed: dict[str, list[tuple[str, str, str]]] = {}
    for sname in sorted(old_groups.keys() | new_groups.keys()):
        og = old_groups.get(sname, {})
        ng = new_groups.get(sname, {})
        changes = []
        for field in _SOURCE_CONFIG_FIELDS:
            ov = _stringify_field(og.get(field))
            nv = _stringify_field(ng.get(field))
            if ov != nv:
                changes.append((field, ov, nv))
        if changes:
            group_changed[sname] = changes

    diffs: list[SourceDiff] = []
    all_keys = sorted(old_tables.keys() | new_tables.keys())
    covered_groups: set[str] = set()
    for sname, tname in all_keys:
        ot = old_tables.get((sname, tname))
        nt = new_tables.get((sname, tname))
        src_level = sname in group_changed
        if ot is None and nt is not None:
            col_diffs = diff_columns({}, nt["columns"])
            diffs.append(
                SourceDiff(
                    source_name=sname,
                    table_name=tname,
                    path=path,
                    status="added",
                    column_diffs=col_diffs,
                    source_level_changed=src_level,
                )
            )
            covered_groups.add(sname)
        elif ot is not None and nt is None:
            col_diffs = diff_columns(ot["columns"], {})
            diffs.append(
                SourceDiff(
                    source_name=sname,
                    table_name=tname,
                    path=path,
                    status="deleted",
                    column_diffs=col_diffs,
                    source_level_changed=src_level,
                )
            )
            covered_groups.add(sname)
        elif ot is not None and nt is not None:
            field_changes: list[tuple[str, str, str]] = []
            for field in _SOURCE_CONFIG_FIELDS:
                ov = _stringify_field(ot.get(field))
                nv = _stringify_field(nt.get(field))
                if ov != nv:
                    field_changes.append((field, ov, nv))
            col_diffs = diff_columns(ot["columns"], nt["columns"])
            if field_changes or col_diffs or src_level or ot['_raw_table'] != nt['_raw_table']:
                diffs.append(
                    SourceDiff(
                        source_name=sname,
                        table_name=tname,
                        path=path,
                        status="modified",
                        changed_fields=tuple(field_changes),
                        column_diffs=col_diffs,
                        source_level_changed=src_level,
                    )
                )
                covered_groups.add(sname)

    # Source-level config change on a source group that declares no tables.
    for sname, changes in group_changed.items():
        if sname not in covered_groups:
            status: Literal["added", "modified", "deleted"] = (
                "added" if sname not in old_groups else "deleted" if sname not in new_groups else "modified"
            )
            diffs.append(
                SourceDiff(
                    source_name=sname,
                    table_name="",
                    path=path,
                    status=status,
                    changed_fields=tuple(changes),
                    source_level_changed=True,
                )
            )
    return tuple(diffs)


def diff_yaml_schema_blocks(
    old_text: str | None,
    new_text: str | None,
    *,
    _old_doc: Mapping[str, Any] | None = None,
    _new_doc: Mapping[str, Any] | None = None,
) -> tuple[tuple[str, str, str], ...]:
    """Identify which specific resource entries changed inside a dbt YAML file.

    Returns tuples of ``(group, name, status)`` where ``group`` is one of
    ``models``, ``seeds``, ``snapshots``, ``unit_tests``, ``data_tests``, ``analyses``.
    """
    old_doc = _old_doc if _old_doc is not None else _safe_yaml_dict(old_text)
    new_doc = _new_doc if _new_doc is not None else _safe_yaml_dict(new_text)
    groups = ("models", "seeds", "snapshots", "unit_tests", "data_tests", "analyses")
    changed: list[tuple[str, str, str]] = []
    for group in groups:
        old_items = _named_entries(old_doc.get(group))
        new_items = _named_entries(new_doc.get(group))
        for name in sorted(old_items.keys() | new_items.keys()):
            if name not in old_items:
                changed.append((group, name, "added"))
            elif name not in new_items:
                changed.append((group, name, "deleted"))
            elif old_items[name] != new_items[name]:
                changed.append((group, name, "modified"))
    return tuple(changed)


def _named_entries(items: object) -> dict[str, dict[str, Any]]:
    if not isinstance(items, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for entry in items:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"].strip():
            out[entry["name"].strip()] = entry
    return out


def _extract_yaml_model_columns(text: str | None, group: str, name: str) -> dict[str, ColumnSpec]:
    doc = _safe_yaml_dict(text)
    entry = _named_entries(doc.get(group)).get(name)
    return _extract_column_specs_from_yaml(entry) if entry else {}


def _load_project_paths(project_text: str | None) -> dict[str, tuple[str, ...]]:
    cfg = _safe_yaml_dict(project_text)
    defaults = {
        "model": ("model-paths", ["models"]),
        "seed": ("seed-paths", ["seeds"]),
        "snapshot": ("snapshot-paths", ["snapshots"]),
        "test": ("test-paths", ["tests"]),
        "macro": ("macro-paths", ["macros"]),
        "analysis": ("analysis-paths", ["analyses"]),
    }
    out: dict[str, tuple[str, ...]] = {}
    for kind, (key, default) in defaults.items():
        raw = cfg.get(key, default)
        if not isinstance(raw, list):
            raw = default
        out[kind] = tuple(str(p).strip().strip("/").replace("\\", "/") for p in raw if isinstance(p, str) and p.strip())
    return out


def _classify_path(path: str, path_roots: Mapping[str, tuple[str, ...]]) -> str:
    norm = path.replace("\\", "/").strip("/")
    low = norm.lower()
    if low in {"dbt_project.yml", "packages.yml", "dependencies.yml", "selectors.yml"}:
        return "config"
    suffix = Path(low).suffix
    for kind in ("macro", "snapshot", "seed", "test", "analysis", "model"):
        for root in path_roots.get(kind, ()):
            if norm == root or norm.startswith(root + "/"):
                if suffix in {".yml", ".yaml"}:
                    return "yaml"
                if kind == "seed" and suffix == ".csv":
                    return "seed"
                if suffix == ".sql":
                    return kind
    if suffix in {".yml", ".yaml"}:
        return "yaml"
    return "other"


def _load_manifest_json(
    workspace: Path,
    project_text: str | None = None,
    *,
    target: DbtTarget | None = None,
    target_settings: DbtTargetSettings | None = None,
) -> dict[str, Any] | None:
    try:
        project = DbtFiles(workspace)
    except (DbtError, OSError):
        return None
    if project.config_error or not project.name:
        return None
    try:
        resolved_target = (
            target
            if target is not None
            else (
                target_settings.resolve(project.root, project.config, for_artifacts=True)
                if target_settings is not None
                else None
            )
        )
        directory = _artifact_directory(project.config, resolved_target)
        loaded = _load_manifest(directory, project._path, project.name, resolved_target)
    except (DbtError, OSError):
        return None
    return loaded or None


def _find_macro_callers(
    macro_names: tuple[str, ...],
    index: DbtIndex | None,
    manifest: Mapping[str, Any] | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Find models calling any macro in ``macro_names`` via manifest or static SQL scan."""
    if not macro_names:
        return (), ()
    macro_set = set(macro_names)
    caller_names: list[str] = []
    caller_keys: list[str] = []
    seen_names: set[str] = set()

    if manifest and isinstance(manifest.get("nodes"), dict):
        for uid, node in manifest["nodes"].items():
            if not isinstance(node, dict) or node.get("resource_type") not in {"model", "snapshot", "test"}:
                continue
            deps = (node.get("depends_on") or {}).get("macros") or []
            if any(isinstance(dep, str) and dep.rsplit(".", 1)[-1] in macro_set for dep in deps):
                name = str(node.get("name") or "")
                if name and name not in seen_names:
                    seen_names.add(name)
                    caller_names.append(name)

    if index is not None:
        for key, res in index.resources.items():
            if res.kind not in {"model", "snapshot", "test"} or not res.path or not res.path.lower().endswith(".sql"):
                continue
            try:
                sql = index.read(res.path)
            except Exception:
                continue
            called = {m.group(1) for m in _MACRO_CALL_RE.finditer(sql)}
            if called & macro_set or res.name in seen_names:
                if res.name not in seen_names:
                    seen_names.add(res.name)
                    caller_names.append(res.name)
                if key not in caller_keys:
                    caller_keys.append(key)

    return tuple(sorted(caller_names)), tuple(caller_keys)


def _find_deleted_model_dependents(
    deleted_name: str,
    index: DbtIndex | None,
    manifest: Mapping[str, Any] | None,
    deleted_names: set[str],
    read_target: Callable[[str], str | None],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Find surviving downstream models referencing a deleted model."""
    dep_keys: list[str] = []
    dep_names: list[str] = []
    seen_names: set[str] = set()

    if index is not None:
        for key, res in index.resources.items():
            if res.kind not in {"model", "snapshot", "test", "analysis"}:
                continue
            if res.name in deleted_names:
                continue
            text = read_target(res.path) if res.path else None
            if text is None and res.path:
                try:
                    text = index.read(res.path)
                except Exception:
                    text = None
            if not text:
                continue
            for call in template_calls(text):
                if call.kind == "ref" and call.args and call.args[-1] == deleted_name:
                    if key not in dep_keys:
                        dep_keys.append(key)
                    if res.name not in seen_names:
                        seen_names.add(res.name)
                        dep_names.append(res.name)
                    break

    if manifest and isinstance(manifest.get("child_map"), dict) and isinstance(manifest.get("nodes"), dict):
        nodes = manifest["nodes"]
        child_map = manifest["child_map"]
        for uid, node in nodes.items():
            if isinstance(node, dict) and node.get("resource_type") == "model" and node.get("name") == deleted_name:
                for child_uid in child_map.get(uid, ()):
                    child = nodes.get(child_uid)
                    if isinstance(child, dict):
                        cname = str(child.get("name") or "")
                        if cname and cname not in deleted_names and cname not in seen_names:
                            seen_names.add(cname)
                            dep_names.append(cname)

    return tuple(dep_keys), tuple(sorted(dep_names))


def analyze_lineage_diff(
    state: DiffStateManager,
    *,
    index: DbtIndex | None = None,
    graph: LineageGraph | None = None,
    drafts: Mapping[str, str] | None = None,
    dialect: str = "postgres",
    manifest: Mapping[str, Any] | None = None,
    base_manifest: Mapping[str, Any] | None = None,
    target: DbtTarget | None = None,
    target_settings: DbtTargetSettings | None = None,
    review: ReviewSelection | None = None,
) -> LineageImpactReport:
    """Analyze the active overlay or an explicit worklist without switching modes."""
    shadow: ShadowGit = state.shadow
    mode = review.mode if review else state.mode
    file_diffs = review.files if review else state.all_diffs()
    base_ref, target_ref = state.baseline_label()

    base_text_cache: dict[str, str | None] = {}
    target_text_cache: dict[str, str | None] = {}
    base_ref_for_batch: str | None = None
    target_ref_for_batch: str | None = None

    if mode == DiffMode.BRANCH_COMPARE and state.comparison is not None:
        base_commit = state.comparison.base_commit
        target_commit = state.comparison.target_commit
        base_ref_for_batch = base_commit
        target_ref_for_batch = target_commit
        label = state.comparison.label

        def read_base(path: str) -> str | None:
            if path not in base_text_cache:
                base_text_cache[path] = shadow.show_ref_file(base_commit, path)
            return base_text_cache[path]

        def read_target(path: str) -> str | None:
            if path not in target_text_cache:
                target_text_cache[path] = shadow.show_ref_file(target_commit, path)
            return target_text_cache[path]
    elif mode == DiffMode.AI_REVIEW:
        base_commit = shadow.ai_base_commit()
        base_ref_for_batch = base_commit
        if review:
            base_ref, target_ref = "before AI", "pending AI edits"
            label = "AI Edits"
        else:
            label = "refs/ide/ai-base → working tree"

        def read_base(path: str) -> str | None:
            if path in base_text_cache:
                return base_text_cache[path]
            if review and (patch := review.proposals.get(path)) is not None:
                val: str | None = patch.before
            else:
                val = shadow.show_ref_file(base_commit, path) if base_commit else None
            base_text_cache[path] = val
            return val

        def read_target(path: str) -> str | None:
            if path in target_text_cache:
                return target_text_cache[path]
            if review and (patch := review.proposals.get(path)) is not None:
                val: str | None = patch.after
            elif drafts and path in drafts:
                val = drafts[path]
            else:
                fp = state.workspace / path
                val = fp.read_text(encoding='utf-8-sig', errors='replace', newline='') if fp.is_file() else None
            target_text_cache[path] = val
            return val
    else:
        if review:
            head = shadow.base_commit()
            base_ref, target_ref = "HEAD", "working tree"
            label = "Git · HEAD → working tree"
        else:
            head = state.effective_base_commit()
            label = state.working_baseline_label()
        base_ref_for_batch = head

        def read_base(path: str) -> str | None:
            if path not in base_text_cache:
                base_text_cache[path] = shadow.show_ref_file(head, path) if head else None
            return base_text_cache[path]

        def read_target(path: str) -> str | None:
            if path in target_text_cache:
                return target_text_cache[path]
            if drafts and path in drafts:
                val: str | None = drafts[path]
            else:
                fp = state.workspace / path
                val = fp.read_text(encoding="utf-8", errors="replace") if fp.is_file() else None
            target_text_cache[path] = val
            return val

    if index is None and graph is not None:
        index = graph.index

    def _prefetch_base(paths_to_load: list[str]) -> None:
        if not base_ref_for_batch or not paths_to_load:
            return
        missing = [
            p for p in dict.fromkeys(paths_to_load)
            if p and p not in base_text_cache and not (review and p in review.proposals)
        ]
        if missing:
            base_text_cache.update(shadow.show_ref_files(base_ref_for_batch, missing))

    def _prefetch_target(paths_to_load: list[str]) -> None:
        if not target_ref_for_batch or not paths_to_load:
            return
        missing = [p for p in dict.fromkeys(paths_to_load) if p and p not in target_text_cache]
        if missing:
            target_text_cache.update(shadow.show_ref_files(target_ref_for_batch, missing))

    project_text = read_target("dbt_project.yml") or read_base("dbt_project.yml")
    path_roots = _load_project_paths(project_text)
    if manifest is None:
        manifest = _load_manifest_json(
            state.workspace,
            project_text,
            target=target,
            target_settings=target_settings,
        )

    # Index lookup helpers
    res_by_path: dict[str, list[DbtResource]] = {}
    res_by_name_kind: dict[tuple[str, str], list[DbtResource]] = {}
    res_by_source: dict[tuple[str, str], DbtResource] = {}
    if index is not None:
        for res in index.resources.values():
            if res.path:
                res_by_path.setdefault(res.path, []).append(res)
            if res.properties_path:
                res_by_path.setdefault(res.properties_path, []).append(res)
            res_by_name_kind.setdefault((res.kind, res.name), []).append(res)
            if res.kind == "source":
                res_by_source[(res.source, res.name)] = res

    # Batch-prefetch base (and PR target) file contents for all changed paths + associated properties files.
    initial_base_paths: list[str] = []
    initial_target_paths: list[str] = []
    for p, fd in file_diffs.items():
        initial_base_paths.append(fd.old_path if fd.status == "renamed" else p)
        initial_target_paths.append(p)
        for res in res_by_path.get(p, ()):
            if res.properties_path:
                initial_base_paths.append(res.properties_path)
                initial_target_paths.append(res.properties_path)
            if res.path:
                initial_base_paths.append(res.path)
                initial_target_paths.append(res.path)
    _prefetch_base(initial_base_paths)
    _prefetch_target(initial_target_paths)

    direct_impacts: dict[str, NodeImpact] = {}
    deleted_nodes: list[NodeImpact] = []
    source_diffs: list[SourceDiff] = []
    macro_changes: list[MacroChange] = []
    yaml_changed_entries: dict[str, tuple[tuple[str, str, str], ...]] = {}
    ai_yaml_entries: dict[str, frozenset[EntryKey]] = {}
    config_files_changed: list[str] = []
    deleted_model_names: set[str] = set()

    # Collect schema YAML texts, parsed docs, and SQL column analyses once per unique text.
    yaml_prop_cache: dict[str, tuple[str | None, str | None]] = {}
    yaml_doc_cache: dict[str, dict[str, Any]] = {}
    yaml_group_index_cache: dict[tuple[int, str], dict[str, dict[str, Any]]] = {}
    sql_cols_cache: dict[str, tuple[dict[str, ColumnSpec], bool]] = {}

    def _parsed_yaml(text: str | None) -> dict[str, Any]:
        if not text:
            return {}
        doc = yaml_doc_cache.get(text)
        if doc is None:
            doc = _safe_yaml_dict(text)
            yaml_doc_cache[text] = doc
        return doc

    def _yaml_model_columns_cached(text: str | None, group: str, name: str) -> dict[str, ColumnSpec]:
        if not text:
            return {}
        doc = _parsed_yaml(text)
        gkey = (id(doc), group)
        entries = yaml_group_index_cache.get(gkey)
        if entries is None:
            entries = _named_entries(doc.get(group))
            yaml_group_index_cache[gkey] = entries
        entry = entries.get(name)
        return _extract_column_specs_from_yaml(entry) if entry else {}

    def _sql_columns_cached(sql: str | None) -> tuple[dict[str, ColumnSpec], bool]:
        if not sql or not sql.strip():
            return {}, False
        cached = sql_cols_cache.get(sql)
        if cached is None:
            cached = extract_sql_columns(sql, dialect=dialect)
            sql_cols_cache[sql] = cached
        return cached

    def _prop_texts(prop_path: str) -> tuple[str | None, str | None]:
        if not prop_path:
            return None, None
        if prop_path not in yaml_prop_cache:
            yaml_prop_cache[prop_path] = (read_base(prop_path), read_target(prop_path))
        return yaml_prop_cache[prop_path]

    def _model_column_diffs(
        sql_path: str,
        prop_path: str,
        group: str,
        name: str,
        old_sql_path: str = "",
    ) -> tuple[ColumnDiff, ...]:
        old_sql = read_base(old_sql_path or sql_path) if sql_path else None
        new_sql = read_target(sql_path) if sql_path else None
        old_yml, new_yml = _prop_texts(prop_path)
        old_sql_cols, old_complete = _sql_columns_cached(old_sql)
        new_sql_cols, new_complete = _sql_columns_cached(new_sql)
        old_cols = merge_column_specs(
            old_sql_cols,
            _yaml_model_columns_cached(old_yml, group, name),
            sql_has_star=not old_complete,
        )
        new_cols = merge_column_specs(
            new_sql_cols,
            _yaml_model_columns_cached(new_yml, group, name),
            sql_has_star=not new_complete,
        )
        if not old_cols and not new_cols:
            return ()
        return diff_columns(old_cols, new_cols)

    # First pass: track all deleted model names and map changed YAML schema files to resource names.
    yaml_prop_by_entry: dict[tuple[str, str], str] = {}
    yaml_blocks_by_path: dict[str, tuple[tuple[str, str, str], ...]] = {}
    yaml_model_sql_paths: list[str] = []
    group_to_kind = {
        "models": "model",
        "seeds": "seed",
        "snapshots": "snapshot",
        "unit_tests": "unit_test",
        "data_tests": "test",
        "analyses": "analysis",
    }
    for path, fdiff in file_diffs.items():
        classified = _classify_path(path, path_roots)
        if fdiff.status == "deleted" and classified == "model":
            deleted_model_names.add(Path(path).stem)
        elif classified == "yaml":
            if fdiff.status == 'renamed':
                yaml_prop_cache[path] = (read_base(fdiff.old_path), read_target(path))
            old_t, new_t = _prop_texts(path)
            if (mode == DiffMode.AI_REVIEW and fdiff.status in {'added', 'modified'} and fdiff.hunks
                    and not fdiff.binary and not fdiff.externally_modified and new_t is not None
                    and (fdiff.status == 'added' or old_t is not None)):
                ai_yaml_entries[path] = changed_entries((old_t or '').removeprefix('\ufeff'), new_t)
            blocks = diff_yaml_schema_blocks(old_t, new_t, _old_doc=_parsed_yaml(old_t), _new_doc=_parsed_yaml(new_t))
            yaml_blocks_by_path[path] = blocks
            for grp, ename, _ in blocks:
                yaml_prop_by_entry[(grp, ename)] = path
                res_kind = group_to_kind.get(grp, "model")
                for res in res_by_name_kind.get((res_kind, ename), ()):
                    if res.path:
                        yaml_model_sql_paths.append(res.path)
    _prefetch_base(yaml_model_sql_paths)
    _prefetch_target(yaml_model_sql_paths)

    for path, fdiff in sorted(file_diffs.items()):
        kind = _classify_path(path, path_roots)
        if kind == "config":
            config_files_changed.append(path)
            continue

        if kind == "macro":
            text = read_target(path) or read_base(path) or ""
            decls = tuple(d.name for d in template_declarations(text) if d.kind == "macro")
            if not decls:
                decls = (Path(path).stem,)
            callers, caller_keys = _find_macro_callers(decls, index, manifest)
            macro_changes.append(MacroChange(path, decls, fdiff.status, callers, caller_keys))
            continue

        if kind == "yaml":
            old_text, new_text = _prop_texts(path)
            old_doc = _parsed_yaml(old_text)
            new_doc = _parsed_yaml(new_text)
            # 1) Source diffs inside this YAML file.
            sdiffs = (
                diff_sources_yaml(path, old_text, new_text, _old_doc=old_doc, _new_doc=new_doc)
                if ("sources" in old_doc or "sources" in new_doc)
                else ()
            )
            for sdiff in sdiffs:
                res = res_by_source.get((sdiff.source_name, sdiff.table_name))
                ds_keys: tuple[str, ...] = ()
                if res is not None and index is not None:
                    ds_keys = tuple(r.key for r in index.dependencies(res.key, direction="downstream", transitive=True))
                enriched_sdiff = SourceDiff(
                    source_name=sdiff.source_name,
                    table_name=sdiff.table_name,
                    path=sdiff.path,
                    status=sdiff.status,
                    changed_fields=sdiff.changed_fields,
                    column_diffs=sdiff.column_diffs,
                    source_level_changed=sdiff.source_level_changed,
                    downstream_keys=ds_keys,
                )
                source_diffs.append(enriched_sdiff)
                status_enum = {
                    "added": NodeDiffStatus.ADDED,
                    "modified": NodeDiffStatus.MODIFIED,
                    "deleted": NodeDiffStatus.DELETED,
                }[sdiff.status]
                if res is not None:
                    direct_impacts[res.key] = NodeImpact(
                        key=res.key,
                        name=res.name,
                        kind="source",
                        path=path,
                        properties_path=path,
                        source_name=res.source,
                        status=status_enum,
                        file_diff=fdiff,
                        column_diffs=sdiff.column_diffs,
                        source_diff=enriched_sdiff,
                    )
                elif sdiff.status == "deleted":
                    deleted_nodes.append(
                        NodeImpact(
                            key=f"deleted:source:{sdiff.source_name}.{sdiff.table_name}",
                            name=sdiff.table_name or sdiff.source_name,
                            kind="source",
                            path=path,
                            source_name=sdiff.source_name,
                            status=NodeDiffStatus.DELETED,
                            file_diff=fdiff,
                            column_diffs=sdiff.column_diffs,
                            source_diff=enriched_sdiff,
                        )
                    )

            # 2) Specific model/seed/snapshot/test blocks changed inside this YAML file.
            changed_blocks = yaml_blocks_by_path.get(path)
            if changed_blocks is None:
                changed_blocks = diff_yaml_schema_blocks(old_text, new_text, _old_doc=old_doc, _new_doc=new_doc)
            if changed_blocks:
                yaml_changed_entries[path] = changed_blocks
            for group, entry_name, entry_status in changed_blocks:
                res_kind = group_to_kind.get(group, "model")
                matches = res_by_name_kind.get((res_kind, entry_name), [])
                for res in matches:
                    if res.key in direct_impacts:
                        continue
                    col_diffs = _model_column_diffs(res.path, path, group, entry_name)
                    direct_impacts[res.key] = NodeImpact(
                        key=res.key,
                        name=res.name,
                        kind=res.kind,
                        path=res.path or path,
                        properties_path=path,
                        status=NodeDiffStatus.MODIFIED,
                        file_diff=file_diffs.get(res.path) or fdiff,
                        column_diffs=col_diffs,
                    )
            continue

        if kind in {"model", "seed", "snapshot", "test", "analysis"}:
            status_enum = {
                "added": NodeDiffStatus.ADDED,
                "modified": NodeDiffStatus.MODIFIED,
                "renamed": NodeDiffStatus.MODIFIED,
                "deleted": NodeDiffStatus.DELETED,
            }[fdiff.status]
            stem = Path(path).stem
            if kind == "snapshot":
                snap_text = read_target(path) or read_base(path) or ""
                snap_decls = [d.name for d in template_declarations(snap_text) if d.kind == "snapshot"]
                if snap_decls:
                    stem = snap_decls[0]
            group_name = {"model": "models", "seed": "seeds", "snapshot": "snapshots"}.get(kind, "models")
            matched_resources = [r for r in res_by_path.get(path, ()) if r.path == path]
            if not matched_resources and kind in {"model", "seed", "snapshot"}:
                matched_resources = list(res_by_name_kind.get((kind, stem), ()))

            if matched_resources and fdiff.status != "deleted":
                for res in matched_resources:
                    prop_path = res.properties_path or yaml_prop_by_entry.get((group_name, res.name), "")
                    col_diffs = (
                        _model_column_diffs(
                            res.path,
                            prop_path,
                            group_name,
                            res.name,
                            old_sql_path=fdiff.old_path if fdiff.status == "renamed" else res.path,
                        )
                        if res.kind in {"model", "snapshot"}
                        else ()
                    )
                    direct_impacts[res.key] = NodeImpact(
                        key=res.key,
                        name=res.name,
                        kind=res.kind,
                        path=res.path,
                        properties_path=prop_path,
                        status=status_enum,
                        file_diff=fdiff,
                        column_diffs=col_diffs,
                    )
            elif fdiff.status == "deleted":
                prop_path = yaml_prop_by_entry.get((group_name, stem), "")
                col_diffs = _model_column_diffs(path, prop_path, group_name, stem) if kind in {"model", "snapshot"} else ()
                if matched_resources:
                    for res in matched_resources:
                        del_impact = NodeImpact(
                            key=res.key,
                            name=res.name,
                            kind=res.kind,
                            path=res.path,
                            properties_path=res.properties_path or prop_path,
                            status=NodeDiffStatus.DELETED,
                            file_diff=fdiff,
                            column_diffs=col_diffs,
                        )
                        direct_impacts[res.key] = del_impact
                        deleted_nodes.append(del_impact)
                else:
                    deleted_nodes.append(
                        NodeImpact(
                            key=f"deleted:{kind}:{path}",
                            name=stem,
                            kind=kind,
                            path=path,
                            properties_path=prop_path,
                            status=NodeDiffStatus.DELETED,
                            file_diff=fdiff,
                            column_diffs=col_diffs,
                        )
                    )
            else:
                # Added/modified node not yet in live DbtIndex (e.g. only on PR target branch).
                prop_path = yaml_prop_by_entry.get((group_name, stem), "")
                col_diffs = _model_column_diffs(path, prop_path, group_name, stem) if kind in {"model", "snapshot"} else ()
                syn_key = f"diff:{kind}:{path}"
                direct_impacts[syn_key] = NodeImpact(
                    key=syn_key,
                    name=stem,
                    kind=kind,
                    path=path,
                    properties_path=prop_path,
                    status=status_enum,
                    file_diff=fdiff,
                    column_diffs=col_diffs,
                )

    # Propagate Downstream Impacted transitively across DbtIndex graph edges!
    all_impacts: dict[str, NodeImpact] = dict(direct_impacts)
    seed_causes: dict[str, set[str]] = {}

    if index is not None:
        queue: deque[tuple[str, str]] = deque()
        for key, impact in direct_impacts.items():
            if key in index.resources:
                for child_key in index.downstream.get(key, ()):
                    queue.append((child_key, impact.name))

        # Surviving models referencing deleted models.
        for deleted in deleted_nodes:
            if deleted.kind == "model":
                dep_keys, _ = _find_deleted_model_dependents(
                    deleted.name, index, manifest, deleted_model_names, read_target
                )
                for dep_key in dep_keys:
                    queue.append((dep_key, f"deleted {deleted.name}"))

        # Macro callers also propagate downstream impact.
        for mchange in macro_changes:
            for caller_key in mchange.caller_keys:
                queue.append((caller_key, f"macro {','.join(mchange.macro_names)}"))

        visited_pairs: set[tuple[str, str]] = set()
        while queue:
            node_key, cause = queue.popleft()
            if (node_key, cause) in visited_pairs or node_key not in index.resources:
                continue
            visited_pairs.add((node_key, cause))
            seed_causes.setdefault(node_key, set()).add(cause)
            for child_key in index.downstream.get(node_key, ()):
                queue.append((child_key, cause))

        for node_key, causes in seed_causes.items():
            if node_key in direct_impacts:
                continue
            res = index.resources[node_key]
            all_impacts[node_key] = NodeImpact(
                key=res.key,
                name=res.name,
                kind=res.kind,
                path=res.path,
                properties_path=res.properties_path,
                source_name=res.source,
                status=NodeDiffStatus.DOWNSTREAM_IMPACTED,
                impacted_by=tuple(sorted(causes)),
            )

    # Compute before/after topology diffs (added/removed/rewired edges & historical deleted provenance).
    has_base_manifest = isinstance(base_manifest, Mapping) and isinstance(base_manifest.get("nodes"), Mapping) and bool(base_manifest.get("nodes"))
    baseline_incomplete = not has_base_manifest
    baseline_notes: list[str] = []
    if has_base_manifest:
        baseline_notes.append("Baseline topology verified from baseline manifest.json.")
    else:
        baseline_notes.append(
            "Baseline manifest.json unavailable — deleted nodes and before-state edges are inferred from raw SQL ref()/source() calls."
        )

    # Helper: map model/source name -> canonical graph key (or deleted node key).
    name_to_key: dict[str, str] = {}
    key_to_name: dict[str, str] = {}
    if index is not None:
        for k, res in index.resources.items():
            key_to_name[k] = res.display_name if hasattr(res, "display_name") else res.name
            if res.kind == "source" and res.source:
                name_to_key[f"{res.source}.{res.name}"] = k
            else:
                name_to_key.setdefault(res.name, k)
    for dnode in deleted_nodes:
        key_to_name[dnode.key] = dnode.name
        if dnode.kind == "source" and dnode.source_name:
            name_to_key.setdefault(f"{dnode.source_name}.{dnode.name}", dnode.key)
        else:
            name_to_key.setdefault(dnode.name, dnode.key)

    base_manifest_nodes = base_manifest.get("nodes", {}) if has_base_manifest and isinstance(base_manifest, Mapping) else {}
    base_manifest_by_path: dict[str, dict[str, Any]] = {}
    base_manifest_by_name: dict[str, dict[str, Any]] = {}
    for uid, mnode in base_manifest_nodes.items():
        if not isinstance(mnode, Mapping):
            continue
        p = str(mnode.get("original_file_path") or "").replace("\\", "/").lstrip("./")
        if p:
            base_manifest_by_path[p] = dict(mnode)
        nm = str(mnode.get("name") or "")
        if nm:
            base_manifest_by_name[nm] = dict(mnode)

    def _baseline_upstream_for(path: str, name: str) -> tuple[tuple[str, ...], str]:
        if has_base_manifest:
            entry = base_manifest_by_path.get(path) or base_manifest_by_name.get(name)
            if entry is not None:
                dep_nodes = entry.get("depends_on", {})
                raw_deps = dep_nodes.get("nodes", ()) if isinstance(dep_nodes, Mapping) else ()
                resolved: list[str] = []
                for dep_uid in raw_deps:
                    dep_str = str(dep_uid)
                    dep_name = dep_str.split(".")[-1]
                    if dep_str.startswith("source.") and len(dep_str.split(".")) >= 4:
                        parts = dep_str.split(".")
                        dep_name = f"{parts[2]}.{'.'.join(parts[3:])}"
                    resolved.append(name_to_key.get(dep_name, dep_str))
                return tuple(dict.fromkeys(resolved)), "manifest"
        old_sql = read_base(path)
        if not old_sql:
            return (), "raw_sql"
        inferred: list[str] = []
        for call in template_calls(old_sql):
            if call.dynamic or not call.args:
                continue
            if call.kind == "source" and len(call.args) == 2:
                src_label = f"{call.args[0]}.{call.args[1]}"
                inferred.append(name_to_key.get(src_label, f"source:{src_label}"))
            elif call.kind == "ref":
                ref_name = call.args[-1]
                inferred.append(name_to_key.get(ref_name, f"ref:{ref_name}"))
        return tuple(dict.fromkeys(inferred)), "raw_sql"

    edge_diffs: list[EdgeDiff] = []
    seen_edge_diffs: set[tuple[str, str, str]] = set()
    former_down_by_deleted: dict[str, list[str]] = {}

    def _add_edge_diff(src_k: str, dst_k: str, status: Literal["added", "removed", "rewired"], detail: str = "") -> None:
        ident = (src_k, dst_k, status)
        if ident in seen_edge_diffs:
            return
        seen_edge_diffs.add(ident)
        edge_diffs.append(EdgeDiff(
            source_key=src_k,
            target_key=dst_k,
            status=status,
            source_name=key_to_name.get(src_k, src_k.split(":")[-1].split(".")[-1]),
            target_name=key_to_name.get(dst_k, dst_k.split(":")[-1].split(".")[-1]),
            detail=detail,
        ))

    # 1) Compare before vs after edges for every modified/added model/snapshot/seed.
    for key, impact in direct_impacts.items():
        if impact.kind not in {"model", "snapshot"} or not impact.path:
            continue
        cur_up = set(index.upstream.get(key, ())) if index is not None and key in index.resources else set()
        if impact.status == NodeDiffStatus.ADDED:
            for src_k in sorted(cur_up):
                _add_edge_diff(src_k, key, "added", "Added upstream dependency")
            continue
        if impact.status == NodeDiffStatus.MODIFIED:
            old_path = impact.file_diff.old_path if (impact.file_diff and impact.file_diff.status == "renamed") else impact.path
            base_up_tuple, _ = _baseline_upstream_for(old_path, impact.name)
            base_up = set(base_up_tuple)
            removed_up = base_up - cur_up
            added_up = cur_up - base_up
            for src_k in sorted(removed_up):
                _add_edge_diff(src_k, key, "removed", "Removed upstream dependency")
                if src_k.startswith("deleted:"):
                    former_down_by_deleted.setdefault(src_k, []).append(key)
            for src_k in sorted(added_up):
                status_kind: Literal["added", "rewired"] = "rewired" if removed_up else "added"
                detail = (
                    f"Rewired upstream dependency (replaced {', '.join(key_to_name.get(r, r) for r in sorted(removed_up))})"
                    if removed_up
                    else "Added upstream dependency"
                )
                _add_edge_diff(src_k, key, status_kind, detail)

    # 2) Enrich deleted nodes with baseline_source ("manifest" vs "raw_sql") & their former edges!
    enriched_deleted: list[NodeImpact] = []
    for dnode in deleted_nodes:
        base_up_tuple, b_source = _baseline_upstream_for(dnode.path, dnode.name) if dnode.kind in {"model", "snapshot"} else ((), "manifest" if has_base_manifest else "raw_sql")
        for src_k in base_up_tuple:
            _add_edge_diff(
                src_k,
                dnode.key,
                "removed",
                f"Former edge into deleted node ({'verified from baseline manifest' if b_source == 'manifest' else 'inferred from raw SQL'})",
            )
        former_down = tuple(dict.fromkeys(former_down_by_deleted.get(dnode.key, ())))
        updated_del = NodeImpact(
            key=dnode.key,
            name=dnode.name,
            kind=dnode.kind,
            path=dnode.path,
            status=dnode.status,
            properties_path=dnode.properties_path,
            source_name=dnode.source_name,
            file_diff=dnode.file_diff,
            column_diffs=dnode.column_diffs,
            source_diff=dnode.source_diff,
            impacted_by=dnode.impacted_by,
            baseline_source=b_source,
            former_upstream=base_up_tuple,
            former_downstream=former_down,
        )
        enriched_deleted.append(updated_del)
        if dnode.key in all_impacts:
            all_impacts[dnode.key] = updated_del

    return LineageImpactReport(
        mode=mode,
        label=label,
        base_ref=base_ref,
        target_ref=target_ref,
        node_impacts=all_impacts,
        deleted_nodes=tuple(enriched_deleted),
        source_diffs=tuple(source_diffs),
        macro_changes=tuple(macro_changes),
        file_diffs=dict(file_diffs),
        ai_yaml_entries=ai_yaml_entries,
        yaml_changed_entries=yaml_changed_entries,
        config_files_changed=tuple(config_files_changed),
        edge_diffs=tuple(edge_diffs),
        baseline_incomplete=baseline_incomplete,
        baseline_notes=tuple(baseline_notes),
    )
