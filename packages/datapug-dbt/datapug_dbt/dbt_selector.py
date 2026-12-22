"""Deterministic diff-driven ``dbt build`` selector generator.

Converts active diffs (``GIT_DIFF``, ``AI_REVIEW``, or ``BRANCH_COMPARE``) into
valid, deduplicated ``dbt build --select ...`` commands while excluding deleted
models, targeting surviving downstream dependents, parsing YAML at block level,
and warning on global macro or project config changes.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
import re
import shlex
from typing import Any

from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_profiles import DbtTarget, DbtTargetSettings
from datapug.diff_state import DiffStateManager
from datapug_dbt.lineage_diff import (
    LineageImpactReport,
    NodeDiffStatus,
    _classify_path,
    _find_deleted_model_dependents,
    _load_manifest_json,
    _load_project_paths,
    analyze_lineage_diff,
)

_SAFE_SHELL_TOKEN = re.compile(r"^[A-Za-z0-9_.:/+@-]+$")


class SelectorScope(str, Enum):
    CHANGED_ONLY = "changed_only"
    DOWNSTREAM = "downstream"
    BOTH = "both"


@dataclass(frozen=True, slots=True)
class DbtBuildPlan:
    scope: SelectorScope
    selectors: tuple[str, ...]
    command: str
    select_arg: str
    warnings: tuple[str, ...] = ()
    excluded_deleted: tuple[str, ...] = ()
    pruned_redundant: tuple[str, ...] = ()
    suggest_full_build: bool = False
    defer: bool = False
    state_path: str = ""

    @property
    def empty(self) -> bool:
        return not self.selectors and not self.suggest_full_build


def _quote_token(token: str) -> str:
    if _SAFE_SHELL_TOKEN.fullmatch(token):
        return token
    return shlex.quote(token)


def _format_selector(base: str, scope: SelectorScope, *, is_source: bool = False, is_test: bool = False) -> str:
    if is_test:
        return base
    if is_source:
        return f"{base}+" if scope in {SelectorScope.DOWNSTREAM, SelectorScope.BOTH} else base
    if scope == SelectorScope.CHANGED_ONLY:
        return base
    if scope == SelectorScope.DOWNSTREAM:
        return f"{base}+"
    return f"+{base}+"


def _downstream_closure_by_name(
    index: DbtIndex | None,
    manifest: Mapping[str, Any] | None,
    *,
    seeds: tuple[tuple[str, bool], ...] | None = None,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Return ``(model_downstream, source_downstream)`` maps of resource names -> transitive downstream names."""
    model_down: dict[str, set[str]] = {}
    source_down: dict[str, set[str]] = {}
    model_seeds = {tok for tok, is_src in seeds if not is_src} if seeds is not None else None
    source_seeds = {tok for tok, is_src in seeds if is_src} if seeds is not None else None

    if index is not None:
        for key, res in index.resources.items():
            if res.kind not in {"model", "seed", "snapshot", "source"}:
                continue
            if seeds is not None:
                if res.kind == "source":
                    assert source_seeds is not None
                    if f"source:{res.source}.{res.name}" not in source_seeds and f"source:{res.source}" not in source_seeds:
                        continue
                else:
                    assert model_seeds is not None
                    if res.name not in model_seeds:
                        continue
            visited: set[str] = set()
            queue = deque(index.downstream.get(key, ()))
            names: set[str] = set()
            while queue:
                child_key = queue.popleft()
                if child_key in visited or child_key not in index.resources:
                    continue
                visited.add(child_key)
                child = index.resources[child_key]
                if child.kind in {"model", "seed", "snapshot"}:
                    names.add(child.name)
                queue.extend(index.downstream.get(child_key, ()))
            if res.kind == "source":
                source_down.setdefault(f"source:{res.source}.{res.name}", set()).update(names)
                source_down.setdefault(f"source:{res.source}", set()).update(names)
            else:
                model_down.setdefault(res.name, set()).update(names)

    if manifest and isinstance(manifest.get("child_map"), dict) and isinstance(manifest.get("nodes"), dict):
        nodes = manifest["nodes"]
        raw_sources = manifest.get("sources")
        sources = raw_sources if isinstance(raw_sources, dict) else {}
        child_map = manifest["child_map"]
        all_entries = {**nodes, **sources}
        for uid, entry in all_entries.items():
            if not isinstance(entry, dict):
                continue
            rtype = entry.get("resource_type")
            if rtype not in {"model", "seed", "snapshot", "source"}:
                continue
            if seeds is not None:
                if rtype == "source":
                    assert source_seeds is not None
                    sname = str(entry.get("source_name") or "")
                    tname = str(entry.get("name") or "")
                    if f"source:{sname}.{tname}" not in source_seeds and f"source:{sname}" not in source_seeds:
                        continue
                else:
                    assert model_seeds is not None
                    if str(entry.get("name") or "") not in model_seeds:
                        continue
            visited = set()
            queue = deque(child_map.get(uid, ()))
            names = set()
            while queue:
                cid = queue.popleft()
                if cid in visited:
                    continue
                visited.add(cid)
                child = nodes.get(cid)
                if isinstance(child, dict) and child.get("resource_type") in {"model", "seed", "snapshot"}:
                    cname = str(child.get("name") or "")
                    if cname:
                        names.add(cname)
                queue.extend(child_map.get(cid, ()))
            if rtype == "source":
                sname = str(entry.get("source_name") or "")
                tname = str(entry.get("name") or "")
                if sname and tname:
                    source_down.setdefault(f"source:{sname}.{tname}", set()).update(names)
                    source_down.setdefault(f"source:{sname}", set()).update(names)
            else:
                name = str(entry.get("name") or "")
                if name:
                    model_down.setdefault(name, set()).update(names)

    return model_down, source_down


def generate_dbt_build_plan(
    state: DiffStateManager,
    *,
    report: LineageImpactReport | None = None,
    index: DbtIndex | None = None,
    scope: SelectorScope = SelectorScope.DOWNSTREAM,
    defer: bool = False,
    state_path: str = "",
    manifest: Mapping[str, Any] | None = None,
    target: DbtTarget | None = None,
    target_settings: DbtTargetSettings | None = None,
) -> DbtBuildPlan:
    """Generate a deterministic, deduplicated ``dbt build`` plan from the active diff."""
    if report is None:
        report = analyze_lineage_diff(
            state,
            index=index,
            manifest=manifest,
            target=target,
            target_settings=target_settings,
        )

    project_text = None
    proj_file = state.workspace / "dbt_project.yml"
    if proj_file.is_file():
        project_text = proj_file.read_text(encoding="utf-8", errors="replace")
    if manifest is None:
        manifest = _load_manifest_json(
            state.workspace,
            project_text,
            target=target,
            target_settings=target_settings,
        )
    path_roots = _load_project_paths(project_text)

    # Identify all deleted resource names so they NEVER enter --select.
    deleted_models: set[str] = set()
    deleted_sources: set[tuple[str, str]] = set()
    for node in report.deleted_nodes:
        if node.kind == "source":
            deleted_sources.add((node.source_name, node.name))
        else:
            deleted_models.add(node.name)
    for node in report.node_impacts.values():
        if node.status == NodeDiffStatus.DELETED:
            if node.kind == "source":
                deleted_sources.add((node.source_name, node.name))
            else:
                deleted_models.add(node.name)

    # Collect raw selector atoms: (canonical_token, is_source, is_test)
    atoms: list[tuple[str, bool, bool]] = []
    seen_atoms: set[str] = set()
    warnings: list[str] = []
    excluded_deleted: list[str] = sorted(deleted_models)
    suggest_full_build = False

    def add_atom(name: str, *, is_source: bool = False, is_test: bool = False) -> None:
        if not name or name in seen_atoms:
            return
        if not is_source and name in deleted_models:
            return
        seen_atoms.add(name)
        atoms.append((name, is_source, is_test))

    # 1. Directly added / modified models, seeds, snapshots, tests.
    for impact in sorted(report.node_impacts.values(), key=lambda n: (n.kind, n.name)):
        if impact.status not in {NodeDiffStatus.ADDED, NodeDiffStatus.MODIFIED}:
            continue
        if impact.kind in {"model", "seed", "snapshot"}:
            add_atom(impact.name)
        elif impact.kind in {"test", "unit_test"}:
            add_atom(impact.name, is_test=True)

    # 2. Specific YAML schema block changes (only changed entries, never the entire YAML file).
    for yaml_path, entries in sorted(report.yaml_changed_entries.items()):
        for group, name, entry_status in entries:
            if entry_status == "deleted":
                if group == "models" and name not in excluded_deleted:
                    excluded_deleted.append(name)
                continue
            if group in {"models", "seeds", "snapshots"}:
                add_atom(name)
            elif group in {"unit_tests", "data_tests"}:
                add_atom(name, is_test=True)

    # 3. Modified / Added sources (group-level vs table-level).
    source_level_groups: set[str] = set()
    for sdiff in report.source_diffs:
        if sdiff.status == "deleted":
            if sdiff.downstream_keys and index is not None:
                for dk in sdiff.downstream_keys:
                    res = index.resources.get(dk)
                    if res is not None and res.kind in {"model", "seed", "snapshot"}:
                        add_atom(res.name)
            warnings.append(
                f"Deleted source {sdiff.full_name} excluded from --select; "
                "surviving downstream dependents selected instead."
            )
            continue
        if sdiff.source_level_changed:
            source_level_groups.add(sdiff.source_name)
            add_atom(f"source:{sdiff.source_name}", is_source=True)
        elif sdiff.table_name and sdiff.source_name not in source_level_groups:
            add_atom(f"source:{sdiff.source_name}.{sdiff.table_name}", is_source=True)

    # Remove table-level source selectors already superseded by a source-group selector.
    if source_level_groups:
        atoms = [
            (tok, is_src, is_tst)
            for tok, is_src, is_tst in atoms
            if not (is_src and "." in tok and tok.split(":", 1)[1].split(".", 1)[0] in source_level_groups)
        ]

    # 4. Deleted models -> NEVER select deleted model; select surviving downstream dependents!
    if deleted_models:
        if report.mode.value == "BRANCH_COMPARE" and state.comparison is not None:
            target_commit = state.comparison.target_commit
            read_target = lambda p: state.shadow.show_ref_file(target_commit, p)
        else:
            read_target = lambda p: (
                (state.workspace / p).read_text(encoding="utf-8", errors="replace")
                if (state.workspace / p).is_file()
                else None
            )
        selected_dependents: list[str] = []
        for dname in sorted(deleted_models):
            _, dep_names = _find_deleted_model_dependents(dname, index, manifest, deleted_models, read_target)
            for dep in dep_names:
                add_atom(dep)
                if dep not in selected_dependents:
                    selected_dependents.append(dep)
            # Also include any downstream_impacted nodes caused by this deleted model.
            for impact in report.node_impacts.values():
                if (
                    impact.status == NodeDiffStatus.DOWNSTREAM_IMPACTED
                    and f"deleted {dname}" in impact.impacted_by
                    and impact.kind in {"model", "seed", "snapshot"}
                ):
                    add_atom(impact.name)
                    if impact.name not in selected_dependents:
                        selected_dependents.append(impact.name)
        if selected_dependents:
            warnings.append(
                f"Deleted model(s) excluded from --select ({', '.join(sorted(deleted_models))}); "
                f"selected surviving downstream model(s): {', '.join(selected_dependents)}."
            )
        else:
            warnings.append(
                f"Deleted model(s) excluded from --select ({', '.join(sorted(deleted_models))}); "
                "no surviving downstream references detected."
            )

    # 5. Modified Macros / dbt_project.yml / packages.yml warnings & caller resolution.
    for mchange in report.macro_changes:
        names_str = ", ".join(mchange.macro_names)
        if mchange.caller_names:
            for caller in mchange.caller_names:
                add_atom(caller)
            warnings.append(
                f"Shared macro changed ({names_str} in {mchange.path}); "
                f"resolved caller(s): {', '.join(mchange.caller_names)}."
            )
        else:
            suggest_full_build = True
            warnings.append(
                f"Shared macro changed ({names_str} in {mchange.path}) with no resolved callers — "
                "consider running a full dbt build or state:modified+."
            )

    for cfg_path in report.config_files_changed:
        suggest_full_build = True
        warnings.append(
            f"Global project configuration changed ({cfg_path}) — "
            "consider a full project build or state:modified+."
        )

    # 6. Deduplicate & prune redundant downstream selectors when scope == DOWNSTREAM.
    pruned_redundant: list[str] = []
    if scope == SelectorScope.DOWNSTREAM and len(atoms) > 1:
        seeds = tuple((tok, is_src) for tok, is_src, is_tst in atoms if not is_tst)
        model_down, source_down = _downstream_closure_by_name(index, manifest, seeds=seeds)
        covered_models: set[str] = set()
        for tok, is_src, is_tst in atoms:
            if is_tst:
                continue
            if is_src:
                covered_models.update(source_down.get(tok, ()))
            else:
                covered_models.update(model_down.get(tok, ()))
        filtered_atoms: list[tuple[str, bool, bool]] = []
        for tok, is_src, is_tst in atoms:
            if not is_src and not is_tst and tok in covered_models:
                pruned_redundant.append(_format_selector(tok, scope))
                continue
            filtered_atoms.append((tok, is_src, is_tst))
        atoms = filtered_atoms

    formatted: list[str] = []
    for tok, is_src, is_tst in atoms:
        sel = _format_selector(tok, scope, is_source=is_src, is_test=is_tst)
        if sel not in formatted:
            formatted.append(sel)

    clean_state = state_path.strip()
    if suggest_full_build and not formatted:
        if clean_state:
            formatted.append("state:modified+")

    cmd_parts = ["dbt", "build"]
    if formatted:
        cmd_parts.append("--select")
        cmd_parts.extend(_quote_token(sel) for sel in formatted)
    if defer and clean_state:
        cmd_parts.extend(["--defer", "--state", _quote_token(clean_state)])
    elif clean_state:
        cmd_parts.extend(["--state", _quote_token(clean_state)])

    command = " ".join(cmd_parts)
    if len(command) > 4000:
        warnings.append(
            f"Large selector list ({len(formatted)} selectors, {len(command)} chars); "
            "consider using --select state:modified+ with a baseline manifest."
        )

    return DbtBuildPlan(
        scope=scope,
        selectors=tuple(formatted),
        command=command,
        select_arg=" ".join(formatted),
        warnings=tuple(warnings),
        excluded_deleted=tuple(sorted(set(excluded_deleted))),
        pruned_redundant=tuple(sorted(set(pruned_redundant))),
        suggest_full_build=suggest_full_build,
        defer=bool(defer and clean_state),
        state_path=clean_state,
    )
