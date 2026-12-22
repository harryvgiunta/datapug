"""Project-wide text/regex search and reviewed cross-file replacement with revision/conflict guards."""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
import re

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_edits import DbtDraft, save_dbt_drafts
from datapug_dbt.dbt_files import DbtFile, DbtFiles
from datapug.git import file_diff
from datapug_dbt.dbt_ignore import DbtIgnore

_MAX_FILES = 2_000
_MAX_MATCHES = 5_000
_MAX_SCAN_BYTES = 16 * 1024 * 1024
_NEWLINE = re.compile(r"\r\n?|\n")


@dataclass(frozen=True, slots=True)
class SearchMatch:
    path: str
    line: int  # 1-based
    column: int  # 1-based
    start: int
    end: int
    line_text: str
    matched_text: str


@dataclass(frozen=True, slots=True)
class FileSearchResult:
    path: str
    before: DbtFile
    matches: tuple[SearchMatch, ...]
    proposed_text: str | None = None
    dirty: bool = False
    locked: bool = False
    lock_reason: str = ""

    @property
    def can_replace(self) -> bool:
        return self.proposed_text is not None and not self.dirty and not self.locked

    def unified_diff(self) -> str:
        if self.proposed_text is None:
            return ""
        return file_diff(self.before.text, self.proposed_text, f"before/{self.path}", f"after/{self.path}")


@dataclass(frozen=True, slots=True)
class ProjectSearchPlan:
    root: Path
    query: str
    replacement: str | None
    regex: bool
    case_sensitive: bool
    include_glob: str
    files: tuple[FileSearchResult, ...]
    total_matches: int
    truncated: bool = False

    @property
    def replaceable_files(self) -> tuple[FileSearchResult, ...]:
        return tuple(entry for entry in self.files if entry.can_replace)

    @property
    def blocked_files(self) -> tuple[FileSearchResult, ...]:
        return tuple(entry for entry in self.files if entry.proposed_text is not None and not entry.can_replace)


def compile_search_pattern(query: str, *, regex: bool = False, case_sensitive: bool = True) -> re.Pattern[str]:
    if not query:
        raise DbtError("Enter text or a regular expression to search.")
    flags = 0 if case_sensitive else re.IGNORECASE
    if not regex:
        return re.compile(re.escape(query), flags)
    try:
        return re.compile(query, flags)
    except re.error as exc:
        raise DbtError(f"Invalid regular expression: {exc}") from None


def _line_index(text: str) -> tuple[list[int], list[str]]:
    starts = [0]
    for match in _NEWLINE.finditer(text):
        starts.append(match.end())
    lines = text.splitlines()
    return starts, lines


def _compile_glob_parts(pattern: str) -> tuple[str, ...]:
    clean = pattern.strip()
    if not clean:
        return ()
    return tuple(p.strip() for p in clean.split(",") if p.strip())


def _match_glob(path: str, parts: tuple[str, ...]) -> bool:
    if not parts:
        return True
    name = Path(path).name
    return any(fnmatch(path, glob) or fnmatch(name, glob) for glob in parts)


def search_project(
    home: str | Path,
    query: str,
    *,
    replacement: str | None = None,
    regex: bool = False,
    case_sensitive: bool = True,
    include_glob: str = "",
    drafts: Mapping[str, str] | None = None,
    dirty_paths: Collection[str] = (),
    locked_paths: Mapping[str, str] | None = None,
) -> ProjectSearchPlan:
    """Search non-ignored editable project files (including companion files) with optional replace preview."""
    pattern = compile_search_pattern(query, regex=regex, case_sensitive=case_sensitive)
    project = DbtFiles(home)
    ignored = DbtIgnore(project)
    dirty_set = set(dirty_paths)
    locks = locked_paths or {}
    draft_map = drafts or {}

    results: list[FileSearchResult] = []
    total_matches = 0
    total_bytes = 0
    scanned = 0
    truncated = False

    glob_parts = _compile_glob_parts(include_glob)
    need_revision = replacement is not None
    for relative in project.paths(ignore_directory=ignored.git_ignored):
        if ignored.match_file(relative) or not _match_glob(relative, glob_parts):
            continue
        scanned += 1
        if scanned > _MAX_FILES:
            truncated = True
            break
        is_dirty = relative in dirty_set
        if is_dirty and relative in draft_map and not need_revision:
            disk = DbtFile(draft_map[relative], "")
            search_text = disk.text
        else:
            try:
                disk = project.read(relative, compute_revision=need_revision)
            except DbtError:
                continue
            search_text = draft_map[relative] if (is_dirty and relative in draft_map) else disk.text
        total_bytes += len(search_text.encode("utf-8", errors="ignore"))
        if total_bytes > _MAX_SCAN_BYTES:
            truncated = True
            break

        matches_found: list[SearchMatch] = []
        starts: list[int] | None = None
        lines: list[str] | None = None
        for hit in pattern.finditer(search_text):
            if starts is None or lines is None:
                starts, lines = _line_index(search_text)
            idx = bisect_right(starts, hit.start()) - 1
            line_no = idx + 1
            col_no = hit.start() - starts[idx] + 1
            preview_line = lines[idx] if 0 <= idx < len(lines) else ""
            if len(preview_line) > 200:
                preview_line = preview_line[:199] + "…"
            matches_found.append(SearchMatch(
                path=relative,
                line=line_no,
                column=col_no,
                start=hit.start(),
                end=hit.end(),
                line_text=preview_line,
                matched_text=hit.group(0),
            ))
            total_matches += 1
            if total_matches >= _MAX_MATCHES:
                truncated = True
                break
        if not matches_found:
            if truncated:
                break
            continue

        proposed_text: str | None = None
        if replacement is not None:
            try:
                if regex:
                    candidate = pattern.sub(replacement, search_text)
                else:
                    candidate = pattern.sub(lambda _m: replacement, search_text)
            except re.error as exc:
                raise DbtError(f"Invalid regular expression replacement: {exc}") from None
            if candidate != search_text:
                proposed_text = candidate

        lock_reason = locks.get(relative, "")
        results.append(FileSearchResult(
            path=relative,
            before=disk,
            matches=tuple(matches_found),
            proposed_text=proposed_text,
            dirty=is_dirty,
            locked=bool(lock_reason),
            lock_reason=lock_reason,
        ))
        if truncated:
            break

    return ProjectSearchPlan(
        root=project.root,
        query=query,
        replacement=replacement,
        regex=regex,
        case_sensitive=case_sensitive,
        include_glob=include_glob.strip(),
        files=tuple(results),
        total_matches=total_matches,
        truncated=truncated,
    )


def apply_project_replace(
    plan: ProjectSearchPlan,
    selected_paths: Iterable[str] | None = None,
    *,
    dirty_paths: Collection[str] = (),
    locked_paths: Mapping[str, str] | Collection[str] = (),
) -> dict[str, DbtFile]:
    """Apply reviewed cross-file replacements using optimistic SHA-256 revision & conflict checks."""
    if plan.replacement is None:
        raise DbtError("Preview replacements before applying.")
    selected = set(selected_paths) if selected_paths is not None else None
    dirty_set = set(dirty_paths)
    locked_set = set(locked_paths.keys()) if isinstance(locked_paths, Mapping) else set(locked_paths)

    drafts: list[DbtDraft] = []
    dirty_conflicts: list[str] = []
    locked_conflicts: list[str] = []

    for entry in plan.files:
        if selected is not None and entry.path not in selected:
            continue
        if entry.proposed_text is None:
            continue
        if entry.dirty or entry.path in dirty_set:
            dirty_conflicts.append(entry.path)
            continue
        if entry.locked or entry.path in locked_set:
            locked_conflicts.append(entry.path)
            continue
        drafts.append(DbtDraft(entry.path, entry.before, entry.proposed_text))

    if dirty_conflicts:
        listed = ", ".join(dirty_conflicts[:5]) + ("…" if len(dirty_conflicts) > 5 else "")
        raise DbtError(f"Save or reload dirty open draft(s) before cross-file replace: {listed}")
    if locked_conflicts:
        listed = ", ".join(locked_conflicts[:5]) + ("…" if len(locked_conflicts) > 5 else "")
        raise DbtError(f"Unlock AI Review or exit Branch Compare before cross-file replace: {listed}")
    if not drafts:
        raise DbtError("No eligible files selected to replace.")

    project = DbtFiles(plan.root)
    return save_dbt_drafts(project, tuple(drafts))
