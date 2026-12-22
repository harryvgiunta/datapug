"""Project-wide review. Plans contain only changed authored files, never commands."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import os
from pathlib import Path

from datapug_dbt._dbt_doc_catalog import advisory_catalog
from datapug_dbt.dbt import DbtError, _artifact_directory
from datapug_dbt.dbt_create import ARTIFACT_ROOTS
from datapug_dbt.dbt_edits import DbtDraft
from datapug_dbt.dbt_files import DbtFile, DbtFiles
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_profiles import DbtTargetSettings, postgres_route
from datapug_dbt.dbt_project_docs import Describe, DocCounts, DocManifest, DocProgress, DocTable, plan_project_docs
from datapug_dbt.dbt_sqlite_catalog import read_sqlite_catalog
from datapug.formatting import FormattingProfile
from datapug.repo_formatting import (
    TOOL_LABELS as PROJECT_TOOLS,
    RepoFormatConfig,
    detect_repo_formatting,
    is_sqlfluff_ignored,
    is_sqlfmt_excluded,
)
from datapug.sql import SchemaContext, TableDef
from .dbt_layout import DbtFormatError, dbt_layout_edits


@dataclass(frozen=True)
class LinkedInput:
    path: str
    revision: str
    local: bool
    dirty_text: str | None
    edited_preview: bool


@dataclass(frozen=True)
class MaintenancePlan:
    drafts: tuple[DbtDraft, ...]
    notes: tuple[str, ...]
    inputs: dict[str, tuple[str, bool]]
    metadata: tuple
    manifest: tuple[DocTable, ...] = ()
    summary: dict[str, DocCounts] = field(default_factory=dict)


class _ReviewFiles(DbtFiles):
    """Remember revisions, not file bodies, including reads made by the dbt index."""

    def __init__(self, home: str) -> None:
        self.inputs: dict[str, tuple[str, bool]] = {}
        self.changed = ""
        super().__init__(home)

    def read(self, relative: str, *, missing: bool = False, compute_revision: bool = True) -> DbtFile:
        # Always compute revisions so _ReviewFiles detects mid-review edits even during DbtIndex reads.
        current = super().read(relative, missing=missing, compute_revision=True)
        key = current.revision, current.bom
        if self.inputs.setdefault(relative, key) != key:
            self.changed = relative
            raise DbtError(f"{relative} changed during review. Reopen the action.")
        return current


def eligible_model_paths(project: DbtFiles) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return confined, non-ignored SQL model paths and skip notes for Python models."""
    ignored = DbtIgnore(project)
    # The most specific configured folder owns a file. A tie with a non-model
    # resource is ambiguous and must not authorize formatting a macro or test.
    roots: dict[Path, bool] = {}
    for kind, setting in ARTIFACT_ROOTS.items():
        if project.config.get(setting[0]) == [] and kind != "model":
            continue
        for root in project.directories(*setting):
            relative_root = root.relative_to(project.root)
            roots[relative_root] = roots.get(relative_root, True) and kind == "model"
    sql_paths: list[str] = []
    notes: list[str] = []
    for path in project.paths(ignore_directory=ignored.git_ignored):
        relative = Path(path)
        if (relative.suffix.lower() not in {".sql", ".py"} or not next(
                (roots[p] for p in relative.parents if p in roots), False) or ignored.match_file(path)):
            continue
        if relative.suffix.lower() == ".py":
            notes.append(f"Skipped {path}: Python models are not SQL.")
            continue
        sql_paths.append(path)
    return tuple(sql_paths), tuple(notes)


def _format(
    project: DbtFiles,
    read_file,
    dialect: str,
    profile: FormattingProfile,
    *,
    repo_config: RepoFormatConfig | None = None,
):
    sql_paths, py_notes = eligible_model_paths(project)
    drafts: list[DbtDraft] = []
    notes: list[str] = list(py_notes)
    if repo_config is not None and repo_config.is_repo_managed:
        tool_name = PROJECT_TOOLS.get(repo_config.tool, repo_config.tool)
        reason = "not trusted yet" if repo_config.executable is not None else "not installed"
        notes.insert(0, f"Using DataPug built-in formatter matched to {repo_config.summary} ({tool_name} CLI {reason}).")
    total = 0
    for path in sql_paths:
        effective = profile
        if repo_config is not None and repo_config.is_repo_managed:
            file_cfg = detect_repo_formatting(
                project.root,
                repo_root=repo_config.root,
                file_path=path,
                mode=repo_config.mode,
                user_profile=profile,
            )
            if file_cfg.tool == "sqlfmt" and is_sqlfmt_excluded(file_cfg, path):
                notes.append(f"Skipped {path}: excluded by sqlfmt configuration.")
                continue
            if file_cfg.tool == "sqlfluff" and is_sqlfluff_ignored(project.root, file_cfg.root, path):
                notes.append(f"Skipped {path}: ignored by .sqlfluffignore.")
                continue
            effective = file_cfg.profile
        try:
            before = read_file(path)
            text = before.text
            chunks, end = [], 0
            for edit in dbt_layout_edits(text, dialect, 0, len(text), effective):
                chunks.extend((text[end:edit.start], edit.replacement))
                end = edit.end
            if chunks:
                chunks.append(text[end:])
                after = "".join(chunks)
                if after != text:
                    drafts.append(DbtDraft(path, before, after))
                    total += len(text) + len(after)
        except DbtFormatError as exc:
            notes.append(f"Skipped {path}: {exc}")
        if total > 64 * 1024 * 1024:
            raise DbtError("Formatted changes exceed the project review limit; no files were written.")
    return tuple(drafts), tuple(notes)


async def build_cli_format_plan(
    home: str,
    pages: tuple[LinkedInput, ...],
    *,
    dialect: str,
    repo_config: RepoFormatConfig,
) -> MaintenancePlan:
    """Build a reviewed MaintenancePlan using the trusted repository CLI (sqlfmt / SQLFluff)."""
    if not repo_config.is_repo_managed or repo_config.executable is None:
        raise DbtError("No trusted repository formatter CLI is available.")

    def _prepare_inputs():
        project = _ReviewFiles(home)
        if project.config_error:
            raise DbtError(project.config_error)
        dirty: set[str] = set()
        for page in pages:
            if not page.local or page.dirty_text is None:
                continue
            if page.path == "dbt_project.yml" or Path(page.path).name in {".gitignore", ".dbtignore"}:
                raise DbtError(f"Save or discard the unsaved project settings in {page.path} before reviewing.")
            dirty.add(page.path)
        sql_paths, py_notes = eligible_model_paths(project)
        return project, sql_paths, py_notes, frozenset(dirty)

    project, sql_paths, py_notes, dirty = await asyncio.to_thread(_prepare_inputs)
    if not sql_paths:
        return MaintenancePlan((), py_notes, project.inputs, (repo_config.tool, repo_config.config_digest))

    from datapug_dbt.project_tools import run_project_tool

    report = await run_project_tool(
        home,
        repo_config.tool,
        str(repo_config.executable),
        None,
        trusted=True,
        fixes=True,
        dialect=dialect,
        blocked=dirty,
        paths=sql_paths,
        config_root=repo_config.root if repo_config.root != project.root else None,
    )
    inputs: dict[str, tuple[str, bool]] = dict(project.inputs)
    notes: list[str] = list(py_notes)
    for entry in report.files:
        inputs[entry.path] = (entry.before.revision, entry.before.bom)
        if entry.note and entry.draft is None and not entry.note.startswith("Clean"):
            notes.append(f"{entry.path}: {entry.note}")
    destinations = {Path(d.path.casefold()): d.path for d in report.drafts}
    for page in pages:
        destination = destinations.get(Path(page.path.casefold()))
        if destination and (destination != page.path or page.dirty_text is not None or page.edited_preview):
            raise DbtError(f"Save or discard the conflicting draft for {page.path} before applying project changes.")
        if (destination or page.local) and page.path in inputs and inputs[page.path][0] != page.revision:
            raise DbtError(f"{page.path} changed on disk. Review or reload its linked page first.")
    controls_sig = tuple(sorted((k, v.hex() if v is not None else "") for k, v in report.controls.items()))
    return MaintenancePlan(
        report.drafts,
        tuple(notes),
        inputs,
        (repo_config.tool, str(repo_config.executable), controls_sig),
    )


def build_maintenance_plan(home: str, pages: tuple[LinkedInput, ...], *, document: bool, dialect: str,
                           formatting: FormattingProfile, settings: DbtTargetSettings, schema: SchemaContext,
                           postgres: tuple[str, str, str, str],
                           progress: Callable[[DocProgress], None] | None = None,
                           describe: Describe | None = None,
                           project_only: bool = False,
                           repo_config: RepoFormatConfig | None = None) -> MaintenancePlan:
    project = _ReviewFiles(home)
    if project.config_error:
        raise DbtError(project.config_error)
    dirty: dict[str, str] = {}
    for page in pages:
        if not page.local or page.dirty_text is None:
            continue
        if page.path == "dbt_project.yml" or Path(page.path).name in {".gitignore", ".dbtignore"}:
            raise DbtError(f"Save or discard the unsaved project settings in {page.path} before reviewing.")
        if dirty.setdefault(page.path, page.dirty_text) != page.dirty_text:
            raise DbtError(f"Multiple open drafts disagree about {page.path}.")

    def read_file(path: str) -> DbtFile:
        disk = project.read(path, missing=True)
        return DbtFile(dirty[path], disk.revision, disk.bom) if path in dirty else disk

    metadata = ()
    manifest = None
    if not document:
        drafts, notes = _format(project, read_file, dialect, formatting, repo_config=repo_config)
    else:
        manifest = DocManifest(progress)
        manifest.report('Indexing project models and source declarations')
        warnings = []
        target = None
        artifacts = True
        try:
            profile = settings.profile(project.root, project.config)
            if profile:
                target = profile.select(settings.override)
                if project_only and target.adapter == 'sqlite':
                    manifest.report('Reading current SQLite project schema')
                    catalog = read_sqlite_catalog(project.root, target)
                    dialect = 'sqlite'
                    schema = SchemaContext(default_schema=catalog.default_schema, dialect=dialect, tables=tuple(
                        TableDef(name=name, columns=entry['columns'], kind=entry['kind'],
                                 foreign_keys=entry['foreign_keys']) for name, entry in catalog.datasets.items()))
                    metadata = (catalog.identity,)
                elif schema.tables:
                    route = postgres_route(target, os.environ) if dialect == 'postgres' else None
                    if route is None or (route.host.casefold(), route.port, route.database, route.schema) != postgres:
                        schema = SchemaContext()
                        warnings.append("Native catalog not used: the selected dbt output does not match the connected source.")
            elif "profile" in project.config:
                raise DbtError("No verifiable dbt profile for the project.")
            artifact = project._path((_artifact_directory(project.config, target) / "manifest.json").as_posix())
            try:
                st = artifact.stat()
                stamp = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
            except FileNotFoundError:
                stamp = ()
            metadata += (target, stamp)
        except (DbtError, OSError) as exc:
            artifacts = False
            schema = SchemaContext()
            warnings.append(f"Target metadata not used: {exc}")
        if not schema.tables:
            warnings.append("No verified live catalog columns. Link or connect this workspace to the matching dbt "
                            "target, then reopen Document Project. Existing columns are retained where evidence is "
                            "incomplete.")
        index = DbtIndex(project, dirty, dialect=dialect, target_settings=settings, include_artifact=artifacts)
        advisory = {}
        if artifacts and target is not None:
            try:
                advisory, stamps, note = advisory_catalog(index, target)
                metadata += (stamps,)
                if note:
                    warnings.append(note)
            except (DbtError, OSError) as exc:
                warnings.append(f'Catalog not used: {exc}')
        for path in dirty:
            # The index reads draft text instead of disk for these dependencies.
            try:
                index.read(path)
            except DbtError:
                continue
            read_file(path)
        drafts, skipped = plan_project_docs(project, index, schema, dialect, read_file, advisory=advisory,
                                           manifest=manifest, discover=True, target=target, describe=describe,
                                           target_schema=postgres[3] or (target.schema if target else None))
        notes = tuple(dict.fromkeys((*warnings, *index.warnings, *skipped)))
    if project.changed:
        raise DbtError(f"{project.changed} changed during review. Reopen the action.")
    destinations = {Path(d.path.casefold()): d.path for d in drafts}
    for page in pages:
        destination = destinations.get(Path(page.path.casefold()))
        if destination and (destination != page.path or page.dirty_text is not None or page.edited_preview):
            raise DbtError(f"Save or discard the conflicting draft for {page.path} before applying project changes.")
        if (destination or page.local) and page.path in project.inputs and project.inputs[page.path][0] != page.revision:
            raise DbtError(f"{page.path} changed on disk. Review or reload its linked page first.")
    return MaintenancePlan(drafts, notes, project.inputs, metadata,
                           tuple(manifest.tables.values()) if manifest else (), manifest.summary if manifest else {})
