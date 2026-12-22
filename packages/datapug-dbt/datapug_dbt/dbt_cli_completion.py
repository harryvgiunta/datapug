"""Offline workspace-aware dbt CLI IntelliSense, command parser, and preview."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shlex
from typing import Literal

import yaml

from datapug.command_runner import CommandRunnerError, ProjectTask, parse_custom_command
from datapug_dbt.dbt import DbtError, _linked, _literal, _yaml
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_profiles import DbtTargetSettings, _profile_bytes
from datapug_dbt.dbt_run import (
    INDIRECT_SELECTION_MODES,
    DbtModelCommand,
    IndirectSelection,
    dbt_named_selectors,
)
from datapug_dbt.dbt_vars import validate_run_vars

_MAX_COMPLETIONS = 48
_MAX_TAGS = 500
_MAX_STATE_DIRS = 32
_SKIP_STATE_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "dbt_packages",
    "dbt_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
})
_LEAD_GRAPH_OP = re.compile(r"^(?:@|\d*\+)")
_TRAIL_GRAPH_OP = re.compile(r"\+\d*$")
_SQL_CONFIG_TAGS = re.compile(
    r"""\btags\s*=\s*(?:\[([^\]]{0,512})\]|(['"])([^'"]{1,128})\2)""",
    re.DOTALL,
)
_QUOTED_STR = re.compile(r"""(['"])([^'"]{1,128})\1""")
_TAG_NAME = re.compile(r"^[A-Za-z0-9_.:/@-]{1,128}$")
_MACRO_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}(?:\.[A-Za-z_][A-Za-z0-9_]{0,127})?$")

_STANDARD_MATERIALIZATIONS: tuple[str, ...] = (
    "table", "view", "incremental", "ephemeral", "materialized_view",
)
_STATE_SELECTORS: tuple[tuple[str, str], ...] = (
    ("modified+", "Modified resources and downstream descendants"),
    ("modified", "Modified resources compared to --state manifest"),
    ("new+", "Newly added resources and downstream descendants"),
    ("new", "Newly added resources not in --state manifest"),
    ("modified.body", "Resources whose SQL/body changed"),
    ("modified.configs", "Resources whose config changed"),
    ("modified.macros", "Resources impacted by macro changes"),
    ("modified.relation", "Resources whose database/schema/alias changed"),
    ("modified.persisted_descriptions", "Resources with changed persisted descriptions"),
    ("modified.contract", "Resources with changed model contracts"),
    ("old", "Resources present in --state manifest"),
    ("unmodified", "Resources unchanged compared to --state manifest"),
)
_INDIRECT_DESCRIPTIONS: dict[str, str] = {
    "eager": "Run all tests referencing any selected node (default)",
    "cautious": "Exclude tests that also reference unselected nodes",
    "buildable": "Run tests whose parents are all selected or ancestors",
    "empty": "Do not indirectly select any tests",
}
_TEST_TYPES: tuple[tuple[str, str], ...] = (
    ("singular", "SQL test files in tests/"),
    ("generic", "YAML schema data tests"),
    ("unit", "dbt unit tests"),
    ("data", "All data tests (singular + generic)"),
)
_RESOURCE_TYPES: tuple[tuple[str, str], ...] = (
    ("model", "dbt models"),
    ("seed", "CSV seeds"),
    ("snapshot", "Snapshots"),
    ("test", "Data tests"),
    ("unit_test", "Unit tests"),
    ("source", "External sources"),
    ("exposure", "Downstream exposures"),
    ("analysis", "Analyses"),
    ("metric", "Metrics"),
    ("semantic_model", "Semantic models"),
    ("all", "All resource types"),
    ("default", "Default selectable resource types"),
)
_RESULT_STATUSES: tuple[tuple[str, str], ...] = (
    ("error", "Nodes that errored in prior run_results.json"),
    ("fail", "Tests that failed in prior run_results.json"),
    ("warn", "Nodes that warned in prior run_results.json"),
    ("error+", "Errored nodes and downstream descendants"),
    ("fail+", "Failed tests and downstream descendants"),
    ("pass", "Tests that passed in prior run_results.json"),
    ("success", "Models that succeeded in prior run_results.json"),
    ("skipped", "Nodes skipped in prior run_results.json"),
)
_LIST_OUTPUT_FORMATS: tuple[tuple[str, str], ...] = (
    ("name", "Resource names (default)"),
    ("selector", "Valid selector strings"),
    ("path", "File paths"),
    ("json", "JSON objects"),
)
_SELECTION_METHODS: tuple[tuple[str, str], ...] = (
    ("tag:", "Filter by workspace tag"),
    ("path:", "Filter by model folder or file path"),
    ("source:", "Filter by source group or source.table"),
    ("state:", "Filter by manifest diff (requires --state)"),
    ("config.materialized:", "Filter by materialization (table, view, incremental…)"),
    ("exposure:", "Filter by exposure name"),
    ("package:", "Filter by dbt package"),
    ("fqn:", "Filter by fully-qualified node name"),
    ("test_type:", "Filter by test kind (singular, generic, unit, data)"),
    ("resource_type:", "Filter by resource type"),
    ("result:", "Filter by prior run_results status (requires --state)"),
)

_DBT_SUBCOMMANDS: tuple[tuple[str, str, str], ...] = (
    ("run", "run", "Execute selected models"),
    ("build", "build", "Build and test models, seeds, snapshots"),
    ("test", "test", "Run data and unit tests"),
    ("compile", "compile", "Compile SQL without executing"),
    ("seed", "seed", "Load CSV seed files"),
    ("snapshot", "snapshot", "Execute snapshots"),
    ("source freshness", "source-freshness", "Check source freshness"),
    ("run-operation", "run-operation", "Invoke a dbt macro"),
    ("list", "list", "List resources matching a selection"),
    ("debug", "debug", "Verify profile, runtime, and target connection"),
    ("deps", "deps", "Install declared packages"),
    ("parse", "parse", "Parse project and refresh manifest"),
    ("retry", "retry", "Retry failed nodes from the last run"),
    ("clean", "clean", "Remove target and dbt_packages directories"),
    ("docs generate", "docs-generate", "Generate documentation artifacts"),
)
_BARE_SUBCOMMANDS = frozenset({
    "run", "build", "test", "compile", "seed", "snapshot", "source",
    "run-operation", "list", "ls", "debug", "deps", "parse", "retry", "clean", "docs",
})


@dataclass(frozen=True, slots=True)
class _FlagSpec:
    name: str
    short: str
    detail: str
    takes_value: bool = False
    multi_value: bool = False
    repeatable: bool = False
    subcommands: frozenset[str] = field(default_factory=frozenset)  # empty = all subcommands


_FLAGS: tuple[_FlagSpec, ...] = (
    _FlagSpec("--select", "-s", "Select models, tags, paths, or graph (+model+)",
              takes_value=True, multi_value=True, repeatable=True,
              subcommands=frozenset({"run", "build", "test", "compile", "seed", "snapshot", "source-freshness", "list"})),
    _FlagSpec("--target", "-t", "Override target output from profiles.yml",
              takes_value=True),
    _FlagSpec("--exclude", "", "Exclude models, tags, paths, or graph expressions",
              takes_value=True, multi_value=True, repeatable=True,
              subcommands=frozenset({"run", "build", "test", "compile", "seed", "snapshot", "source-freshness", "list"})),
    _FlagSpec("--selector", "", "Use a named selector from selectors.yml",
              takes_value=True,
              subcommands=frozenset({"run", "build", "test", "compile", "seed", "snapshot", "source-freshness", "list"})),
    _FlagSpec("--full-refresh", "-f", "Drop and rebuild incremental models / seeds",
              subcommands=frozenset({"run", "build", "seed"})),
    _FlagSpec("--fail-fast", "-x", "Stop execution on the first failure",
              subcommands=frozenset({"run", "build", "test", "seed", "snapshot"})),
    _FlagSpec("--threads", "", "Override concurrency thread count (1–64)",
              takes_value=True,
              subcommands=frozenset({"run", "build", "test", "compile", "seed", "snapshot", "source-freshness", "list", "docs-generate"})),
    _FlagSpec("--store-failures", "", "Persist failing test rows in the warehouse",
              subcommands=frozenset({"test", "build"})),
    _FlagSpec("--indirect-selection", "", "Control indirect test selection (eager, cautious, buildable, empty)",
              takes_value=True,
              subcommands=frozenset({"test", "build", "list"})),
    _FlagSpec("--vars", "", "YAML mapping of project variable overrides",
              takes_value=True),
    _FlagSpec("--args", "", "YAML mapping of macro arguments",
              takes_value=True,
              subcommands=frozenset({"run-operation"})),
    _FlagSpec("--state", "", "Path to baseline manifest directory",
              takes_value=True,
              subcommands=frozenset({"run", "build", "test", "compile", "seed", "snapshot", "list", "retry"})),
    _FlagSpec("--defer", "", "Defer unselected upstream refs to --state manifest",
              subcommands=frozenset({"run", "build", "test", "compile"})),
    _FlagSpec("--favor-state", "", "Prefer --state relations over target relations when deferring",
              subcommands=frozenset({"run", "build", "test", "compile"})),
    _FlagSpec("--empty", "", "Limit refs/sources to 0 rows for schema dry-run",
              subcommands=frozenset({"run", "build"})),
    _FlagSpec("--resource-type", "", "Filter resource types for dbt list",
              takes_value=True, repeatable=True,
              subcommands=frozenset({"list"})),
    _FlagSpec("--output", "", "Output format for dbt list (name, selector, path, json)",
              takes_value=True,
              subcommands=frozenset({"list"})),
    _FlagSpec("--profile", "", "Override profile name from dbt_project.yml",
              takes_value=True),
    _FlagSpec("--profiles-dir", "", "Override directory containing profiles.yml",
              takes_value=True),
    _FlagSpec("--no-partial-parse", "", "Force full project parse"),
    _FlagSpec("--warn-error", "", "Promote dbt warnings to errors"),
    _FlagSpec("--debug", "-d", "Enable debug logging"),
    _FlagSpec("--quiet", "-q", "Suppress non-error output"),
)

_FLAG_BY_NAME: dict[str, _FlagSpec] = {}
for _spec in _FLAGS:
    _FLAG_BY_NAME[_spec.name] = _spec
    if _spec.short:
        _FLAG_BY_NAME[_spec.short] = _spec
_FLAG_BY_NAME["--models"] = _FLAG_BY_NAME["--select"]
_FLAG_BY_NAME["-m"] = _FLAG_BY_NAME["--select"]
_FLAG_BY_NAME["--model"] = _FLAG_BY_NAME["--select"]

_DBT_ONLY_FLAGS = frozenset({
    "--select", "-s", "--models", "-m", "--model", "--target", "-t", "--exclude", "--selector",
    "--full-refresh", "-f", "--fail-fast", "-x", "--store-failures", "--indirect-selection",
    "--vars", "--args", "--state", "--defer", "--favor-state", "--profiles-dir", "--profile",
    "--threads", "--empty", "--resource-type",
})


@dataclass(frozen=True, slots=True)
class DbtTargetItem:
    name: str
    adapter: str
    database: str = ""
    schema: str = ""
    is_active: bool = False
    is_default: bool = False
    is_protected: bool = False

    @property
    def detail(self) -> str:
        parts: list[str] = []
        if self.is_protected:
            parts.append("PROTECTED")
        if self.is_active:
            parts.append("active")
        elif self.is_default:
            parts.append("default")
        if self.adapter:
            parts.append(self.adapter)
        loc = ".".join(p for p in (self.database, self.schema) if p)
        if loc:
            parts.append(loc)
        return " · ".join(parts)


@dataclass(frozen=True, slots=True)
class DbtNodeItem:
    name: str
    kind: str
    path: str = ""
    package: str = ""
    layer: str = ""
    materialized: str = ""
    fqn: str = ""
    version: str = ""

    @property
    def detail(self) -> str:
        parts = [self.kind]
        if self.materialized:
            parts.append(self.materialized)
        elif self.layer and self.layer != self.kind:
            parts.append(self.layer)
        if self.path:
            parts.append(self.path)
        return " · ".join(parts)


@dataclass(frozen=True)
class DbtCliContext:
    """Immutable offline metadata snapshot for workspace dbt CLI IntelliSense."""

    project_root: Path
    project_name: str = ""
    runtime_label: str = ""
    active_target: str = ""
    default_target: str = ""
    targets: tuple[DbtTargetItem, ...] = ()
    profiles: tuple[str, ...] = ()
    models: tuple[DbtNodeItem, ...] = ()
    seeds: tuple[DbtNodeItem, ...] = ()
    snapshots: tuple[DbtNodeItem, ...] = ()
    tests: tuple[DbtNodeItem, ...] = ()
    exposures: tuple[DbtNodeItem, ...] = ()
    sources: tuple[tuple[str, str, str], ...] = ()  # (source_name, table_name, path)
    source_groups: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    packages: tuple[str, ...] = ()
    selectors: tuple[str, ...] = ()
    macros: tuple[tuple[str, str], ...] = ()  # (name, package)
    variables: tuple[tuple[str, str], ...] = ()  # (name, origin)
    state_dirs: tuple[str, ...] = ()
    materializations: tuple[str, ...] = _STANDARD_MATERIALIZATIONS


@dataclass(frozen=True, slots=True)
class CliCompletion:
    label: str
    insert: str
    detail: str
    kind: str
    replace_start: int
    replace_end: int
    append_space: bool = False
    retrigger: bool = False
    cursor_back: int = 0


@dataclass(frozen=True, slots=True)
class CliCompletionResult:
    title: str
    items: tuple[CliCompletion, ...] = ()


@dataclass(frozen=True)
class ParsedDbtCommand:
    raw_argv: tuple[str, ...]
    is_dbt: bool = False
    use_uv_runtime: bool = False
    subcommand: str = ""
    structured: bool = False
    dbt_command: DbtModelCommand | None = None
    error: str = ""
    warnings: tuple[str, ...] = ()
    target_override: str = ""
    profiles_dir: str = ""
    profile: str = ""
    select: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    named_selector: str = ""
    state_path: str = ""
    defer: bool = False
    full_refresh: bool = False
    threads: int | None = None
    fail_fast: bool = False
    store_failures: bool = False
    indirect_selection: IndirectSelection | None = None
    vars_override: str = ""
    macro_name: str = ""
    macro_args: str = ""
    extra_flags: tuple[str, ...] = ()
    normalized_argv: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CommandPreview:
    text: str
    tone: Literal["muted", "ok", "warn", "error"] = "muted"


def _clean_tag(value: object) -> str:
    if not isinstance(value, str):
        return ""
    stripped = value.strip()
    if stripped and _TAG_NAME.fullmatch(stripped):
        return stripped
    return ""


def _walk_yaml_tags(node: object, out: set[str], depth: int = 0) -> None:
    if depth > 16 or len(out) >= _MAX_TAGS:
        return
    if isinstance(node, Mapping):
        for key, value in node.items():
            if len(out) >= _MAX_TAGS:
                return
            if key in {"tags", "+tags"}:
                if isinstance(value, str):
                    if tag := _clean_tag(value):
                        out.add(tag)
                elif isinstance(value, list):
                    for item in value:
                        if tag := _clean_tag(item):
                            out.add(tag)
                            if len(out) >= _MAX_TAGS:
                                return
            elif isinstance(value, (Mapping, list)):
                _walk_yaml_tags(value, out, depth + 1)
    elif isinstance(node, list):
        for item in node:
            if len(out) >= _MAX_TAGS:
                return
            if isinstance(item, (Mapping, list)):
                _walk_yaml_tags(item, out, depth + 1)


def _extract_sql_tags(text: str, out: set[str]) -> None:
    if "tags" not in text or len(out) >= _MAX_TAGS:
        return
    for match in _SQL_CONFIG_TAGS.finditer(text):
        if len(out) >= _MAX_TAGS:
            return
        if match.group(1) is not None:
            for item in _QUOTED_STR.finditer(match.group(1)):
                if tag := _clean_tag(item.group(2)):
                    out.add(tag)
                    if len(out) >= _MAX_TAGS:
                        return
        elif match.group(3) is not None:
            if tag := _clean_tag(match.group(3)):
                out.add(tag)


def _discover_profile_names(profiles_dir: Path) -> tuple[str, ...]:
    path = profiles_dir / "profiles.yml"
    try:
        if _linked(path) or not path.is_file():
            return ()
        data = _yaml(_profile_bytes(path).decode("utf-8-sig"), path)
    except (DbtError, OSError, UnicodeError, ValueError, yaml.YAMLError):
        return ()
    if not isinstance(data, Mapping):
        return ()
    names = [
        key for key, val in data.items()
        if _literal(key) and key.isprintable() and key != "config"
        and isinstance(val, Mapping) and isinstance(val.get("outputs"), Mapping)
    ]
    return tuple(sorted(names))


def _discover_state_dirs(root: Path) -> tuple[str, ...]:
    """Find bounded project-relative directories containing manifest.json without following links."""
    found: list[str] = []
    seen: set[str] = set()

    def check(directory: Path, rel: str, depth: int) -> None:
        if len(found) >= _MAX_STATE_DIRS or _linked(directory):
            return
        manifest = directory / "manifest.json"
        if manifest.is_file() and not _linked(manifest) and rel not in seen:
            seen.add(rel)
            found.append(rel)
        if depth >= 2:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            return
        for child in entries[:64]:
            if len(found) >= _MAX_STATE_DIRS:
                return
            name = child.name
            if name in _SKIP_STATE_DIRS or name.startswith(".") or _linked(child) or not child.is_dir():
                continue
            child_rel = f"{rel}/{name}" if rel else name
            check(child, child_rel, depth + 1)

    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return ()
    for child in entries[:64]:
        name = child.name
        if name in _SKIP_STATE_DIRS or name.startswith(".") or _linked(child) or not child.is_dir():
            continue
        check(child, name, 1)
    return tuple(found)


def _node_fqn(package: str, path: str, name: str) -> str:
    if not path:
        return f"{package}.{name}" if package else name
    parts = list(Path(path).with_suffix("").parts)
    if parts and parts[0] in {"models", "seeds", "snapshots", "tests", "analyses"}:
        parts = parts[1:]
    if not parts:
        parts = [name]
    elif parts[-1] != name:
        parts[-1] = name
    prefix = [package] if package else []
    return ".".join((*prefix, *parts))


def collect_dbt_cli_context(
    project_root: str | Path,
    *,
    index: DbtIndex | None = None,
    target_settings: DbtTargetSettings | None = None,
    protected_outputs: Mapping[str, object] | None = None,
    runtime_label: str = "",
    dialect: str = "postgres",
    drafts: Mapping[str, str] | None = None,
) -> DbtCliContext:
    """Gather offline workspace dbt metadata for IntelliSense without invoking dbt."""
    root = Path(project_root).expanduser().resolve()
    settings = target_settings or DbtTargetSettings()
    protected = protected_outputs or {}
    project: DbtFiles | None = index.project if index is not None else None
    if project is None:
        try:
            project = DbtFiles(root)
        except (DbtError, OSError):
            return DbtCliContext(project_root=root, runtime_label=runtime_label)

    if index is None:
        try:
            index = DbtIndex(project, drafts or {}, dialect=dialect, target_settings=settings)
        except (DbtError, OSError):
            index = None

    project_name = project.name if isinstance(project.name, str) else ""

    # 1. Targets & profiles from profiles.yml (strictly public metadata, never secrets)
    targets: list[DbtTargetItem] = []
    profiles: tuple[str, ...] = ()
    active_target = settings.override.strip()
    default_target = ""
    try:
        profile_obj = settings.profile(project.root, project.config)
    except (DbtError, OSError):
        profile_obj = None
    if profile_obj is not None:
        default_target = profile_obj.default
        profiles = _discover_profile_names(profile_obj.directory)
        if not profiles and profile_obj.name:
            profiles = (profile_obj.name,)
        resolved_active = ""
        try:
            resolved_active = profile_obj.select(settings.override).name
        except DbtError:
            resolved_active = active_target or default_target
        active_target = resolved_active
        for out_name in profile_obj.outputs:
            try:
                t = profile_obj.select(out_name)
            except DbtError:
                continue
            targets.append(DbtTargetItem(
                name=t.name,
                adapter=t.adapter,
                database=t.database,
                schema=t.schema,
                is_active=(t.name == resolved_active),
                is_default=(t.name == default_target),
                is_protected=bool(protected.get(t.protection_key)),
            ))
        targets.sort(key=lambda item: (not item.is_active, not item.is_default, item.is_protected, item.name.casefold()))
    else:
        try:
            profiles = _discover_profile_names(settings.profiles_directory(project.root))
        except DbtError:
            profiles = ()

    # 2. Named selectors from selectors.yml
    try:
        selectors = dbt_named_selectors(project)
    except (DbtError, OSError):
        selectors = ()

    # 3. Resources, folders/paths, packages, materializations, tags, macros, variables
    models: list[DbtNodeItem] = []
    seeds: list[DbtNodeItem] = []
    snapshots: list[DbtNodeItem] = []
    tests: list[DbtNodeItem] = []
    exposures: list[DbtNodeItem] = []
    sources: list[tuple[str, str, str]] = []
    source_groups: set[str] = set()
    folders: set[str] = set()
    file_paths: set[str] = set()
    packages: set[str] = set()
    materializations: set[str] = set(_STANDARD_MATERIALIZATIONS)
    tags: set[str] = set()
    macros: list[tuple[str, str]] = []
    variables: list[tuple[str, str]] = []

    if project_name:
        packages.add(project_name)
    if isinstance(project.config, Mapping):
        _walk_yaml_tags(project.config, tags)

    if index is not None:
        seen_names: dict[tuple[str, str, str], None] = {}
        for res in index.resources.values():
            if res.package:
                packages.add(res.package)
            if res.artifact_materialized:
                materializations.add(res.artifact_materialized)
            if res.path:
                norm = res.path.replace("\\", "/")
                file_paths.add(norm)
                parent = Path(norm).parent
                while parent.parts:
                    folders.add(parent.as_posix())
                    parent = parent.parent
            if res.kind == "source":
                if res.source:
                    source_groups.add(res.source)
                    sources.append((res.source, res.name, res.path))
                continue
            item = DbtNodeItem(
                name=res.name,
                kind=res.kind,
                path=res.path,
                package=res.package,
                layer=res.layer,
                materialized=res.artifact_materialized,
                fqn=_node_fqn(res.package, res.path, res.name),
                version=res.version,
            )
            dedup_key = (res.kind, res.name, res.path)
            if dedup_key in seen_names:
                continue
            seen_names[dedup_key] = None
            if res.kind == "model":
                models.append(item)
            elif res.kind == "seed":
                seeds.append(item)
            elif res.kind == "snapshot":
                snapshots.append(item)
            elif res.kind in {"test", "unit_test"}:
                tests.append(item)

        for exp in index.exposures.values():
            if exp.package:
                packages.add(exp.package)
            for tag in exp.tags:
                if clean := _clean_tag(tag):
                    tags.add(clean)
            exposures.append(DbtNodeItem(
                name=exp.name,
                kind="exposure",
                path=exp.path,
                package=exp.package,
                layer=exp.type or "exposure",
            ))

        for macro in index.macros:
            if macro.package:
                packages.add(macro.package)
            macros.append((macro.name, macro.package))

        for var_name, origin in sorted(index.variables.items(), key=lambda pair: pair[0].casefold()):
            variables.append((var_name, origin))

        # Extract tags offline from already-indexed SQL & YAML texts (no extra disk reads!)
        texts = getattr(index, "_texts", {})
        for path_str, text in texts.items():
            if len(tags) >= _MAX_TAGS:
                break
            lower = path_str.lower()
            if lower.endswith(".sql"):
                _extract_sql_tags(text, tags)
            elif lower.endswith((".yml", ".yaml")) and "tags" in text:
                try:
                    parsed_yaml = _yaml(text, project.root / path_str)
                except (ValueError, yaml.YAMLError, RecursionError):
                    continue
                _walk_yaml_tags(parsed_yaml, tags)

    # Sort deterministically
    models.sort(key=lambda m: (m.name.casefold(), m.path.casefold()))
    seeds.sort(key=lambda m: (m.name.casefold(), m.path.casefold()))
    snapshots.sort(key=lambda m: (m.name.casefold(), m.path.casefold()))
    tests.sort(key=lambda m: (m.name.casefold(), m.path.casefold()))
    exposures.sort(key=lambda m: (m.name.casefold(), m.path.casefold()))
    sources.sort(key=lambda s: (s[0].casefold(), s[1].casefold()))
    ordered_paths = (*sorted(folders, key=str.casefold), *sorted(file_paths, key=str.casefold))
    ordered_mats = tuple(
        list(_STANDARD_MATERIALIZATIONS)
        + sorted(m for m in materializations if m not in _STANDARD_MATERIALIZATIONS)
    )
    state_dirs = _discover_state_dirs(project.root)

    return DbtCliContext(
        project_root=project.root,
        project_name=project_name,
        runtime_label=runtime_label,
        active_target=active_target,
        default_target=default_target,
        targets=tuple(targets),
        profiles=profiles,
        models=tuple(models),
        seeds=tuple(seeds),
        snapshots=tuple(snapshots),
        tests=tuple(tests),
        exposures=tuple(exposures),
        sources=tuple(dict.fromkeys(sources)),
        source_groups=tuple(sorted(source_groups, key=str.casefold)),
        tags=tuple(sorted(tags, key=str.casefold)),
        paths=ordered_paths,
        packages=tuple(sorted(packages, key=lambda p: (p != project_name, p.casefold()))),
        selectors=selectors,
        macros=tuple(dict.fromkeys(macros)),
        variables=tuple(variables),
        state_dirs=state_dirs,
        materializations=ordered_mats,
    )


# ---------------------------------------------------------------------------
# Tolerant command-line tokenizer (cursor-aware)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class _CliToken:
    raw: str
    value: str
    start: int
    end: int
    quote: str = ""


def _tokenize_cli(text: str) -> list[_CliToken]:
    """Split a command line into token spans tolerating unclosed quotes."""
    tokens: list[_CliToken] = []
    n = len(text)
    i = 0
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        chars: list[str] = []
        quote = ""
        while i < n:
            ch = text[i]
            if quote:
                if ch == quote:
                    quote = ""
                    i += 1
                elif ch == "\\" and quote == '"' and i + 1 < n:
                    chars.append(text[i + 1])
                    i += 2
                else:
                    chars.append(ch)
                    i += 1
            else:
                if ch.isspace():
                    break
                if ch in {"'", '"'}:
                    quote = ch
                    i += 1
                else:
                    chars.append(ch)
                    i += 1
        tokens.append(_CliToken(text[start:i], "".join(chars), start, i, quote))
    return tokens


def _match_score(needle: str, candidate: str, *, alias: str = "") -> int | None:
    """Return lower-is-better rank for fuzzy matching, or None if unmatched."""
    if not needle:
        return 0
    n = needle.casefold()
    c = candidate.casefold()
    a = alias.casefold() if alias else ""
    if c == n or (a and a == n):
        return 0
    if c.startswith(n) or (a and a.startswith(n)):
        return 1
    # Check segment boundary prefixes (e.g. `inv` -> `survey_invite`, `fr` -> `--full-refresh`)
    segments = [seg for seg in re.split(r"[_.\-/:]+", c) if seg]
    if any(seg.startswith(n) for seg in segments):
        return 2
    # Acronym match (e.g. `fr` -> `full-refresh`, `si` -> `survey_invite`)
    if len(n) >= 2 and len(segments) >= len(n):
        initials = "".join(seg[0] for seg in segments)
        if initials.startswith(n):
            return 2
    if n in c:
        return 3
    # Ordered subsequence match (e.g. `s_inv` -> `survey_invite`)
    idx = 0
    for ch in c:
        if idx < len(n) and ch == n[idx]:
            idx += 1
    if idx == len(n):
        return 4
    return None


def _rank_items(
    candidates: Iterable[tuple[int, str, CliCompletion, str]],
    needle: str,
    limit: int = _MAX_COMPLETIONS,
) -> tuple[CliCompletion, ...]:
    """Filter and rank `(base_priority, match_text, item, alias)` tuples."""
    scored: list[tuple[int, int, int, str, CliCompletion]] = []
    seen: set[tuple[str, str]] = set()
    for base_prio, match_text, item, alias in candidates:
        score = _match_score(needle, match_text, alias=alias)
        if score is None:
            continue
        key = (item.label, item.insert)
        if key in seen:
            continue
        seen.add(key)
        scored.append((score, base_prio, len(match_text), match_text.casefold(), item))
    scored.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
    return tuple(row[4] for row in scored[:limit])


# ---------------------------------------------------------------------------
# dbt CLI IntelliSense engine
# ---------------------------------------------------------------------------

def _complete_flags(
    subcommand: str,
    used_flags: set[str],
    needle: str,
    start: int,
    end: int,
) -> CliCompletionResult:
    candidates: list[tuple[int, str, CliCompletion, str]] = []
    for idx, spec in enumerate(_FLAGS):
        if spec.subcommands and subcommand and subcommand not in spec.subcommands:
            continue
        if not spec.repeatable and spec.name in used_flags:
            continue
        label = f"{spec.name} ({spec.short})" if spec.short else spec.name
        item = CliCompletion(
            label=label,
            insert=spec.name,
            detail=spec.detail,
            kind="flag",
            replace_start=start,
            replace_end=end,
            append_space=True,
            retrigger=spec.takes_value,
        )
        candidates.append((idx, spec.name, item, spec.short))
    title = f"Flags for dbt {subcommand}" if subcommand else "dbt global flags"
    return CliCompletionResult(title, _rank_items(candidates, needle))


def _complete_selector_token(
    ctx: DbtCliContext,
    subcommand: str,
    raw_token: str,
    tok_start: int,
    tok_end: int,
    cursor: int,
) -> CliCompletionResult:
    rel_cursor = max(0, min(cursor - tok_start, len(raw_token)))
    before = raw_token[:rel_cursor]
    after = raw_token[rel_cursor:]

    # Handle comma-separated intersections: only complete the active comma atom.
    comma_idx = before.rfind(",")
    atom_start = tok_start + comma_idx + 1
    atom_before = before[comma_idx + 1:]
    next_comma = after.find(",")
    atom_after = after if next_comma < 0 else after[:next_comma]
    atom_end = tok_start + rel_cursor + len(atom_after)

    # Strip leading graph operator (`+`, `2+`, `@`).
    lead_match = _LEAD_GRAPH_OP.match(atom_before)
    lead_len = lead_match.end() if lead_match else 0
    body_before = atom_before[lead_len:]
    body_start = atom_start + lead_len

    # If the user already typed a trailing `+` at the end of a non-empty body (e.g. `+survey_invite+`),
    # keep IntelliSense quiet so pressing Enter runs immediately without extra noise.
    if body_before and _TRAIL_GRAPH_OP.search(body_before):
        return CliCompletionResult("--select", ())

    # Preserve any trailing `+` that sits right after the cursor (`+surv|+`).
    trail_match = _TRAIL_GRAPH_OP.search(atom_after)
    trail_len = len(trail_match.group(0)) if trail_match else 0
    body_end = max(body_start, atom_end - trail_len)

    # Method-qualified selector: `tag:foo`, `path:models/marts`, `source:raw.events`, etc.
    if ":" in body_before:
        method, _, val_query = body_before.partition(":")
        method_l = method.casefold()
        val_start = body_start + len(method) + 1
        val_end = max(val_start, body_end)
        candidates: list[tuple[int, str, CliCompletion, str]] = []
        if method_l == "tag":
            for i, tag in enumerate(ctx.tags):
                candidates.append((i, tag, CliCompletion(tag, tag, "workspace tag", "value", val_start, val_end), ""))
            return CliCompletionResult("Workspace tags (tag:)", _rank_items(candidates, val_query))
        if method_l == "path":
            for i, p in enumerate(ctx.paths):
                kind_lbl = "folder" if "." not in Path(p).name else "file"
                candidates.append((i, p, CliCompletion(p, p, kind_lbl, "path", val_start, val_end), ""))
            return CliCompletionResult("Workspace paths (path:)", _rank_items(candidates, val_query))
        if method_l == "source":
            for i, grp in enumerate(ctx.source_groups):
                candidates.append((i, grp, CliCompletion(grp, grp, "source group (all tables)", "source", val_start, val_end), ""))
            offset = len(ctx.source_groups)
            for i, (src, tbl, spath) in enumerate(ctx.sources):
                full = f"{src}.{tbl}"
                detail = f"source table · {spath}" if spath else "source table"
                candidates.append((offset + i, full, CliCompletion(full, full, detail, "source", val_start, val_end), tbl))
            return CliCompletionResult("Workspace sources (source:)", _rank_items(candidates, val_query))
        if method_l == "exposure":
            for i, exp in enumerate(ctx.exposures):
                candidates.append((i, exp.name, CliCompletion(exp.name, exp.name, exp.detail, "exposure", val_start, val_end), ""))
            return CliCompletionResult("Workspace exposures (exposure:)", _rank_items(candidates, val_query))
        if method_l == "package":
            for i, pkg in enumerate(ctx.packages):
                detail = "this project" if pkg == ctx.project_name else "package"
                candidates.append((i, pkg, CliCompletion(pkg, pkg, detail, "value", val_start, val_end), ""))
            return CliCompletionResult("dbt packages (package:)", _rank_items(candidates, val_query))
        if method_l == "fqn":
            nodes = (*ctx.models, *ctx.seeds, *ctx.snapshots)
            for i, node in enumerate(nodes):
                if node.fqn:
                    candidates.append((i, node.fqn, CliCompletion(node.fqn, node.fqn, node.detail, node.kind, val_start, val_end), node.name))
            return CliCompletionResult("Fully-qualified names (fqn:)", _rank_items(candidates, val_query))
        if method_l in {"config.materialized", "materialized"}:
            for i, mat in enumerate(ctx.materializations):
                candidates.append((i, mat, CliCompletion(mat, mat, "materialization", "value", val_start, val_end), ""))
            return CliCompletionResult("Materializations (config.materialized:)", _rank_items(candidates, val_query))
        if method_l == "state":
            for i, (st, desc) in enumerate(_STATE_SELECTORS):
                candidates.append((i, st, CliCompletion(st, st, desc, "value", val_start, val_end), ""))
            return CliCompletionResult("State selectors (state:)", _rank_items(candidates, val_query))
        if method_l == "test_type":
            for i, (tt, desc) in enumerate(_TEST_TYPES):
                candidates.append((i, tt, CliCompletion(tt, tt, desc, "value", val_start, val_end), ""))
            return CliCompletionResult("Test types (test_type:)", _rank_items(candidates, val_query))
        if method_l == "resource_type":
            for i, (rt, desc) in enumerate(_RESOURCE_TYPES):
                candidates.append((i, rt, CliCompletion(rt, rt, desc, "value", val_start, val_end), ""))
            return CliCompletionResult("Resource types (resource_type:)", _rank_items(candidates, val_query))
        if method_l == "result":
            for i, (rs, desc) in enumerate(_RESULT_STATUSES):
                candidates.append((i, rs, CliCompletion(rs, rs, desc, "value", val_start, val_end), ""))
            return CliCompletionResult("Prior result statuses (result:)", _rank_items(candidates, val_query))
        return CliCompletionResult(f"Selector ({method}:)", ())

    # Unqualified selection token: workspace resources prioritized by subcommand + method prefixes.
    candidates = []
    prio = 0

    def add_nodes(items: Sequence[DbtNodeItem], base: int) -> None:
        for i, node in enumerate(items):
            candidates.append((
                base + i,
                node.name,
                CliCompletion(node.name, node.name, node.detail, node.kind, body_start, body_end),
                node.path,
            ))

    def add_sources(base: int) -> None:
        for i, grp in enumerate(ctx.source_groups):
            tok = f"source:{grp}"
            candidates.append((base + i, tok, CliCompletion(tok, tok, "source group", "source", body_start, body_end), grp))
        off = base + len(ctx.source_groups)
        for i, (src, tbl, spath) in enumerate(ctx.sources):
            tok = f"source:{src}.{tbl}"
            detail = f"source · {spath}" if spath else "source"
            candidates.append((off + i, tok, CliCompletion(tok, tok, detail, "source", body_start, body_end), tbl))

    def add_methods(base: int) -> None:
        for i, (prefix, desc) in enumerate(_SELECTION_METHODS):
            candidates.append((
                base + i,
                prefix,
                CliCompletion(prefix, prefix, desc, "method", body_start, body_end, append_space=False, retrigger=True),
                prefix.rstrip(":"),
            ))

    if subcommand == "source-freshness":
        add_sources(0)
        add_methods(1000)
    elif subcommand == "seed":
        add_nodes(ctx.seeds, 0)
        add_methods(500)
        add_nodes(ctx.models, 1000)
    elif subcommand == "snapshot":
        add_nodes(ctx.snapshots, 0)
        add_methods(500)
        add_nodes(ctx.models, 1000)
    elif subcommand == "test":
        add_nodes(ctx.models, 0)
        add_nodes(ctx.tests, 500)
        add_methods(1000)
        add_sources(1500)
        add_nodes(ctx.seeds, 2000)
        add_nodes(ctx.snapshots, 2500)
    else:
        add_nodes(ctx.models, 0)
        add_methods(500)
        add_nodes(ctx.seeds, 1000)
        add_nodes(ctx.snapshots, 1500)
        add_sources(2000)
        add_nodes(ctx.exposures, 2500)
        add_nodes(ctx.tests, 3000)

    lead_hint = f" · '{atom_before[:lead_len]}' preserved" if lead_len else ""
    title = f"Select resources / methods{lead_hint}"
    return CliCompletionResult(title, _rank_items(candidates, body_before))


def _complete_flag_value(
    ctx: DbtCliContext,
    subcommand: str,
    flag_name: str,
    raw_value: str,
    start: int,
    end: int,
    cursor: int,
) -> CliCompletionResult:
    if flag_name in {"--select", "--exclude"}:
        return _complete_selector_token(ctx, subcommand, raw_value, start, end, cursor)

    candidates: list[tuple[int, str, CliCompletion, str]] = []
    if flag_name == "--target":
        for i, target in enumerate(ctx.targets):
            candidates.append((
                i,
                target.name,
                CliCompletion(target.name, target.name, target.detail, "target", start, end, append_space=True),
                target.adapter,
            ))
        return CliCompletionResult("Workspace targets (--target from profiles.yml)", _rank_items(candidates, raw_value))

    if flag_name == "--selector":
        for i, name in enumerate(ctx.selectors):
            candidates.append((
                i,
                name,
                CliCompletion(name, name, "named selector (selectors.yml)", "selector", start, end, append_space=True),
                "",
            ))
        return CliCompletionResult("Named selectors (selectors.yml)", _rank_items(candidates, raw_value))

    if flag_name == "--indirect-selection":
        for i, mode in enumerate(INDIRECT_SELECTION_MODES):
            candidates.append((
                i,
                mode,
                CliCompletion(mode, mode, _INDIRECT_DESCRIPTIONS[mode], "value", start, end, append_space=True),
                "",
            ))
        return CliCompletionResult("Indirect selection mode", _rank_items(candidates, raw_value))

    if flag_name == "--profile":
        for i, name in enumerate(ctx.profiles):
            candidates.append((
                i,
                name,
                CliCompletion(name, name, "profile from profiles.yml", "value", start, end, append_space=True),
                "",
            ))
        return CliCompletionResult("dbt profiles (profiles.yml)", _rank_items(candidates, raw_value))

    if flag_name == "--state":
        for i, path_str in enumerate(ctx.state_dirs):
            candidates.append((
                i,
                path_str,
                CliCompletion(path_str, path_str, "contains manifest.json", "path", start, end, append_space=True),
                "",
            ))
        return CliCompletionResult("State directories (--state)", _rank_items(candidates, raw_value))

    if flag_name == "--threads":
        for i, count in enumerate(("1", "2", "4", "8", "16")):
            candidates.append((
                i,
                count,
                CliCompletion(count, count, "parallel threads", "value", start, end, append_space=True),
                "",
            ))
        return CliCompletionResult("Thread count (--threads)", _rank_items(candidates, raw_value))

    if flag_name == "--resource-type":
        for i, (rt, desc) in enumerate(_RESOURCE_TYPES):
            candidates.append((
                i,
                rt,
                CliCompletion(rt, rt, desc, "value", start, end, append_space=True),
                "",
            ))
        return CliCompletionResult("Resource type (--resource-type)", _rank_items(candidates, raw_value))

    if flag_name == "--output":
        for i, (fmt, desc) in enumerate(_LIST_OUTPUT_FORMATS):
            candidates.append((
                i,
                fmt,
                CliCompletion(fmt, fmt, desc, "value", start, end, append_space=True),
                "",
            ))
        return CliCompletionResult("Output format (--output)", _rank_items(candidates, raw_value))

    if flag_name == "--vars":
        for i, (var_name, origin) in enumerate(ctx.variables):
            snippet = f"'{{{var_name}: }}'"
            detail = f"project var · {origin}" if origin else "project variable"
            candidates.append((
                i,
                var_name,
                CliCompletion(f"{var_name}  →  {snippet}", snippet, detail, "var", start, end,
                              append_space=False, cursor_back=2),
                snippet,
            ))
        return CliCompletionResult("Project variables (--vars)", _rank_items(candidates, raw_value.strip("'\"{}: ")))

    if flag_name == "--args":
        snippet = "'{key: value}'"
        item = CliCompletion(snippet, snippet, "YAML mapping of macro arguments", "value", start, end, cursor_back=2)
        return CliCompletionResult("Macro arguments (--args)", (item,))

    return CliCompletionResult(f"Value for {flag_name}", ())


def _complete_macros(ctx: DbtCliContext, needle: str, start: int, end: int) -> CliCompletionResult:
    candidates: list[tuple[int, str, CliCompletion, str]] = []
    name_counts: dict[str, int] = {}
    for name, _ in ctx.macros:
        name_counts[name] = name_counts.get(name, 0) + 1
    for i, (name, pkg) in enumerate(ctx.macros):
        use_qualified = bool(pkg and (pkg != ctx.project_name or name_counts.get(name, 0) > 1))
        insert = f"{pkg}.{name}" if use_qualified else name
        detail = f"macro · {pkg}" if pkg else "macro"
        candidates.append((
            i,
            insert,
            CliCompletion(insert, insert, detail, "macro", start, end, append_space=True),
            name,
        ))
    return CliCompletionResult("Workspace macros (run-operation)", _rank_items(candidates, needle))


def complete_cli(
    text: str,
    cursor: int,
    ctx: DbtCliContext | None,
    *,
    tasks: Sequence[ProjectTask] = (),
    history: Sequence[str] = (),
) -> CliCompletionResult:
    """Compute bounded, offline CLI IntelliSense completions at `cursor`."""
    cursor = max(0, min(cursor, len(text)))
    tokens = _tokenize_cli(text)

    # Locate the active token covering `cursor` (or create an empty slot at `cursor`).
    active_idx = len(tokens)
    active: _CliToken | None = None
    for idx, tok in enumerate(tokens):
        if tok.start <= cursor <= tok.end:
            active_idx = idx
            active = tok
            break
        if cursor < tok.start:
            active_idx = idx
            active = None
            break

    before_tokens = tokens[:active_idx]
    active_raw = active.raw if active is not None else ""
    tok_start = active.start if active is not None else cursor
    tok_end = active.end if active is not None else cursor
    rel_cursor = max(0, min(cursor - tok_start, len(active_raw)))
    active_prefix_raw = active_raw[:rel_cursor]
    active_prefix_val = active_prefix_raw.lstrip("'\"") if active_prefix_raw else ""

    # When dbt is disabled for this workspace, NEVER offer dbt completions.
    if ctx is None:
        if not text.strip():
            return CliCompletionResult("Commands", ())
        candidates: list[tuple[int, str, CliCompletion, str]] = []
        for i, cmd in enumerate(history):
            candidates.append((
                i, cmd, CliCompletion(cmd, cmd, "recent command", "history", 0, len(text)), "",
            ))
        off = len(history)
        for i, task in enumerate(tasks):
            cmd = task.command_display
            candidates.append((
                off + i, cmd, CliCompletion(task.name, cmd, task.description or task.source_file, "task", 0, len(text)), task.name,
            ))
        return CliCompletionResult("Commands & tasks", _rank_items(candidates, text.strip()))

    # 1. Start of command line (token 0)
    if not before_tokens:
        candidates = []
        for i, cmd in enumerate(history):
            candidates.append((
                i, cmd, CliCompletion(cmd, cmd, "recent command", "history", 0, len(text)), "",
            ))
        off = len(history) + 10
        for i, (cmd_name, _, desc) in enumerate(_DBT_SUBCOMMANDS):
            full = f"dbt {cmd_name}"
            candidates.append((
                off + i,
                full,
                CliCompletion(full, full, desc, "command", tok_start, tok_end, append_space=True, retrigger=True),
                cmd_name,
            ))
        candidates.append((
            off + len(_DBT_SUBCOMMANDS),
            "uv run dbt",
            CliCompletion("uv run dbt", "uv run dbt", "Run dbt via uv in this project", "command",
                          tok_start, tok_end, append_space=True, retrigger=True),
            "uv",
        ))
        task_off = off + len(_DBT_SUBCOMMANDS) + 10
        for i, task in enumerate(tasks):
            cmd = task.command_display
            candidates.append((
                task_off + i,
                cmd,
                CliCompletion(task.name, cmd, task.description or task.source_file, "task", 0, len(text)),
                task.name,
            ))
        return CliCompletionResult("dbt commands & workspace tasks", _rank_items(candidates, active_prefix_val))

    # 2. Check launcher prefix (`dbt`, `uv run dbt`, or bare dbt subcommand shorthand)
    head = [t.value for t in before_tokens]
    head_l = [v.casefold() for v in head]

    if head_l == ["uv"]:
        cands = [
            (0, "run dbt", CliCompletion("run dbt", "run dbt", "Run dbt through uv", "command",
                                         tok_start, tok_end, append_space=True, retrigger=True), "run"),
            (1, "run", CliCompletion("run", "run", "Run a command in uv environment", "command",
                                     tok_start, tok_end, append_space=True, retrigger=True), ""),
        ]
        return CliCompletionResult("uv command", _rank_items(cands, active_prefix_val))

    if head_l == ["uv", "run"]:
        cands = [
            (0, "dbt", CliCompletion("dbt", "dbt", "Run dbt CLI through uv", "command",
                                     tok_start, tok_end, append_space=True, retrigger=True), ""),
        ]
        for i, (cmd_name, _, desc) in enumerate(_DBT_SUBCOMMANDS[:8]):
            full = f"dbt {cmd_name}"
            cands.append((
                i + 1, full,
                CliCompletion(full, full, desc, "command", tok_start, tok_end, append_space=True, retrigger=True),
                cmd_name,
            ))
        return CliCompletionResult("uv run · dbt commands", _rank_items(cands, active_prefix_val))

    dbt_prefix_len = 0
    if head_l[0] in {"dbt", "dbt.exe"}:
        dbt_prefix_len = 1
    elif len(head_l) >= 3 and head_l[:2] == ["uv", "run"] and head_l[2] in {"dbt", "dbt.exe"}:
        dbt_prefix_len = 3
    elif head_l[0] in _BARE_SUBCOMMANDS:
        dbt_prefix_len = 0
    else:
        return CliCompletionResult("Command", ())

    dbt_before = before_tokens[dbt_prefix_len:]

    # 3. Walk tokens before cursor to determine subcommand & active flag context
    subcommand = ""
    used_flags: set[str] = set()
    expecting_flag: str | None = None
    multi_value_flag: str | None = None
    multi_value_count = 0
    has_macro = False

    for tok in dbt_before:
        val = tok.value
        if expecting_flag is not None:
            expecting_flag = None
            continue
        if val.startswith("-"):
            multi_value_flag = None
            multi_value_count = 0
            flag_part, has_eq, _ = val.partition("=")
            spec = _FLAG_BY_NAME.get(flag_part)
            if spec is not None:
                used_flags.add(spec.name)
                if spec.multi_value:
                    if has_eq:
                        multi_value_flag = spec.name
                        multi_value_count = 1
                    else:
                        multi_value_flag = spec.name
                        multi_value_count = 0
                elif spec.takes_value and not has_eq:
                    expecting_flag = spec.name
            continue
        if multi_value_flag is not None:
            multi_value_count += 1
            continue
        if not subcommand:
            low = val.casefold()
            if low == "ls":
                subcommand = "list"
            else:
                subcommand = low
            continue
        if subcommand == "source" and val.casefold() == "freshness":
            subcommand = "source-freshness"
            continue
        if subcommand == "docs" and val.casefold() in {"generate", "serve"}:
            subcommand = f"docs-{val.casefold()}"
            continue
        if subcommand == "run-operation" and not has_macro:
            has_macro = True
            continue

    # 4. Inline `--flag=value` syntax at active token
    if active_prefix_raw.startswith("-") and "=" in active_prefix_raw:
        flag_part, _, val_part = active_raw.partition("=")
        spec = _FLAG_BY_NAME.get(flag_part)
        if spec is not None and spec.takes_value:
            val_start = tok_start + len(flag_part) + 1
            val_needle = val_part if spec.name in {"--select", "--exclude"} else val_part[: max(0, cursor - val_start)]
            return _complete_flag_value(ctx, subcommand, spec.name, val_needle, val_start, tok_end, cursor)

    # 5. Single-value flag expecting a value
    if expecting_flag is not None:
        val_arg = active_raw if expecting_flag in {"--select", "--exclude"} else active_prefix_val
        return _complete_flag_value(ctx, subcommand, expecting_flag, val_arg, tok_start, tok_end, cursor)

    # 6. Subcommand position (e.g. `dbt |` or `uv run dbt |`)
    if not subcommand:
        if active_prefix_raw.startswith("-"):
            return _complete_flags("", used_flags, active_prefix_raw, tok_start, tok_end)
        cands = [
            (i, cmd_name, CliCompletion(cmd_name, cmd_name, desc, "subcommand",
                                        tok_start, tok_end, append_space=True, retrigger=True), "")
            for i, (cmd_name, _, desc) in enumerate(_DBT_SUBCOMMANDS)
        ]
        return CliCompletionResult("dbt subcommands", _rank_items(cands, active_prefix_val))

    if subcommand == "source":
        cands = [(0, "freshness", CliCompletion("freshness", "freshness", "Check source freshness",
                                                "subcommand", tok_start, tok_end, append_space=True, retrigger=True), "")]
        return CliCompletionResult("dbt source subcommand", _rank_items(cands, active_prefix_val))

    if subcommand == "docs":
        cands = [
            (0, "generate", CliCompletion("generate", "generate", "Generate docs catalog & manifest",
                                          "subcommand", tok_start, tok_end, append_space=True), ""),
            (1, "serve", CliCompletion("serve", "serve", "Serve dbt docs site",
                                       "subcommand", tok_start, tok_end, append_space=True), ""),
        ]
        return CliCompletionResult("dbt docs subcommand", _rank_items(cands, active_prefix_val))

    # 7. `dbt run-operation <macro>` positional macro name
    if subcommand == "run-operation" and not has_macro and not active_prefix_raw.startswith("-"):
        return _complete_macros(ctx, active_prefix_val, tok_start, tok_end)

    # 8. Inside multi-value `--select` / `--exclude`
    if multi_value_flag in {"--select", "--exclude"}:
        if active_prefix_raw.startswith("-"):
            return _complete_flags(subcommand, used_flags, active_prefix_raw, tok_start, tok_end)
        if multi_value_count == 0 or active_raw:
            return _complete_selector_token(ctx, subcommand, active_raw, tok_start, tok_end, cursor)
        # User finished at least one selection token and pressed Space: offer follow-up flags first,
        # plus additional union selection candidates below.
        flag_res = _complete_flags(subcommand, used_flags, "", tok_start, tok_end)
        sel_res = _complete_selector_token(ctx, subcommand, "", tok_start, tok_end, cursor)
        combined = (*flag_res.items[:14], *sel_res.items[: max(0, _MAX_COMPLETIONS - 14)])
        return CliCompletionResult(f"Flags or additional {multi_value_flag} resources", combined)

    # 9. Otherwise: complete flags for the active subcommand
    return _complete_flags(subcommand, used_flags, active_prefix_raw, tok_start, tok_end)


# ---------------------------------------------------------------------------
# Structured dbt CLI parser & live execution preview
# ---------------------------------------------------------------------------

def parse_dbt_cli_command(argv: Sequence[str], *, dbt_enabled: bool = True) -> ParsedDbtCommand:
    """Parse a user-entered CLI argv into a structured dbt plan when safely supported."""
    raw = tuple(argv)
    if not raw or not dbt_enabled:
        return ParsedDbtCommand(raw_argv=raw)

    head0 = raw[0].casefold()
    use_uv = False
    args: tuple[str, ...] = ()
    if head0 in {"dbt", "dbt.exe"}:
        args = raw[1:]
    elif len(raw) >= 3 and head0 == "uv" and raw[1].casefold() == "run" and raw[2].casefold() in {"dbt", "dbt.exe"}:
        use_uv = True
        args = raw[3:]
    elif head0 in _BARE_SUBCOMMANDS:
        # Guard POSIX `/usr/bin/test`: only treat bare `test` as dbt test when empty or using long dbt flags.
        if head0 == "test" and len(raw) > 1 and not any(
            (flag := tok.partition("=")[0]).startswith("--") and flag in _DBT_ONLY_FLAGS
            for tok in raw[1:]
        ):
            return ParsedDbtCommand(raw_argv=raw)
        args = raw
    else:
        return ParsedDbtCommand(raw_argv=raw)

    if not args:
        return ParsedDbtCommand(
            raw_argv=raw,
            is_dbt=True,
            use_uv_runtime=use_uv,
            error="Enter a dbt subcommand (e.g. dbt run --select +model+).",
            normalized_argv=("dbt",),
        )

    subcommand = ""
    target_override = ""
    profiles_dir = ""
    profile = ""
    select_tokens: list[str] = []
    exclude_tokens: list[str] = []
    named_selector = ""
    state_path = ""
    defer = False
    full_refresh = False
    threads: int | None = None
    fail_fast = False
    store_failures = False
    indirect_selection: IndirectSelection | None = None
    vars_override = ""
    macro_name = ""
    macro_args = ""
    extra_flags: list[str] = []
    normalized_args: list[str] = list(args)

    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            extra_flags.extend(args[i:])
            break
        if tok.startswith("-"):
            flag_part, has_eq, eq_val = tok.partition("=")
            spec = _FLAG_BY_NAME.get(flag_part)
            if spec is None:
                extra_flags.append(tok)
                i += 1
                continue
            cname = spec.name
            if cname in {"--select", "--exclude"}:
                bucket = select_tokens if cname == "--select" else exclude_tokens
                if has_eq:
                    if not eq_val:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error=f"Provide a value after {flag_part}.")
                    bucket.append(eq_val)
                    i += 1
                else:
                    i += 1
                    collected = 0
                    while i < n and not args[i].startswith("-"):
                        bucket.append(args[i])
                        collected += 1
                        i += 1
                    if collected == 0:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error=f"Provide at least one selection expression after {flag_part}.")
                continue
            if spec.takes_value:
                if has_eq:
                    val = eq_val
                    i += 1
                else:
                    if i + 1 >= n:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error=f"Missing value after {flag_part}.")
                    val = args[i + 1]
                    i += 2
                if not val:
                    return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                            error=f"Missing value after {flag_part}.")
                if cname == "--target":
                    if target_override:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error="Specify --target only once.")
                    target_override = val
                elif cname == "--selector":
                    if named_selector:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error="Specify --selector only once.")
                    named_selector = val
                elif cname == "--state":
                    state_path = val
                elif cname == "--threads":
                    if not val.isdigit() or not 1 <= int(val) <= 64:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error="--threads must be a whole number from 1 to 64.")
                    threads = int(val)
                elif cname == "--indirect-selection":
                    if val not in INDIRECT_SELECTION_MODES:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error="--indirect-selection must be eager, cautious, buildable, or empty.")
                    indirect_selection = val  # type: ignore[assignment]
                elif cname == "--vars":
                    try:
                        vars_override = validate_run_vars(val)
                    except DbtError as exc:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error=str(exc))
                elif cname == "--args":
                    try:
                        macro_args = validate_run_vars(val)
                    except DbtError as exc:
                        return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                                error=str(exc))
                elif cname == "--profiles-dir":
                    profiles_dir = val
                elif cname == "--profile":
                    profile = val
                else:
                    extra_flags.extend((flag_part, val))
                continue
            # Boolean switch
            if has_eq:
                extra_flags.append(tok)
            elif cname == "--full-refresh":
                full_refresh = True
            elif cname == "--fail-fast":
                fail_fast = True
            elif cname == "--store-failures":
                store_failures = True
            elif cname == "--defer":
                defer = True
            else:
                extra_flags.append(cname)
            i += 1
            continue

        # Positional tokens: subcommand or run-operation macro name
        if not subcommand:
            low = tok.casefold()
            if low == "ls":
                subcommand = "list"
            else:
                subcommand = low
            i += 1
            continue
        if subcommand == "source" and tok.casefold() == "freshness":
            subcommand = "source-freshness"
            i += 1
            continue
        if subcommand == "docs" and tok.casefold() in {"generate", "serve"}:
            subcommand = f"docs-{tok.casefold()}"
            i += 1
            continue
        if subcommand == "run-operation" and not macro_name:
            if not _MACRO_NAME.fullmatch(tok):
                return ParsedDbtCommand(raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
                                        error="Enter a valid dbt macro name (macro_name or package.macro_name).")
            macro_name = tok
            i += 1
            continue
        extra_flags.append(tok)
        i += 1

    # Validate cross-flag constraints common to dbt Core
    if named_selector and (select_tokens or exclude_tokens):
        return ParsedDbtCommand(
            raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
            error="Use either --selector or --select/--exclude, not both.",
        )
    if full_refresh and subcommand in {"test", "compile", "snapshot", "source-freshness", "run-operation", "debug", "deps", "parse"}:
        return ParsedDbtCommand(
            raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
            error=f"--full-refresh is not supported on dbt {subcommand}.",
        )
    if store_failures and subcommand not in {"test", "build", ""}:
        return ParsedDbtCommand(
            raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
            error=f"--store-failures is only supported on dbt test and build.",
        )
    if subcommand == "run-operation" and not macro_name:
        return ParsedDbtCommand(
            raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
            error="Provide a macro name after run-operation (e.g. dbt run-operation my_macro).",
        )
    if macro_args and subcommand != "run-operation":
        return ParsedDbtCommand(
            raw_argv=raw, is_dbt=True, use_uv_runtime=use_uv, subcommand=subcommand,
            error="--args is only supported on dbt run-operation.",
        )

    # Determine whether this exact invocation maps cleanly onto prepare_dbt_run -> WorkspaceRuns.start
    structured_map: dict[str, DbtModelCommand] = {
        "run": "run",
        "build": "build",
        "test": "test",
        "compile": "compile",
        "seed": "seed",
        "snapshot": "snapshot",
        "source-freshness": "source-freshness",
        "run-operation": "run-operation",
        "parse": "parse",
        "debug": "debug",
    }
    dbt_cmd: DbtModelCommand | None = structured_map.get(subcommand)
    can_structure = dbt_cmd is not None and not extra_flags and not profile

    # Refine per-subcommand boundaries matching prepare_dbt_run contracts.
    if can_structure and dbt_cmd == "compile":
        if named_selector or (exclude_tokens and not select_tokens):
            can_structure = False
        elif not select_tokens and not exclude_tokens and not state_path and not defer and not vars_override:
            dbt_cmd = "compile-project"
        elif not select_tokens:
            can_structure = False
    if can_structure and dbt_cmd == "parse" and (select_tokens or exclude_tokens or named_selector or state_path or defer or vars_override):
        can_structure = False
    if can_structure and dbt_cmd == "debug" and (select_tokens or exclude_tokens or named_selector or state_path or defer):
        can_structure = False
    if can_structure and dbt_cmd == "source-freshness" and (state_path or defer):
        can_structure = False
    if can_structure and dbt_cmd == "run-operation" and (select_tokens or exclude_tokens or named_selector or state_path or defer):
        can_structure = False
    if can_structure and indirect_selection is not None and dbt_cmd not in {"test", "build"}:
        can_structure = False

    warnings: list[str] = []
    if full_refresh:
        warnings.append("--full-refresh rebuilds incremental models from scratch")

    normalized_argv = (("uv", "run", "dbt", *normalized_args) if use_uv else ("dbt", *normalized_args))

    return ParsedDbtCommand(
        raw_argv=raw,
        is_dbt=True,
        use_uv_runtime=use_uv,
        subcommand=subcommand,
        structured=can_structure,
        dbt_command=dbt_cmd if can_structure else None,
        warnings=tuple(warnings),
        target_override=target_override,
        profiles_dir=profiles_dir,
        profile=profile,
        select=tuple(select_tokens),
        exclude=tuple(exclude_tokens),
        named_selector=named_selector,
        state_path=state_path,
        defer=defer,
        full_refresh=full_refresh,
        threads=threads,
        fail_fast=fail_fast,
        store_failures=store_failures,
        indirect_selection=indirect_selection,
        vars_override=vars_override,
        macro_name=macro_name,
        macro_args=macro_args,
        extra_flags=tuple(extra_flags),
        normalized_argv=normalized_argv,
    )


def describe_command_preview(
    text: str,
    ctx: DbtCliContext | None,
    *,
    mode: str = "non_interactive",
) -> CommandPreview:
    """Produce a real-time one-line execution preview and validation feedback."""
    raw = text.strip()
    if not raw:
        if ctx is not None:
            return CommandPreview(
                "Type a dbt command (e.g. dbt run --target stage --select +model+) or choose a preset below.",
                "muted",
            )
        return CommandPreview("Type a terminal command or choose a project task below.", "muted")

    try:
        argv = parse_custom_command(raw)
    except CommandRunnerError as exc:
        return CommandPreview(str(exc), "error")

    # Helpful nudge if a dbt user typed `uv run --target ...` forgetting `dbt run`
    if (
        ctx is not None
        and len(argv) >= 3
        and argv[0].casefold() == "uv"
        and argv[1].casefold() == "run"
        and argv[2].partition("=")[0] in _DBT_ONLY_FLAGS
    ):
        return CommandPreview(
            "Tip: `uv run` needs a command name — did you mean `uv run dbt run ...`?",
            "warn",
        )

    parsed = parse_dbt_cli_command(argv, dbt_enabled=ctx is not None)
    if not parsed.is_dbt:
        mode_tag = "interactive terminal" if mode == "interactive" else "streamed in Runs"
        return CommandPreview(f"Terminal command · {mode_tag}", "muted")

    if parsed.error:
        return CommandPreview(parsed.error, "error")

    assert ctx is not None
    eff_target = parsed.target_override or ctx.active_target or ctx.default_target
    target_map = {t.name: t for t in ctx.targets}
    target_item = target_map.get(eff_target) if eff_target else None

    if parsed.target_override and not parsed.profiles_dir and target_map and parsed.target_override not in target_map:
        known = ", ".join(t.name for t in ctx.targets[:6])
        return CommandPreview(
            f"Unknown target '{parsed.target_override}' in profiles.yml (available: {known})",
            "warn",
        )
    if target_item is not None and target_item.is_protected:
        return CommandPreview(
            f"PROTECTED TARGET '{target_item.name}' — execution is blocked by workspace protection.",
            "error",
        )

    verb_label = "source freshness" if parsed.subcommand == "source-freshness" else parsed.subcommand
    parts = [f"dbt {verb_label}" if verb_label else "dbt"]
    if eff_target:
        t_desc = f"{eff_target} ({target_item.adapter})" if (target_item and target_item.adapter) else eff_target
        parts.append(f"target: {t_desc}")
    if parsed.named_selector:
        parts.append(f"selector: {parsed.named_selector}")
    elif parsed.select:
        parts.append(f"select: {' '.join(parsed.select)}")
    if parsed.exclude:
        parts.append(f"exclude: {' '.join(parsed.exclude)}")
    if parsed.macro_name:
        parts.append(f"macro: {parsed.macro_name}")
    if parsed.full_refresh:
        parts.append("--full-refresh (rebuilds incrementals)")
    if parsed.fail_fast:
        parts.append("--fail-fast")
    if parsed.store_failures:
        parts.append("--store-failures")
    if parsed.defer:
        parts.append("--defer")
    if mode == "interactive":
        parts.append("interactive terminal")
    elif parsed.structured:
        parts.append("Runs · live nodes")
    else:
        parts.append("Runs · streamed")

    tone: Literal["muted", "ok", "warn", "error"] = "warn" if parsed.full_refresh else "ok"
    return CommandPreview(" · ".join(parts), tone)


def apply_cli_completion(text: str, completion: CliCompletion) -> tuple[str, int]:
    """Apply a completion span to `text`, avoiding duplicate spaces and returning `(new_text, new_cursor)`."""
    before = text[:completion.replace_start]
    after = text[completion.replace_end:]
    insert = completion.insert
    if completion.append_space and not after.startswith(" "):
        insert += " "
    new_text = before + insert + after
    new_cursor = max(len(before), len(before) + len(insert) - completion.cursor_back)
    return new_text, new_cursor
