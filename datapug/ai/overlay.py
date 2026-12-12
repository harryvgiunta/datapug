"""Confined host-side virtual overlay and verified pre-write publication journal.

Tier 1 (Confined overlay) gives OMP full multi-file read/search/edit/create
capabilities over authorized dbt project files and virtual SQL/function drafts
with ZERO shell execution, ZERO Docker dependency, and ZERO host disk writes
before explicit Apply. PublicationJournal ensures Apply never writes host files
without verified rollback recoverability, even when Git is absent.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
from uuid import uuid4

from datapug.dbt import DbtError
from datapug.dbt_edits import DbtDraft
from datapug.dbt_files import DbtFile, DbtFiles, file_revision
from datapug.dbt_ignore import DbtIgnore
from datapug.line_patch import LinePatch, editor_replacement

MAX_OVERLAY_FILE_BYTES = 10 * 1024 * 1024
MAX_READ_CHARS = 1_000_000
MAX_LIST_FILES = 10_000
MAX_SEARCH_MATCHES = 2_000
_FORBIDDEN_DIRS = frozenset({
    ".git", ".venv", "venv", "target", "logs", "dbt_packages", "dbt_modules",
    "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".omp",
    ".claude", ".codex", ".agents", ".datapug",
})
_FORBIDDEN_FILES = frozenset({
    "profiles.yml", "profiles.yaml", ".env", ".envrc", "id_rsa", "id_ed25519",
    "id_ecdsa", ".npmrc", ".netrc", ".pypirc",
})
_FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx")
_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


class OverlayError(ValueError):
    """Safe, model/user-visible confinement or revision error."""


@dataclass(frozen=True)
class StagedFile:
    path: str
    before_text: str
    before_revision: str  # "" means newly created file
    after_text: str
    deleted: bool = False
    moved_from: str = ""
    before_bom: bool = False

    @property
    def is_new(self) -> bool:
        return not self.before_revision and not self.deleted

    def to_dbt_draft(self) -> DbtDraft:
        text = editor_replacement(self.before_text, self.after_text) if self.before_revision else self.after_text
        return DbtDraft(
            path=self.path,
            before=DbtFile(self.before_text, self.before_revision, self.before_bom),
            text=text,
            new_model=self.is_new and self.path.lower().endswith(".sql") and self.path.startswith("models/"),
        )

    def line_patch(self) -> LinePatch:
        target = "" if self.deleted else editor_replacement(self.before_text, self.after_text)
        return LinePatch.between(self.before_text, target)


@dataclass(frozen=True)
class StagedQuery:
    title: str
    sql: str
    page_id: str = ""
    description: str = ""


@dataclass(frozen=True)
class StagedFunctionDraft:
    name: str
    params: tuple[str, ...]
    param_types: tuple[str, ...]
    body: str
    description: str = ""
    arguments: str = ""
    save_requested: bool = False


def _is_forbidden_path(rel_path: str) -> str | None:
    parts = rel_path.split("/")
    for part in parts[:-1]:
        if part.lower() in _FORBIDDEN_DIRS:
            return f"Directory '{part}' is excluded from agent access."
    leaf = parts[-1].lower()
    if leaf in _FORBIDDEN_DIRS:
        return f"Path '{parts[-1]}' is excluded from agent access."
    if leaf in _FORBIDDEN_FILES or leaf.startswith(".env.") or leaf.endswith(_FORBIDDEN_SUFFIXES):
        return f"File '{parts[-1]}' is excluded for credential/secret safety."
    return None


def normalize_overlay_path(raw: str) -> str:
    if not isinstance(raw, str):
        raise OverlayError("Path must be a string.")
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        raise OverlayError("Invalid empty or NUL path.")
    if _URI_SCHEME_RE.match(cleaned):
        raise OverlayError("Internal or external URI schemes are not permitted as file paths.")
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        raise OverlayError("Absolute paths are not permitted; use a project-relative path.")
    parts = [p for p in cleaned.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise OverlayError("Path traversal ('..') outside the authorized workspace is not permitted.")
    rel = "/".join(parts)
    if reason := _is_forbidden_path(rel):
        raise OverlayError(reason)
    return rel


class WorkspaceOverlay:
    """Confined in-memory + checkpointed staging overlay over project & virtual drafts."""

    def __init__(
        self,
        *,
        project_root: Path | None = None,
        dbt_enabled: bool = False,
        live_drafts: dict[str, str] | None = None,
        current_sql: str = "",
        current_page_id: str = "",
        current_function: dict[str, Any] | None = None,
        additional_roots: tuple[Path, ...] = (),
        allow_raw_csv: bool = False,
        checkpoint_path: Path | None = None,
    ) -> None:
        self.project_root = project_root.expanduser().resolve() if project_root is not None else None
        self.dbt_enabled = bool(dbt_enabled and self.project_root is not None and self.project_root.is_dir())
        self.live_drafts: dict[str, str] = {}
        for k, v in (live_drafts or {}).items():
            try:
                self.live_drafts[normalize_overlay_path(k)] = v
            except OverlayError:
                continue
        self.current_sql = current_sql
        self.current_page_id = current_page_id
        self.current_function = dict(current_function) if current_function is not None else None
        self.additional_roots = tuple(p.expanduser().resolve() for p in additional_roots)
        self.allow_raw_csv = allow_raw_csv
        self.checkpoint_path = checkpoint_path
        self.checkpoint_review: dict[str, Any] | None = None
        self.staged_files: dict[str, StagedFile] = {}
        self.staged_sql: str | None = None
        self.staged_queries: list[StagedQuery] = []
        self.staged_function: StagedFunctionDraft | None = None
        self.staged_function_save: StagedFunctionDraft | None = None
        self._dbt_files: DbtFiles | None = None
        self._dbt_ignore: DbtIgnore | None = None
        if self.dbt_enabled and self.project_root is not None:
            try:
                self._dbt_files = DbtFiles(self.project_root)
                self._dbt_ignore = DbtIgnore(self._dbt_files)
            except DbtError:
                self._dbt_files = None
                self._dbt_ignore = None

    def _require_project(self) -> Path:
        if not self.dbt_enabled or self.project_root is None:
            raise OverlayError("No enabled dbt project workspace is linked; project file tools are unavailable.")
        return self.project_root

    def _resolve_confined(self, raw_path: str, *, allow_missing: bool = False) -> tuple[str, Path]:
        root = self._require_project()
        rel = normalize_overlay_path(raw_path)
        if self._dbt_ignore is not None and self._dbt_ignore.match_file(rel):
            raise OverlayError(f"Path '{rel}' is excluded by .dbtignore.")
        # Check every existing ancestor and target for symlinks escaping project_root.
        cur = root
        parts = rel.split("/")
        for idx, part in enumerate(parts):
            cur = cur / part
            if cur.is_symlink():
                try:
                    resolved = cur.resolve(strict=True)
                except OSError:
                    raise OverlayError(f"Broken or unreadable symlink at '{rel}'.") from None
                if not resolved.is_relative_to(root):
                    raise OverlayError(f"Symlink at '{rel}' escapes the authorized workspace.")
            elif not cur.exists():
                if not allow_missing and idx < len(parts) - 1:
                    break
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root):
            raise OverlayError(f"Path '{rel}' escapes the authorized workspace.")
        return rel, candidate

    def _disk_baseline(self, rel: str, path: Path) -> tuple[str, str, bool]:
        """Return (text, revision, bom) for disk or live unsaved draft."""
        if rel in self.live_drafts:
            # Disk revision stays authoritative for optimistic concurrency if file exists.
            disk_rev = ""
            disk_bom = False
            if path.is_file():
                try:
                    raw = path.read_bytes()
                    disk_bom = raw.startswith(b"\xef\xbb\xbf")
                    disk_text = raw.decode("utf-8-sig")
                    disk_rev = file_revision(disk_text)
                except (OSError, UnicodeDecodeError):
                    disk_rev = ""
            return self.live_drafts[rel], disk_rev, disk_bom
        if not path.exists():
            return "", "", False
        if not path.is_file():
            raise OverlayError(f"'{rel}' is not a regular file.")
        size = path.stat().st_size
        if size > MAX_OVERLAY_FILE_BYTES:
            raise OverlayError(f"'{rel}' exceeds the {MAX_OVERLAY_FILE_BYTES // 1024} KiB file limit.")
        raw = path.read_bytes()
        if b"\x00" in raw[:8192]:
            raise OverlayError(f"'{rel}' appears to be a binary file.")
        bom = raw.startswith(b"\xef\xbb\xbf")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise OverlayError(f"'{rel}' is not valid UTF-8 text.") from None
        return text, file_revision(text), bom

    def _current_text(self, rel: str, path: Path) -> tuple[str, bool]:
        """Return (text, exists) respecting staged > live_drafts > disk."""
        if rel in self.staged_files:
            staged = self.staged_files[rel]
            if staged.deleted:
                return "", False
            return staged.after_text, True
        if rel in self.live_drafts:
            return self.live_drafts[rel], True
        if path.is_file():
            text, _, _ = self._disk_baseline(rel, path)
            return text, True
        return "", False

    def list_files(self, prefix: str = "", *, limit: int = 200) -> list[str]:
        root = self._require_project()
        limit = max(1, min(int(limit), MAX_LIST_FILES))
        norm_prefix = normalize_overlay_path(prefix) if prefix.strip() else ""
        found: set[str] = set()
        for dirpath, dirnames, filenames in os.walk(root):
            cur = Path(dirpath)
            rel_dir = cur.relative_to(root).as_posix()
            # Prune forbidden and symlinked external dirs
            pruned: list[str] = []
            for d in sorted(dirnames):
                if d.lower() in _FORBIDDEN_DIRS:
                    continue
                child = cur / d
                if child.is_symlink():
                    try:
                        if not child.resolve(strict=True).is_relative_to(root):
                            continue
                    except OSError:
                        continue
                rel_child = f"{rel_dir}/{d}" if rel_dir != "." else d
                if self._dbt_ignore is not None and self._dbt_ignore.match_directory(rel_child):
                    continue
                pruned.append(d)
            dirnames[:] = pruned
            for fname in sorted(filenames):
                rel = f"{rel_dir}/{fname}" if rel_dir != "." else fname
                if _is_forbidden_path(rel):
                    continue
                if self._dbt_ignore is not None and self._dbt_ignore.match_file(rel):
                    continue
                if norm_prefix and not (rel == norm_prefix or rel.startswith(norm_prefix + "/")):
                    continue
                found.add(rel)
                if len(found) >= MAX_LIST_FILES * 2:
                    break
        for rel in self.live_drafts:
            if not norm_prefix or rel == norm_prefix or rel.startswith(norm_prefix + "/"):
                found.add(rel)
        for rel, sf in self.staged_files.items():
            if sf.deleted:
                found.discard(rel)
            elif not norm_prefix or rel == norm_prefix or rel.startswith(norm_prefix + "/"):
                found.add(rel)
        return sorted(found)[:limit]

    def read_file(self, raw_path: str, *, offset: int = 0, limit: int = 32_000) -> dict[str, Any]:
        rel, path = self._resolve_confined(raw_path, allow_missing=True)
        text, exists = self._current_text(rel, path)
        if not exists:
            raise OverlayError(f"File not found: '{rel}'.")
        if rel.lower().endswith(".csv") and not self.allow_raw_csv:
            lines = text.splitlines()
            header = lines[0] if lines else ""
            notice = (
                f"{header}\n"
                f"[DataPug: CSV raw data rows ({max(0, len(lines) - 1)} rows) withheld; "
                "header only unless raw fixture/data access is explicitly granted.]"
            )
            return {
                "path": rel,
                "content": notice,
                "offset": 0,
                "next_offset": None,
                "total_chars": len(notice),
                "header_only": True,
                "source": "staged" if rel in self.staged_files else ("draft" if rel in self.live_drafts else "disk"),
            }
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), MAX_READ_CHARS))
        chunk = text[offset : offset + limit]
        next_offset = offset + len(chunk) if offset + len(chunk) < len(text) else None
        return {
            "path": rel,
            "content": chunk,
            "offset": offset,
            "next_offset": next_offset,
            "total_chars": len(text),
            "source": "staged" if rel in self.staged_files else ("draft" if rel in self.live_drafts else "disk"),
        }

    def search_files(
        self, query: str, *, regex: bool = False, glob: str = "", max_matches: int = 50
    ) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query:
            raise OverlayError("Search query must be nonempty.")
        max_matches = max(1, min(int(max_matches), MAX_SEARCH_MATCHES))
        pattern = None
        if regex:
            try:
                pattern = re.compile(query)
            except re.error as exc:
                raise OverlayError(f"Invalid regex pattern: {exc}") from None
        matches: list[dict[str, Any]] = []
        for rel in self.list_files(limit=MAX_LIST_FILES):
            if glob and not fnmatch.fnmatch(rel, glob):
                continue
            if rel.lower().endswith(".csv") and not self.allow_raw_csv:
                continue
            try:
                _, path = self._resolve_confined(rel, allow_missing=True)
                text, exists = self._current_text(rel, path)
            except OverlayError:
                continue
            if not exists:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                hit = bool(pattern.search(line)) if pattern is not None else (query in line)
                if hit:
                    matches.append({"path": rel, "line": lineno, "text": line[:300]})
                    if len(matches) >= max_matches:
                        return matches
        return matches

    def write_file(self, raw_path: str, content: str, *, create_only: bool = False) -> StagedFile:
        rel, path = self._resolve_confined(raw_path, allow_missing=True)
        if not isinstance(content, str) or "\x00" in content:
            raise OverlayError("File content must be valid text without NUL bytes.")
        if len(content.encode("utf-8")) > MAX_OVERLAY_FILE_BYTES:
            raise OverlayError(f"File '{rel}' exceeds the {MAX_OVERLAY_FILE_BYTES // 1024} KiB limit.")
        _, currently_exists = self._current_text(rel, path)
        if create_only and currently_exists:
            raise OverlayError(f"Destination '{rel}' already exists; refusing to overwrite.")
        existing_staged = self.staged_files.get(rel)
        if existing_staged is not None:
            before_text = existing_staged.before_text
            before_rev = existing_staged.before_revision
            before_bom = existing_staged.before_bom
            moved_from = existing_staged.moved_from
        else:
            before_text, before_rev, before_bom = self._disk_baseline(rel, path)
            moved_from = ""
        staged = StagedFile(
            path=rel,
            before_text=before_text,
            before_revision=before_rev,
            after_text=content,
            deleted=False,
            moved_from=moved_from,
            before_bom=before_bom,
        )
        if staged.before_revision and staged.after_text == staged.before_text and not staged.moved_from:
            self.staged_files.pop(rel, None)
        else:
            self.staged_files[rel] = staged
        self.save_checkpoint()
        return staged

    def edit_file(self, raw_path: str, old_text: str, new_text: str) -> StagedFile:
        rel, path = self._resolve_confined(raw_path, allow_missing=True)
        if not old_text:
            raise OverlayError("old_text must be nonempty.")
        current, exists = self._current_text(rel, path)
        if not exists:
            raise OverlayError(f"Cannot edit missing file '{rel}'.")
        count = current.count(old_text)
        if count == 0:
            raise OverlayError(f"old_text was not found in '{rel}'. Read the latest file text and retry.")
        if count > 1:
            raise OverlayError(f"old_text matched {count} places in '{rel}'; include more surrounding context.")
        updated = current.replace(old_text, new_text, 1)
        return self.write_file(rel, updated, create_only=False)

    def delete_file(self, raw_path: str) -> StagedFile:
        rel, path = self._resolve_confined(raw_path, allow_missing=True)
        _, exists = self._current_text(rel, path)
        if not exists:
            raise OverlayError(f"File '{rel}' does not exist.")
        existing_staged = self.staged_files.get(rel)
        if existing_staged is not None and not existing_staged.before_revision:
            # Created in this overlay only: just drop it.
            self.staged_files.pop(rel, None)
            self.save_checkpoint()
            return existing_staged
        before_text, before_rev, before_bom = (
            (existing_staged.before_text, existing_staged.before_revision, existing_staged.before_bom)
            if existing_staged is not None
            else self._disk_baseline(rel, path)
        )
        staged = StagedFile(
            path=rel,
            before_text=before_text,
            before_revision=before_rev,
            after_text="",
            deleted=True,
            before_bom=before_bom,
        )
        self.staged_files[rel] = staged
        self.save_checkpoint()
        return staged

    def move_file(self, raw_src: str, raw_dst: str) -> tuple[StagedFile, StagedFile]:
        src_rel, src_path = self._resolve_confined(raw_src, allow_missing=True)
        dst_rel, dst_path = self._resolve_confined(raw_dst, allow_missing=True)
        if src_rel.casefold() == dst_rel.casefold():
            raise OverlayError("Source and destination paths are the same.")
        src_text, src_exists = self._current_text(src_rel, src_path)
        if not src_exists:
            raise OverlayError(f"Source file '{src_rel}' does not exist.")
        _, dst_exists = self._current_text(dst_rel, dst_path)
        if dst_exists:
            raise OverlayError(f"Destination '{dst_rel}' already exists; refusing to overwrite.")
        deleted = self.delete_file(src_rel)
        created = self.write_file(dst_rel, src_text, create_only=True)
        created = StagedFile(
            path=created.path,
            before_text=created.before_text,
            before_revision=created.before_revision,
            after_text=created.after_text,
            deleted=False,
            moved_from=src_rel,
            before_bom=created.before_bom,
        )
        self.staged_files[dst_rel] = created
        self.save_checkpoint()
        return deleted, created

    def stage_sql_page(self, sql: str, *, title: str = "", page_id: str = "", description: str = "") -> StagedQuery:
        if not isinstance(sql, str) or not sql.strip():
            raise OverlayError("SQL text must be nonempty.")
        if len(sql) > MAX_OVERLAY_FILE_BYTES:
            raise OverlayError("SQL draft exceeded size limit.")
        item = StagedQuery(title=title.strip()[:120], sql=sql, page_id=page_id or self.current_page_id, description=description[:2000])
        if title.strip():
            # Replace matching title or append for multi-page batch
            for i, existing in enumerate(self.staged_queries):
                if existing.title.casefold() == item.title.casefold():
                    self.staged_queries[i] = item
                    break
            else:
                self.staged_queries.append(item)
        else:
            self.staged_sql = sql
        self.save_checkpoint()
        return item

    def stage_function_draft(
        self,
        *,
        name: str,
        params: list[str],
        param_types: list[str],
        body: str,
        description: str = "",
        arguments: str = "",
        save_requested: bool = False,
    ) -> StagedFunctionDraft:
        draft = StagedFunctionDraft(
            name=name.strip(),
            params=tuple(params),
            param_types=tuple(param_types),
            body=body,
            description=description,
            arguments=arguments,
            save_requested=save_requested,
        )
        if save_requested:
            self.staged_function_save = draft
        else:
            self.staged_function = draft
        self.save_checkpoint()
        return draft

    def staged_paths(self) -> tuple[str, ...]:
        return tuple(sorted(self.staged_files.keys()))

    def remove_staged(self, path: str) -> None:
        self.staged_files.pop(path, None)
        self.save_checkpoint()

    def has_changes(self) -> bool:
        return bool(
            self.staged_files
            or self.staged_sql is not None
            or self.staged_queries
            or self.staged_function is not None
            or self.staged_function_save is not None
        )

    def to_dbt_drafts(self) -> tuple[DbtDraft, ...]:
        return tuple(sf.to_dbt_draft() for sf in self.staged_files.values() if not sf.deleted)

    def line_patches(self) -> dict[str | None, LinePatch]:
        patches: dict[str | None, LinePatch] = {}
        if self.staged_sql is not None:
            patch = LinePatch.between(self.current_sql, editor_replacement(self.current_sql, self.staged_sql))
            if patch.hunks:
                patches[None] = patch
        for path, sf in sorted(self.staged_files.items()):
            patch = sf.line_patch()
            if patch.hunks:
                patches[path] = patch
        return patches

    def sync_to_directory(self, staging_root: Path) -> list[str]:
        """Materialize authorized project files + overlay into an isolated sandbox directory."""
        root = self._require_project()
        staging_root.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        for rel in self.list_files(limit=MAX_LIST_FILES):
            if rel.lower().endswith(".csv") and not self.allow_raw_csv:
                continue  # Never expose unapproved raw CSV seed rows in sandbox
            _, src = self._resolve_confined(rel, allow_missing=True)
            text, exists = self._current_text(rel, src)
            if not exists:
                continue
            dst = staging_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(text, encoding="utf-8")
            written.append(rel)
        return written

    def ingest_from_directory(self, staging_root: Path, baseline_files: set[str]) -> list[str]:
        """Pull modified/created files from a sandbox staging directory back into this overlay."""
        root = self._require_project()
        changed: list[str] = []
        seen: set[str] = set()
        for dirpath, dirnames, filenames in os.walk(staging_root):
            cur = Path(dirpath)
            rel_dir = cur.relative_to(staging_root).as_posix()
            dirnames[:] = [d for d in sorted(dirnames) if d.lower() not in _FORBIDDEN_DIRS]
            for fname in sorted(filenames):
                rel = f"{rel_dir}/{fname}" if rel_dir != "." else fname
                try:
                    norm = normalize_overlay_path(rel)
                except OverlayError:
                    continue
                if self._dbt_ignore is not None and self._dbt_ignore.match_file(norm):
                    continue
                seen.add(norm)
                fpath = cur / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                try:
                    raw = fpath.read_bytes()
                    if len(raw) > MAX_OVERLAY_FILE_BYTES or b"\x00" in raw[:8192]:
                        continue
                    new_text = raw.decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                _, host_path = self._resolve_confined(norm, allow_missing=True)
                old_text, exists = self._current_text(norm, host_path)
                if not exists or new_text != old_text:
                    self.write_file(norm, new_text)
                    changed.append(norm)
        for rel in sorted(baseline_files - seen):
            try:
                _, host_path = self._resolve_confined(rel, allow_missing=True)
                _, exists = self._current_text(rel, host_path)
                if exists:
                    self.delete_file(rel)
                    changed.append(rel)
            except OverlayError:
                continue
        return changed

    def save_checkpoint(self, *, review: dict[str, Any] | None = None) -> str:
        """Only a finalized, credential-checked review gets a durable chat reference."""
        if self.checkpoint_path is None:
            return ""
        payload: dict[str, Any] = {
            "version": 1,
            "project_root": str(self.project_root) if self.project_root else "",
            "staged_files": [vars(sf) for sf in self.staged_files.values()],
            "staged_sql": self.staged_sql,
            "staged_queries": [vars(q) for q in self.staged_queries],
        }
        if review is not None:
            payload["review"] = review
            if fn := self.staged_function_save or self.staged_function:
                payload["staged_function"] = vars(fn)
        try:
            self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            with tempfile.NamedTemporaryFile(dir=self.checkpoint_path.parent, prefix=".ovl-", delete_on_close=False) as tmp:
                tmp.write(data)
                tmp.close()  # Windows requires a closed source for replacement.
                os.replace(tmp.name, self.checkpoint_path)
        except (OSError, UnicodeError):
            return ""
        return hashlib.sha256(data).hexdigest() if review is not None else ""

    def load_checkpoint(self, *, expected_digest: str = "") -> bool:
        """Load the whole change set or none of it; never trust saved project paths."""
        if self.checkpoint_path is None:
            return False
        try:
            raw = self.checkpoint_path.read_bytes()
            if expected_digest and hashlib.sha256(raw).hexdigest() != expected_digest:
                return False
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("version") != 1:
                return False
            if data.get("project_root") != (str(self.project_root) if self.project_root else ""):
                return False
            if not isinstance(data["staged_files"], list) or not isinstance(data["staged_queries"], list):
                return False
            files = {}
            for entry in data["staged_files"]:
                sf = StagedFile(**entry)
                rel, _ = self._resolve_confined(sf.path, allow_missing=True)
                if (rel != sf.path or rel in files or type(sf.deleted) is not bool or type(sf.before_bom) is not bool
                        or not all(isinstance(s, str) for s in (sf.before_text, sf.before_revision, sf.after_text, sf.moved_from))
                        or sf.moved_from and normalize_overlay_path(sf.moved_from) != sf.moved_from):
                    return False
                files[rel] = sf
            sql = data["staged_sql"]
            queries = [StagedQuery(**q) for q in data["staged_queries"]]
            if (sql is not None and not isinstance(sql, str)
                    or any(not isinstance(v, str) for q in queries for v in vars(q).values())):
                return False
            review = data.get("review")
            if review is not None and (
                not isinstance(review, dict) or not isinstance(review["page_id"], str)
                or type(review["run_fix"]) is not bool or type(review["accepted"]) is not bool
                or not isinstance(review["guard"], str)
            ):
                return False
            function = None
            if "staged_function" in data:
                fn = data["staged_function"]
                if (not isinstance(fn["params"], list) or not isinstance(fn["param_types"], list)
                        or not all(isinstance(v, str) for v in (
                            fn["name"], fn["body"], fn["description"], fn["arguments"], *fn["params"], *fn["param_types"],
                        ))):
                    return False
                # A draft is reviewable, never a restored approval to save a function.
                function = StagedFunctionDraft(
                    name=fn["name"], params=tuple(fn["params"]), param_types=tuple(fn["param_types"]),
                    body=fn["body"], description=fn["description"], arguments=fn["arguments"],
                )
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return False
        self.staged_files, self.staged_sql, self.staged_queries = files, sql, queries
        self.staged_function, self.staged_function_save = function, None
        self.checkpoint_review = review
        return self.has_changes()


@dataclass(frozen=True)
class RollbackReport:
    restored: tuple[str, ...]
    deleted: tuple[str, ...]
    skipped_modified: tuple[str, ...]
    errors: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not self.skipped_modified and not self.errors


class PublicationJournal:
    """Verified atomic pre-write rollback journal independent of Git availability."""

    def __init__(self, journal_path: Path, project_root: Path, record: dict[str, Any]) -> None:
        self.journal_path = journal_path
        self.project_root = project_root.expanduser().resolve()
        self.record = record

    @classmethod
    def capture(
        cls,
        project_root: Path,
        paths: list[str] | tuple[str, ...],
        *,
        journal_dir: Path,
        prompt: str = "",
    ) -> PublicationJournal:
        """Capture exact pre-write bytes atomically; raises OverlayError if unrecoverable."""
        root = project_root.expanduser().resolve()
        if not root.is_dir():
            raise OverlayError("Cannot create rollback journal: project root does not exist.")
        entries: dict[str, dict[str, Any]] = {}
        for raw in paths:
            rel = normalize_overlay_path(raw)
            fpath = (root / rel).resolve()
            if not fpath.is_relative_to(root):
                raise OverlayError(f"Cannot journal path outside workspace: {rel}")
            if fpath.is_symlink():
                raise OverlayError(f"Refusing to journal symlink target: {rel}")
            if fpath.exists():
                if not fpath.is_file():
                    raise OverlayError(f"Cannot journal non-regular file: {rel}")
                data = fpath.read_bytes()
                entries[rel] = {
                    "existed": True,
                    "before_sha256": hashlib.sha256(data).hexdigest(),
                    "before_b64": base64.b64encode(data).decode("ascii"),
                    "after_sha256": None,
                }
            else:
                entries[rel] = {
                    "existed": False,
                    "before_sha256": "",
                    "before_b64": "",
                    "after_sha256": None,
                }
        journal_id = uuid4().hex
        record: dict[str, Any] = {
            "version": 1,
            "id": journal_id,
            "created_at": time.time(),
            "project_root": str(root),
            "prompt": prompt[:500],
            "entries": entries,
        }
        try:
            journal_dir.mkdir(parents=True, exist_ok=True)
            jpath = journal_dir / f"journal-{journal_id}.json"
            encoded = json.dumps(record, ensure_ascii=False).encode("utf-8")
            fd, tmp = tempfile.mkstemp(prefix=".jrn-", suffix=".tmp", dir=str(journal_dir))
            try:
                os.write(fd, encoded)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, jpath)
            # Verify written journal is readable and matches.
            verify = json.loads(jpath.read_text(encoding="utf-8"))
            if verify.get("id") != journal_id:
                raise OverlayError("Rollback journal verification failed.")
        except (OSError, ValueError) as exc:
            raise OverlayError(
                f"Cannot create verified rollback journal; refusing unrecoverable publication ({type(exc).__name__})."
            ) from None
        return cls(jpath, root, record)

    def record_post_write(self, paths: list[str] | tuple[str, ...]) -> None:
        entries = self.record["entries"]
        for raw in paths:
            rel = normalize_overlay_path(raw)
            if rel not in entries:
                continue
            fpath = (self.project_root / rel).resolve()
            if fpath.is_file():
                entries[rel]["after_sha256"] = hashlib.sha256(fpath.read_bytes()).hexdigest()
            else:
                entries[rel]["after_sha256"] = ""
        self._persist()

    def _persist(self) -> None:
        encoded = json.dumps(self.record, ensure_ascii=False).encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".jrn-", suffix=".tmp", dir=str(self.journal_path.parent))
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.journal_path)

    def rollback(
        self, paths: list[str] | tuple[str, ...] | None = None, *, preserve_later_edits: bool = True
    ) -> RollbackReport:
        restored: list[str] = []
        deleted: list[str] = []
        skipped: list[str] = []
        errors: list[str] = []
        entries = self.record["entries"]
        targets = list(entries.keys()) if paths is None else [normalize_overlay_path(p) for p in paths]
        for rel in targets:
            entry = entries.get(rel)
            if entry is None:
                continue
            fpath = (self.project_root / rel).resolve()
            if not fpath.is_relative_to(self.project_root):
                errors.append(f"{rel}: escapes project root")
                continue
            if preserve_later_edits and entry.get("after_sha256") is not None:
                cur_sha = hashlib.sha256(fpath.read_bytes()).hexdigest() if fpath.is_file() else ""
                if cur_sha != entry["after_sha256"]:
                    skipped.append(rel)
                    continue
            try:
                if entry["existed"]:
                    raw = base64.b64decode(entry["before_b64"].encode("ascii"))
                    fpath.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp = tempfile.mkstemp(prefix=".rbk-", suffix=".tmp", dir=str(fpath.parent))
                    try:
                        os.write(fd, raw)
                    finally:
                        os.close(fd)
                    os.replace(tmp, fpath)
                    restored.append(rel)
                else:
                    if fpath.exists():
                        fpath.unlink()
                    deleted.append(rel)
            except OSError as exc:
                errors.append(f"{rel}: {exc}")
        return RollbackReport(tuple(restored), tuple(deleted), tuple(skipped), tuple(errors))

    def discard(self) -> None:
        try:
            self.journal_path.unlink(missing_ok=True)
        except OSError:
            pass
