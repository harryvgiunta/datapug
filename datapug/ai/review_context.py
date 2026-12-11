"""Typed host review & publication validator bridging WorkspaceOverlay to IDE Apply/Review."""
from __future__ import annotations

import ast
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from datapug.dbt import DbtError
from datapug.dbt_edits import DbtDraft
from datapug.dbt_files import DbtFile, DbtFiles
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_move import DbtFileMove, plan_file_move
from datapug.engine import DataSource
from datapug.sql import FnDef, SqlError, parse_sql, validate_function
from .context import AIProposal, AIQuery
from .dbt_validation import DbtJinjaError, validate_dbt_sql
from .overlay import StagedFile, WorkspaceOverlay

DraftReader = Callable[[DbtFiles, str], DbtFile]
_MAX_FILE_CHARS = 512 * 1024


def _seed_header(text: str) -> str:
    idx = text.find("\n")
    return text if idx < 0 else text[: idx + 1]


def _validate_file_content(path: str, text: str, dialect: str, *, before_text: str | None = None) -> None:
    if len(text) > _MAX_FILE_CHARS or any(ord(c) < 32 and c not in "\t\n\r" for c in text):
        raise DbtError(f"{path} exceeds size limit or contains unsupported control characters.")
    suffix = Path(path).suffix.lower()
    if suffix == ".sql":
        validate_dbt_sql(text, dialect, dbt_file=True)
    elif suffix in {".yml", ".yaml"}:
        try:
            loaded = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise DbtError(f"Invalid YAML in {path}: {exc}") from None
        if loaded is not None and not isinstance(loaded, dict):
            raise DbtError(f"{path} must contain a YAML mapping.")
    elif suffix == ".py":
        try:
            ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            raise DbtError(f"{path} is not valid Python.") from None
    elif suffix == ".csv" and before_text is not None:
        old_header = _seed_header(before_text)
        new_header = _seed_header(text)
        if not new_header.strip() or text[len(new_header):] != before_text[len(old_header):]:
            raise DbtError("CSV edits may change only the header line while preserving all data rows.")


@dataclass(frozen=True)
class _YamlRef:
    home: Path


class OverlayReviewContext:
    """Authoritative host validation & publication guard for one OMP turn's overlay."""

    def __init__(
        self,
        *,
        session: Any,
        source: DataSource,
        source_key: str,
        overlay: WorkspaceOverlay,
        parameters: tuple[str, ...] | None = None,
        function_name: str = "",
        dbt_home: str = "",
        model_folder: str | None = None,
        is_run_fix: bool = False,
        advice_only: bool = False,
        read_file: DraftReader | None = None,
        review_files: Callable[[], tuple[DraftReader, Iterable[str]]] | None = None,
    ) -> None:
        self.session = session
        self.source = source
        self.source_id = source.id
        self.source_key = source_key
        self.overlay = overlay
        self.parameters = parameters
        self.function_name = function_name
        self.dbt_home = dbt_home
        self.model_folder = model_folder
        self.is_run_fix = is_run_fix
        self.advice_only = advice_only
        self._read_file = read_file
        self._review_files = review_files
        self.yaml = _YamlRef(Path(dbt_home)) if dbt_home else None
        self.saved_functions: list[str] = []
        self._function_baselines = dict(session.functions_for(source.id)) if hasattr(session, "functions_for") else {}
        self._published: dict[str, DbtFile] = {}
        self._revoked: str = ""

    @property
    def staged_paths(self) -> frozenset[str]:
        return frozenset(self.overlay.staged_files.keys())

    @property
    def model_target_kind(self) -> str:
        if self.is_run_fix:
            return "run_fix"
        if self.model_folder is not None:
            return "new"
        return "workspace"

    @property
    def model_target_label(self) -> str:
        if self.model_folder is not None:
            return f"New model in {self.model_folder}/" if self.model_folder else "New dbt model"
        if self.overlay.staged_files:
            paths = sorted(self.overlay.staged_files.keys())
            if len(paths) == 1:
                return paths[0]
            return f"{len(paths)} staged files"
        return "workspace"

    def _source_current(self) -> bool:
        current = self.session.sources.get(self.source_id)
        if current is self.source:
            return True
        # Allow seamless rebind if the exact physical workspace reconnected in place.
        for sid, src in self.session.sources.items():
            if self.session.source_key(sid) == self.source_key and src.dialect == self.source.dialect:
                self.source = src
                self.source_id = sid
                return True
        return False

    def _workspace_error(self) -> str | None:
        if self._revoked:
            return self._revoked
        if not self._source_current():
            return "The active data source changed; send a fresh request."
        if self.dbt_home:
            if not self.session.dbt_enabled or self.session.dbt_project_dir != self.dbt_home:
                return "The dbt workspace or project home changed; send a fresh request."
        return None

    def replacement_guard(self, proposal: AIProposal | None) -> str | None:
        if proposal is None:
            return None
        if err := self._workspace_error():
            return err
        if proposal.function is not None and proposal.original_name:
            current_fns = self.session.functions_for(self.source_id) if hasattr(self.session, "functions_for") else {}
            if current_fns.get(proposal.original_name) != self._function_baselines.get(proposal.original_name):
                return f"Saved function {proposal.original_name!r} changed since the request started; send a fresh request."
        return None

    def publication_draft(self, draft: DbtDraft) -> DbtDraft:
        if draft.path in self._published:
            return replace(draft, before=self._published[draft.path])
        return draft

    def record_publication(self, path: str, written: DbtFile) -> None:
        self._published[path] = written

    def validate_selection(self, original: AIProposal, selected: AIProposal) -> str | None:
        if err := self.replacement_guard(selected):
            return err
        if selected.kind == "dbt" and selected.dbt_drafts:
            for draft in selected.dbt_drafts:
                try:
                    _validate_file_content(
                        draft.path,
                        draft.text,
                        self.source.dialect,
                        before_text=draft.before.text if draft.before.revision else None,
                    )
                except DbtError as exc:
                    return str(exc)
        return None

    def validate_replacement(self, proposal: AIProposal, *, draft_only: bool = False) -> str | None:
        if err := self.replacement_guard(proposal):
            return err
        if proposal.function is not None:
            fn = proposal.function
            existing = self.session.functions_for(self.source_id)
            try:
                validate_function(fn, existing, dialect=self.source.dialect)
            except SqlError as exc:
                return str(exc)
            if self.parameters is None and fn.name.casefold() in {k.casefold() for k in existing}:
                if fn.name not in existing:
                    return f"Function {fn.name!r} collides case-insensitively with an existing saved function."
            return None
        if proposal.kind == "queries":
            if not proposal.queries:
                return "No query pages were staged."
            for q in proposal.queries:
                if not q.body.strip():
                    return f"Staged query {q.title!r} is empty."
                if not draft_only:
                    try:
                        parse_sql(q.body, dialect=self.source.dialect)
                    except SqlError as exc:
                        return f"{q.title}: {exc}"
            return None
        if proposal.kind == "document":
            if not proposal.body.strip():
                return "Proposed SQL is empty."
            if not draft_only:
                try:
                    if self.dbt_home:
                        validate_dbt_sql(proposal.body, self.source.dialect)
                    else:
                        parse_sql(proposal.body, dialect=self.source.dialect)
                except (SqlError, DbtJinjaError, DbtError) as exc:
                    return str(exc)
            return None
        if proposal.kind == "dbt":
            if not self.dbt_home:
                return "Enable dbt and configure a project home before applying dbt edits."
            if proposal.dbt_move is not None:
                return None
            if proposal.dbt_document is not None:
                try:
                    validate_dbt_sql(proposal.dbt_document, self.source.dialect)
                except (DbtJinjaError, DbtError) as exc:
                    return str(exc)
            try:
                project = DbtFiles(self.dbt_home)
                ignored = DbtIgnore(project)
                reader: DraftReader
                if self._review_files is not None:
                    reader, _ = self._review_files()
                elif self._read_file is not None:
                    reader = self._read_file
                else:
                    reader = lambda proj, rel: proj.read(rel, missing=True)
                for draft in proposal.dbt_drafts:
                    if ignored.match_file(draft.path):
                        return f"{draft.path} is excluded by .dbtignore."
                    expected = self._published.get(draft.path, draft.before)
                    _validate_file_content(
                        draft.path,
                        draft.text,
                        self.source.dialect,
                        before_text=expected.text if expected.revision else None,
                    )
                    live = reader(project, draft.path)
                    disk = project.read(draft.path, missing=True)
                    if expected.revision:
                        if live != expected or disk.revision != expected.revision:
                            return f"{draft.path} changed since the request started; request a fresh edit."
                    else:
                        if disk.revision or live.text:
                            return f"Destination {draft.path} already exists; refusing to overwrite."
            except (DbtError, OSError) as exc:
                return str(exc) if isinstance(exc, DbtError) else "Cannot revalidate dbt project files."
            return None
        return None


def overlay_to_proposal(
    overlay: WorkspaceOverlay,
    *,
    dbt_home: str = "",
    function_mode: bool = False,
    original_function_name: str | None = None,
) -> AIProposal | None:
    """Convert staged host-overlay artifacts into an immutable IDE AIProposal."""
    fn_draft = overlay.staged_function_save or overlay.staged_function
    if fn_draft is not None:
        fn_def = FnDef(
            name=fn_draft.name,
            params=fn_draft.params,
            body=fn_draft.body,
            doc=fn_draft.description,
            param_types=fn_draft.param_types,
        )
        return AIProposal(
            body=fn_draft.body,
            function=fn_def,
            arguments=fn_draft.arguments,
            original_name=original_function_name or None,
        )

    if overlay.staged_queries and not overlay.staged_files and overlay.staged_sql is None:
        queries = tuple(
            AIQuery(title=q.title or f"Query {i + 1}", body=q.sql)
            for i, q in enumerate(overlay.staged_queries)
        )
        return AIProposal(
            body=queries[0].body,
            queries=queries,
        )

    if overlay.staged_files:
        # Check for pure single physical file move (1 deleted + 1 created with moved_from == deleted.path)
        files = list(overlay.staged_files.values())
        if (
            dbt_home
            and len(files) == 2
            and overlay.staged_sql is None
            and not overlay.staged_queries
            and sum(1 for f in files if f.deleted) == 1
            and sum(1 for f in files if f.moved_from) == 1
        ):
            deleted = next(f for f in files if f.deleted)
            created = next(f for f in files if f.moved_from)
            if created.moved_from == deleted.path and created.after_text == deleted.before_text:
                try:
                    move = plan_file_move(DbtFiles(dbt_home), deleted.path, created.path)
                    return AIProposal(body="", dbt_move=move)
                except DbtError:
                    pass

        drafts = overlay.to_dbt_drafts()
        if drafts or overlay.staged_sql is not None:
            return AIProposal(
                body=overlay.staged_sql or "",
                dbt_document=overlay.staged_sql,
                dbt_drafts=drafts,
            )

    if overlay.staged_sql is not None:
        if dbt_home and not function_mode:
            return AIProposal(
                body=overlay.staged_sql,
                dbt_document=overlay.staged_sql,
            )
        return AIProposal(
            body=overlay.staged_sql,
        )

    return None
