"""Invisible always-Git shadow ledger backed purely by Git plumbing.

All snapshot, hunk accept/revert, and branch comparison operations run with an
isolated ``GIT_INDEX_FILE`` (and an isolated bare ``GIT_DIR`` for non-Git
workspaces). The user's real ``HEAD``, ``.git/index``, stash, working-tree
branch, commit history, and Git hooks are never modified or invoked.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from difflib import unified_diff
from functools import wraps
from hashlib import sha256
from importlib import resources
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
from threading import RLock, Thread, Timer
import time
from typing import Any, Literal

from datapug.dbt import DbtError
from datapug.dbt_files import _FilePublisher, _byte_revision, _rollback_files
from datapug.dbt_run import _WindowsJob
from datapug.storage import data_directory

AI_BASE_REF = "refs/ide/ai-base"
WORK_BASE_REF = "refs/ide/work-base"
_GIT_TIMEOUT = 15.0
_MAX_DIFF_BYTES = 8 * 1024 * 1024
_MAX_BLOB_BYTES = 2 * 1024 * 1024
_SHADOW_MAX_FILES = 2_000
_SHADOW_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "target", "logs", "dbt_packages",
    "dbt_modules", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
})
_SHADOW_TRACK_EXTS = frozenset({
    ".sql", ".yml", ".yaml", ".csv", ".md", ".py", ".json", ".toml", ".txt",
})
_HUNK_HEADER = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


class ShadowGitError(RuntimeError):
    """Safe, user-displayable error from the shadow Git engine."""


DiffFileStatus = Literal["added", "modified", "deleted", "renamed"]
DiffLineKind = Literal["context", "removed", "added"]


@dataclass(frozen=True, slots=True)
class DiffLine:
    kind: DiffLineKind
    text: str
    old_lineno: int | None
    new_lineno: int | None
    no_newline: bool = False


@dataclass(frozen=True, slots=True)
class DiffHunk:
    index: int
    header: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[DiffLine, ...]
    raw_patch: bytes


@dataclass(frozen=True, slots=True)
class FileDiff:
    path: str
    old_path: str
    status: DiffFileStatus
    hunks: tuple[DiffHunk, ...] = ()
    binary: bool = False
    externally_modified: bool = False

    @property
    def additions(self) -> int:
        return sum(1 for hunk in self.hunks for line in hunk.lines if line.kind == "added")

    @property
    def deletions(self) -> int:
        return sum(1 for hunk in self.hunks for line in hunk.lines if line.kind == "removed")


@dataclass(frozen=True, slots=True)
class RevertConfirmation:
    """Consent applies only to this operation, review baseline and exact disk contents."""

    workspace: Path
    base: str
    path: str | None
    hunk_index: int | None
    hunk: DiffHunk | None
    revisions: tuple[tuple[str, str], ...]
    conflicts: tuple[str, ...]


class ExternalEditConflict(ShadowGitError):
    def __init__(self, confirmation: RevertConfirmation) -> None:
        self.confirmation = confirmation
        super().__init__('AI Review files changed externally or could not be verified. '
                         'Confirm before reverting: ' + ', '.join(confirmation.conflicts))


@dataclass(frozen=True, slots=True)
class TurnMetadata:
    prompt: str = ""
    turn_id: str = ""
    timestamp: float = 0.0


@dataclass(frozen=True, slots=True)
class OrphanedReview:
    commit: str
    paths: tuple[str, ...]
    prompt: str = ""
    timestamp: float = 0.0


@dataclass(frozen=True, slots=True)
class GitInitResult:
    root: Path
    branch: str
    initial_commit: str | None = None
    created_gitignore: bool = False
    used_fallback_author: bool = False


@dataclass(frozen=True, slots=True)
class RepoStateDelta:
    repo_kind_changed: bool
    is_real_git: bool
    work_tree: Path
    git_dir: Path
    head_oid: str | None
    ai_review_active: bool = False
    externally_modified_ai_paths: tuple[str, ...] = ()
    head_changed: bool = False
    ai_review_reset: bool = False


def default_gitignore_text() -> str:
    """Load the static robust workspace .gitignore template bundled with DataPug."""
    raw = resources.files("datapug").joinpath("default_gitignore.txt").read_text(encoding="utf-8")
    return raw.replace("\r\n", "\n").replace("\r", "\n")


_DEFAULT_DBT_GITIGNORE = default_gitignore_text()


@dataclass(frozen=True, slots=True)
class RefComparison:
    base_ref: str
    target_ref: str
    three_dot: bool
    base_commit: str
    target_commit: str
    files: tuple[FileDiff, ...]
    used_two_dot_fallback: bool = False

    @property
    def label(self) -> str:
        dots = "..." if (self.three_dot and not self.used_two_dot_fallback) else ".."
        return f"{self.base_ref}{dots}{self.target_ref}"


def _is_binary_bytes(data: bytes) -> bool:
    if not data:
        return False
    return b"\x00" in data[:8192]


def _decode_utf8_text(data: bytes) -> str | None:
    if _is_binary_bytes(data):
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _unquote_git_path(raw: bytes) -> str:
    if len(raw) >= 2 and raw[:1] == b'"' and raw[-1:] == b'"':
        inner = raw[1:-1]
        out = bytearray()
        i = 0
        escapes = {
            ord("a"): 7, ord("b"): 8, ord("f"): 12, ord("n"): 10,
            ord("r"): 13, ord("t"): 9, ord("v"): 11, ord("\\"): ord("\\"), ord('"'): ord('"'),
        }
        while i < len(inner):
            ch = inner[i]
            if ch == ord("\\") and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt in escapes:
                    out.append(escapes[nxt])
                    i += 2
                    continue
                if i + 3 < len(inner) and all(ord("0") <= inner[j] <= ord("7") for j in range(i + 1, i + 4)):
                    out.append(int(inner[i + 1:i + 4], 8))
                    i += 4
                    continue
            out.append(ch)
            i += 1
        return out.decode("utf-8", errors="surrogateescape")
    return raw.decode("utf-8", errors="surrogateescape")


def _strip_prefix(path_bytes: bytes, prefix: bytes) -> bytes:
    if path_bytes.startswith(prefix):
        return path_bytes[len(prefix):]
    if path_bytes.startswith(b'"' + prefix) and path_bytes.endswith(b'"'):
        return b'"' + path_bytes[1 + len(prefix):]
    return path_bytes


def _normalize_rel_path(path: str | Path) -> str:
    raw = str(path).replace("\\", "/").strip()
    if not raw or "\x00" in raw:
        raise ShadowGitError("Invalid relative file path.")
    parts = [part for part in raw.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise ShadowGitError(f"Path escapes workspace boundary: {path!r}")
    if Path(raw).is_absolute():
        raise ShadowGitError(f"Expected workspace-relative path, got absolute path: {path!r}")
    return "/".join(parts)


def _shadow_cache_root(cache_dir: Path | None = None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir).expanduser().resolve() / "shadow-git"
    if os.environ.get("DATAPUG_DATA_DIR"):
        return data_directory().resolve() / "cache" / "shadow-git"
    return Path.home() / ".cache" / "datapug" / "shadow-git"


def _file_fingerprint(path: Path) -> dict[str, object] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    digest = _byte_revision(path)
    return {
        "exists": True,
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "sha256": digest,
    }


def _safe_read_disk_bytes(path: Path, limit: int = _MAX_BLOB_BYTES) -> bytes | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if st.st_size > limit:
        raise ShadowGitError(f"File exceeds the safe diff size limit ({limit // (1024 * 1024)} MiB).")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ShadowGitError(f"File exceeds the safe diff size limit ({limit // (1024 * 1024)} MiB).")
    return data


def _build_single_hunk_patch(header_lines: list[bytes], hunk_lines: list[bytes]) -> bytes:
    return b"".join(header_lines) + b"".join(hunk_lines)


def parse_unified_diff(raw: bytes) -> list[FileDiff]:
    """Parse ``git diff`` raw bytes into structured FileDiff and DiffHunk objects."""
    if not raw:
        return []
    lines = raw.splitlines(keepends=True)
    sections: list[list[bytes]] = []
    current: list[bytes] = []
    for line in lines:
        if line.startswith(b"diff --git "):
            if current:
                sections.append(current)
            current = [line]
        elif current:
            current.append(line)
    if current:
        sections.append(current)

    results: list[FileDiff] = []
    for sec in sections:
        diff_line = sec[0].rstrip(b"\r\n")
        old_path = ""
        new_path = ""
        status: DiffFileStatus = "modified"
        binary = False
        file_header_for_patch: list[bytes] = [sec[0]]
        minus_line: bytes | None = None
        plus_line: bytes | None = None

        hunk_starts: list[int] = []
        for idx, line in enumerate(sec[1:], start=1):
            stripped = line.rstrip(b"\r\n")
            if stripped.startswith(b"@@ "):
                hunk_starts.append(idx)
            elif not hunk_starts:
                if stripped.startswith(b"new file mode "):
                    status = "added"
                    file_header_for_patch.append(line)
                elif stripped.startswith(b"deleted file mode "):
                    status = "deleted"
                    file_header_for_patch.append(line)
                elif stripped.startswith(b"rename from "):
                    status = "renamed"
                    old_path = _unquote_git_path(stripped[len(b"rename from "):])
                    file_header_for_patch.append(line)
                elif stripped.startswith(b"rename to "):
                    status = "renamed"
                    new_path = _unquote_git_path(stripped[len(b"rename to "):])
                    file_header_for_patch.append(line)
                elif stripped.startswith(b"Binary files ") or stripped == b"GIT binary patch":
                    binary = True
                elif stripped.startswith(b"--- "):
                    minus_line = line
                    raw_old = stripped[4:]
                    if raw_old != b"/dev/null" and not old_path:
                        old_path = _unquote_git_path(_strip_prefix(raw_old, b"a/"))
                elif stripped.startswith(b"+++ "):
                    plus_line = line
                    raw_new = stripped[4:]
                    if raw_new != b"/dev/null" and not new_path:
                        new_path = _unquote_git_path(_strip_prefix(raw_new, b"b/"))

        if not old_path or not new_path:
            # Parse fallback from ``diff --git a/... b/...`` header for binaries/empty files.
            tail = diff_line[len(b"diff --git "):]
            a_part, b_part = _split_diff_git_paths(tail)
            if not old_path:
                old_path = a_part
            if not new_path:
                new_path = b_part

        if status == "added" and not old_path:
            old_path = new_path
        elif status == "deleted" and not new_path:
            new_path = old_path

        patch_prefix: list[bytes] = []
        if minus_line is not None and plus_line is not None:
            patch_prefix = [minus_line, plus_line]
        else:
            src_hdr = b"/dev/null" if status == "added" else f"a/{old_path}".encode("utf-8")
            dst_hdr = b"/dev/null" if status == "deleted" else f"b/{new_path}".encode("utf-8")
            patch_prefix = [b"--- " + src_hdr + b"\n", b"+++ " + dst_hdr + b"\n"]

        hunks: list[DiffHunk] = []
        if not binary and hunk_starts:
            for hunk_idx, start_pos in enumerate(hunk_starts):
                end_pos = hunk_starts[hunk_idx + 1] if hunk_idx + 1 < len(hunk_starts) else len(sec)
                raw_hunk_lines = sec[start_pos:end_pos]
                hdr_bytes = raw_hunk_lines[0].rstrip(b"\r\n")
                match = _HUNK_HEADER.match(hdr_bytes)
                if match is None:
                    continue
                old_start = int(match.group(1))
                old_count = int(match.group(2)) if match.group(2) is not None else 1
                new_start = int(match.group(3))
                new_count = int(match.group(4)) if match.group(4) is not None else 1
                header_text = hdr_bytes.decode("utf-8", errors="replace")

                parsed_lines: list[DiffLine] = []
                old_no = old_start
                new_no = new_start
                for body_line in raw_hunk_lines[1:]:
                    if body_line.startswith(b"\\ No newline at end of file"):
                        if parsed_lines:
                            prev = parsed_lines[-1]
                            parsed_lines[-1] = DiffLine(
                                prev.kind, prev.text, prev.old_lineno, prev.new_lineno, no_newline=True
                            )
                        continue
                    prefix = body_line[:1]
                    content = body_line[1:].rstrip(b"\r\n").decode("utf-8", errors="replace")
                    if prefix == b" ":
                        parsed_lines.append(DiffLine("context", content, old_no, new_no))
                        old_no += 1
                        new_no += 1
                    elif prefix == b"-":
                        parsed_lines.append(DiffLine("removed", content, old_no, None))
                        old_no += 1
                    elif prefix == b"+":
                        parsed_lines.append(DiffLine("added", content, None, new_no))
                        new_no += 1

                raw_patch = _build_single_hunk_patch(patch_prefix, raw_hunk_lines)
                hunks.append(
                    DiffHunk(
                        index=len(hunks),
                        header=header_text,
                        old_start=old_start,
                        old_count=old_count,
                        new_start=new_start,
                        new_count=new_count,
                        lines=tuple(parsed_lines),
                        raw_patch=raw_patch,
                    )
                )

        path = new_path or old_path
        if path:
            results.append(
                FileDiff(
                    path=path,
                    old_path=old_path or path,
                    status=status,
                    hunks=tuple(hunks),
                    binary=binary,
                )
            )
    return results


def _split_diff_git_paths(tail: bytes) -> tuple[str, str]:
    # Handle quoted and unquoted ``a/<p> b/<p>`` pairs.
    if tail.startswith(b'"'):
        end = 1
        while end < len(tail):
            if tail[end] == ord("\\"):
                end += 2
                continue
            if tail[end] == ord('"'):
                end += 1
                break
            end += 1
        first = _unquote_git_path(_strip_prefix(tail[:end], b"a/"))
        second = _unquote_git_path(_strip_prefix(tail[end:].lstrip(b" "), b"b/"))
        return first, second
    marker = b" b/"
    idx = tail.find(marker)
    if idx >= 0:
        first = _unquote_git_path(_strip_prefix(tail[:idx], b"a/"))
        second = _unquote_git_path(tail[idx + len(marker):])
        return first, second
    parts = tail.split(b" ", 1)
    if len(parts) == 2:
        return _unquote_git_path(_strip_prefix(parts[0], b"a/")), _unquote_git_path(_strip_prefix(parts[1], b"b/"))
    text = _unquote_git_path(_strip_prefix(tail, b"a/"))
    return text, text


def _added_file_diff(path: str, data: bytes, *, externally_modified: bool = False) -> FileDiff:
    if _is_binary_bytes(data):
        return FileDiff(path=path, old_path=path, status="added", hunks=(), binary=True,
                        externally_modified=externally_modified)
    if not data:
        return FileDiff(path=path, old_path=path, status="added", hunks=(), binary=False,
                        externally_modified=externally_modified)
    raw_lines = data.splitlines(keepends=True)
    count = len(raw_lines)
    header = f"@@ -0,0 +1,{count} @@"
    diff_lines: list[DiffLine] = []
    patch_body: list[bytes] = [header.encode("utf-8") + b"\n"]
    for i, raw_line in enumerate(raw_lines, start=1):
        has_nl = raw_line.endswith((b"\n", b"\r"))
        diff_lines.append(
            DiffLine("added", raw_line.rstrip(b"\r\n").decode("utf-8", errors="replace"), None, i, no_newline=not has_nl)
        )
        patch_body.append(b"+" + raw_line + (b"" if has_nl else b"\n\\ No newline at end of file\n"))
    raw_patch = b"".join([b"--- /dev/null\n", f"+++ b/{path}\n".encode("utf-8"), *patch_body])
    hunk = DiffHunk(
        index=0,
        header=header,
        old_start=0,
        old_count=0,
        new_start=1,
        new_count=count,
        lines=tuple(diff_lines),
        raw_patch=raw_patch,
    )
    return FileDiff(path=path, old_path=path, status="added", hunks=(hunk,), binary=False,
                    externally_modified=externally_modified)


def _deleted_file_diff(path: str, data: bytes, *, externally_modified: bool = False) -> FileDiff:
    if _is_binary_bytes(data):
        return FileDiff(path=path, old_path=path, status="deleted", hunks=(), binary=True,
                        externally_modified=externally_modified)
    if not data:
        return FileDiff(path=path, old_path=path, status="deleted", hunks=(), binary=False,
                        externally_modified=externally_modified)
    raw_lines = data.splitlines(keepends=True)
    count = len(raw_lines)
    header = f"@@ -1,{count} +0,0 @@"
    diff_lines: list[DiffLine] = []
    patch_body: list[bytes] = [header.encode("utf-8") + b"\n"]
    for i, raw_line in enumerate(raw_lines, start=1):
        has_nl = raw_line.endswith((b"\n", b"\r"))
        diff_lines.append(
            DiffLine("removed", raw_line.rstrip(b"\r\n").decode("utf-8", errors="replace"), i, None, no_newline=not has_nl)
        )
        patch_body.append(b"-" + raw_line + (b"" if has_nl else b"\n\\ No newline at end of file\n"))
    raw_patch = b"".join([f"--- a/{path}\n".encode("utf-8"), b"+++ /dev/null\n", *patch_body])
    hunk = DiffHunk(
        index=0,
        header=header,
        old_start=1,
        old_count=count,
        new_start=0,
        new_count=0,
        lines=tuple(diff_lines),
        raw_patch=raw_patch,
    )
    return FileDiff(path=path, old_path=path, status="deleted", hunks=(hunk,), binary=False,
                    externally_modified=externally_modified)


def build_text_file_diff(
    path: str,
    old_text: str | None,
    new_text: str | None,
    *,
    repo_path: str = "",
    externally_modified: bool = False,
) -> FileDiff | None:
    """Build a Git-compatible FileDiff in memory between two UTF-8 strings."""
    old_norm = old_text.replace("\r\n", "\n").replace("\r", "\n") if old_text is not None else None
    new_norm = new_text.replace("\r\n", "\n").replace("\r", "\n") if new_text is not None else None
    if old_norm == new_norm:
        return None
    if old_norm is None and new_norm is not None:
        return _added_file_diff(path, new_norm.encode("utf-8"), externally_modified=externally_modified)
    if old_norm is not None and new_norm is None:
        return _deleted_file_diff(path, old_norm.encode("utf-8"), externally_modified=externally_modified)
    assert old_norm is not None and new_norm is not None
    target_path = repo_path or path
    old_lines = old_norm.splitlines(keepends=True)
    new_lines = new_norm.splitlines(keepends=True)
    diff_lines = list(
        unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{target_path}",
            tofile=f"b/{target_path}",
            n=3,
        )
    )
    if not diff_lines:
        return None
    normalized: list[str] = [f"diff --git a/{target_path} b/{target_path}\n"]
    for ln in diff_lines:
        if ln.startswith(("--- ", "+++ ", "@@ ")):
            normalized.append(ln if ln.endswith("\n") else ln + "\n")
        elif ln.endswith(("\n", "\r")):
            normalized.append(ln)
        else:
            normalized.append(ln + "\n\\ No newline at end of file\n")
    parsed = parse_unified_diff("".join(normalized).encode("utf-8"))
    if not parsed:
        return None
    item = parsed[0]
    return FileDiff(
        path=path,
        old_path=path,
        status="modified",
        hunks=item.hunks,
        binary=item.binary,
        externally_modified=externally_modified,
    )


def _synchronized(fn):
    """Serialize ShadowGit operations sharing temp index/ref files across worker threads."""
    @wraps(fn)
    def wrapper(self: ShadowGit, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


class ShadowGit:
    """Git-plumbing shadow ledger for one workspace (real Git or non-Git folder)."""

    def __init__(self, workspace: str | Path, *, cache_dir: str | Path | None = None) -> None:
        self._lock = RLock()
        self.workspace = Path(workspace).expanduser().resolve()
        if not self.workspace.is_dir():
            raise ShadowGitError(f"Workspace directory does not exist: {self.workspace}")
        executable = shutil.which("git")
        if executable is None:
            raise ShadowGitError("Git executable is not installed or not on PATH.")
        self._git = executable
        self._base_args = [
            executable,
            "--no-pager",
            "--literal-pathspecs",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "submodule.recurse=false",
            "-c", "core.untrackedCache=false",
            "-c", "gc.auto=0",
            "-c", "maintenance.auto=false",
            "-c", "core.autocrlf=false",
            "-c", "core.safecrlf=false",
            "-c", "core.quotepath=false",
        ]
        ws_hash = sha256(str(self.workspace).lower().encode("utf-8")).hexdigest()[:24]
        self.state_dir = _shadow_cache_root(Path(cache_dir) if cache_dir is not None else None) / ws_hash
        self.temp_index = self.state_dir / "ai-base.index"
        self.read_index = self.state_dir / "read.index"
        self.meta_path = self.state_dir / "meta.json"

        detected = self._detect_real_repo()
        if detected is not None:
            self.is_real_git = True
            self.work_tree, self.git_dir = detected
            rel = self.workspace.relative_to(self.work_tree).as_posix()
            self.project_prefix = "" if rel in {"", "."} else rel + "/"
        else:
            self.is_real_git = False
            self.work_tree = self.workspace
            self.git_dir = self.state_dir / "repo.git"
            self.project_prefix = ""

    def _clean_env(self, *, index_file: Path | None = None, include_repo_vars: bool = True) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(
            GIT_OPTIONAL_LOCKS="0",
            GIT_TERMINAL_PROMPT="0",
            GIT_NO_LAZY_FETCH="1",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_ALLOW_PROTOCOL="",
            GIT_AUTHOR_NAME="DataPug Shadow",
            GIT_AUTHOR_EMAIL="shadow@datapug.local",
            GIT_COMMITTER_NAME="DataPug Shadow",
            GIT_COMMITTER_EMAIL="shadow@datapug.local",
        )
        if include_repo_vars:
            env["GIT_DIR"] = str(self.git_dir)
            env["GIT_WORK_TREE"] = str(self.work_tree)
            env["GIT_INDEX_FILE"] = str(index_file or self.temp_index)
        return env

    def _exec(
        self,
        *args: str,
        cwd: Path | None = None,
        stdin_bytes: bytes | None = None,
        index_file: Path | None = None,
        include_repo_vars: bool = True,
        limit: int = _MAX_DIFF_BYTES,
    ) -> tuple[int, bytes, bytes]:
        env = self._clean_env(index_file=index_file, include_repo_vars=include_repo_vars)
        job = _WindowsJob() if os.name == "nt" else None
        try:
            with subprocess.Popen(
                [*self._base_args, *args],
                cwd=cwd or self.work_tree,
                env=env,
                stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=job is None,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as proc:
                if job is not None:
                    try:
                        job.assign(proc.pid)
                    except OSError:
                        job.close()
                        job = None
                timed_out = False
                oversized = False

                def _terminate_tree() -> None:
                    try:
                        if job is not None and job.assigned:
                            job.terminate()
                        elif sys.platform != "win32" and job is None:
                            os.killpg(proc.pid, signal.SIGKILL)
                        elif proc.poll() is None:
                            proc.kill()
                    except OSError:
                        pass

                def _kill() -> None:
                    nonlocal timed_out
                    timed_out = True
                    _terminate_tree()

                out_buf = bytearray()
                err_buf = bytearray()

                def _read_stdout() -> None:
                    nonlocal oversized
                    assert proc.stdout is not None
                    while True:
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            break
                        if len(out_buf) + len(chunk) > limit:
                            oversized = True
                            _terminate_tree()
                            break
                        out_buf.extend(chunk)

                def _read_stderr() -> None:
                    assert proc.stderr is not None
                    while True:
                        chunk = proc.stderr.read(65536)
                        if not chunk:
                            break
                        if len(err_buf) < 65536:
                            err_buf.extend(chunk[: 65536 - len(err_buf)])

                timer = Timer(_GIT_TIMEOUT, _kill)
                timer.start()
                t_out = Thread(target=_read_stdout, daemon=True)
                t_err = Thread(target=_read_stderr, daemon=True)
                t_out.start()
                t_err.start()
                try:
                    if stdin_bytes is not None and proc.stdin is not None:
                        try:
                            proc.stdin.write(stdin_bytes)
                        except BrokenPipeError:
                            pass
                        finally:
                            try:
                                proc.stdin.close()
                            except OSError:
                                pass
                    t_out.join()
                    t_err.join()
                    proc.wait()
                finally:
                    timer.cancel()
                if timed_out:
                    raise ShadowGitError("Shadow Git operation timed out.")
                if oversized:
                    raise ShadowGitError("Git output exceeded the safe memory limit.")
                return proc.returncode, bytes(out_buf), bytes(err_buf)
        except ShadowGitError:
            raise
        except OSError as exc:
            raise ShadowGitError(f"Could not execute Git plumbing command: {exc}") from exc
        finally:
            if job is not None:
                job.close()

    def _detect_real_repo(self) -> tuple[Path, Path] | None:
        code, out, _ = self._exec(
            "rev-parse", "--show-toplevel", "--absolute-git-dir",
            cwd=self.workspace,
            include_repo_vars=False,
        )
        if code != 0:
            return None
        lines = [line.decode("utf-8", errors="surrogateescape").strip() for line in out.splitlines() if line.strip()]
        if len(lines) < 2:
            return None
        work_tree = Path(lines[0]).resolve()
        git_dir = Path(lines[1]).resolve()
        if not self.workspace.is_relative_to(work_tree):
            return None
        return work_tree, git_dir

    @_synchronized
    def _ensure_shadow_repo(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if not self.is_real_git and not (self.git_dir / "HEAD").exists():
            code, _, err = self._exec(
                "init", "--bare", "--quiet", str(self.git_dir),
                cwd=self.state_dir,
                include_repo_vars=False,
            )
            if code != 0:
                msg = err.decode("utf-8", errors="replace").strip()
                raise ShadowGitError(f"Could not initialize bare shadow repository: {msg}")

    def _to_repo_path(self, rel_path: str | Path) -> str:
        norm = _normalize_rel_path(rel_path)
        return self.project_prefix + norm

    def _from_repo_path(self, repo_path: str) -> str | None:
        if not self.project_prefix:
            return repo_path
        if repo_path.startswith(self.project_prefix):
            return repo_path[len(self.project_prefix):]
        return None

    def _repo_file(self, repo_path: str) -> Path:
        candidate = (self.work_tree / repo_path).resolve()
        if not candidate.is_relative_to(self.work_tree):
            raise ShadowGitError(f"Path escapes repository work tree: {repo_path!r}")
        return candidate

    def _resolve_ref(self, ref: str) -> str | None:
        if not self.is_real_git and not (self.git_dir / "HEAD").exists():
            return None
        code, out, _ = self._exec("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", index_file=self.read_index)
        if code != 0:
            return None
        return out.decode("ascii", errors="ignore").strip() or None

    def ai_base_commit(self) -> str | None:
        return self._resolve_ref(AI_BASE_REF)

    def head_commit(self) -> str | None:
        if not self.is_real_git:
            return None
        return self._resolve_ref("HEAD")

    def work_base_commit(self) -> str | None:
        if self.is_real_git:
            return None
        return self._resolve_ref(WORK_BASE_REF)

    def _iter_shadow_project_files(self) -> list[str]:
        """Collect bounded editable project files in a non-Git workspace."""
        found: list[str] = []
        root = self.work_tree
        for dirpath, dirnames, filenames in os.walk(root):
            base_dir = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _SHADOW_SKIP_DIRS and not d.startswith(".")
                and not (base_dir / d).is_symlink()
                and not (hasattr(base_dir / d, "is_junction") and (base_dir / d).is_junction())
            )
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                fp = Path(dirpath) / fname
                if fp.suffix.lower() not in _SHADOW_TRACK_EXTS:
                    continue
                try:
                    st = fp.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_BLOB_BYTES:
                    continue
                rel = fp.relative_to(root).as_posix()
                found.append(rel)
                if len(found) >= _SHADOW_MAX_FILES:
                    return found
        return found

    @_synchronized
    def ensure_work_base(self, *, force: bool = False) -> str | None:
        """Capture an invisible baseline in bare shadow ``repo.git`` for non-Git folders."""
        if self.is_real_git:
            return self.head_commit()
        if not force:
            existing = self.work_base_commit()
            if existing is not None:
                return existing
        self._ensure_shadow_repo()
        work_index = self.state_dir / "work-base.index"
        work_index.unlink(missing_ok=True)
        files = self._iter_shadow_project_files()
        if files:
            stdin_paths = ("\n".join(files) + "\n").encode("utf-8")
            code, out, err = self._exec(
                "hash-object", "-w", "--stdin-paths",
                stdin_bytes=stdin_paths,
                index_file=work_index,
            )
            if code != 0:
                raise ShadowGitError(
                    f"Could not snapshot non-Git workspace baseline: {err.decode('utf-8', errors='replace').strip()}"
                )
            oids = [line.decode("ascii").strip() for line in out.splitlines() if line.strip()]
            if len(oids) == len(files):
                index_entries = "".join(f"100644 blob {oid}\t{rel}\n" for oid, rel in zip(oids, files)).encode("utf-8")
                code, _, err = self._exec(
                    "update-index", "--index-info",
                    stdin_bytes=index_entries,
                    index_file=work_index,
                )
                if code != 0:
                    raise ShadowGitError(
                        f"Could not populate shadow baseline index: {err.decode('utf-8', errors='replace').strip()}"
                    )
        else:
            self._exec("read-tree", "--empty", index_file=work_index)
        code, tree_out, err = self._exec("write-tree", index_file=work_index)
        work_index.unlink(missing_ok=True)
        if code != 0:
            raise ShadowGitError(f"Could not write shadow baseline tree: {err.decode('utf-8', errors='replace').strip()}")
        tree_oid = tree_out.decode("ascii").strip()
        code, commit_out, err = self._exec(
            "commit-tree", tree_oid, "-m", "DataPug shadow workspace baseline",
            index_file=self.read_index,
        )
        if code != 0:
            raise ShadowGitError(f"Could not commit shadow baseline: {err.decode('utf-8', errors='replace').strip()}")
        commit_oid = commit_out.decode("ascii").strip()
        code, _, err = self._exec("update-ref", WORK_BASE_REF, commit_oid, index_file=self.read_index)
        if code != 0:
            raise ShadowGitError(f"Could not update {WORK_BASE_REF}: {err.decode('utf-8', errors='replace').strip()}")
        return commit_oid

    @_synchronized
    def base_commit(self) -> str | None:
        """Return ``HEAD`` in real Git repos, or ``refs/ide/work-base`` in non-Git folders."""
        if self.is_real_git:
            return self.head_commit()
        return self.ensure_work_base()

    @_synchronized
    def resolve_baseline_commit(self, base_ref: str = "HEAD", *, three_dot: bool = True) -> tuple[str | None, bool]:
        """Resolve a working-tree baseline ref to ``(commit_oid, used_two_dot_fallback)``.

        When ``base_ref`` is ``HEAD`` (or empty), returns the default HEAD commit.
        For any other Git ref (e.g. ``main`` while working on a feature branch), uses
        ``merge-base(base_ref, HEAD)`` when ``three_dot=True`` (falling back to the
        direct ref commit if unrelated histories) or the direct ref commit when ``False``.
        """
        if not self.is_real_git:
            return self.ensure_work_base(), False
        clean = base_ref.strip() or "HEAD"
        if clean == "HEAD":
            return self.head_commit(), False
        base_oid = self._validate_ref(clean)
        if three_dot:
            head_oid = self.head_commit()
            if head_oid is not None:
                mb = self.merge_base(clean, "HEAD")
                if mb is not None:
                    return mb, False
            return base_oid, True
        return base_oid, False

    def _read_meta(self) -> dict[str, Any]:
        if not self.meta_path.is_file():
            return {"workspace": str(self.workspace), "tracked": {}, "turns": []}
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("workspace", str(self.workspace))
                data.setdefault("tracked", {})
                data.setdefault("turns", [])
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {"workspace": str(self.workspace), "tracked": {}, "turns": []}

    def _write_meta(self, data: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_dir / "meta.json.tmp"
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.meta_path)

    def _seed_temp_index(self) -> None:
        self._ensure_shadow_repo()
        real_index = self.git_dir / "index"
        if self.is_real_git and real_index.is_file():
            shutil.copyfile(real_index, self.temp_index)
            return
        self.temp_index.unlink(missing_ok=True)
        head = self.head_commit()
        if head:
            self._exec("read-tree", head, index_file=self.temp_index)
        else:
            self._exec("read-tree", "--empty", index_file=self.temp_index)

    def _is_tracked_in_index(self, repo_path: str, index_file: Path) -> bool:
        code, out, _ = self._exec("ls-files", "--stage", "-z", "--", repo_path, index_file=index_file)
        return code == 0 and bool(out.strip())

    def _is_gitignored(self, repo_path: str) -> bool:
        code, _, _ = self._exec("check-ignore", "-q", "--no-index", "--", repo_path, index_file=self.read_index)
        return code == 0

    def _hash_file_into_index(self, repo_path: str, index_file: Path, *, respect_gitignore: bool = True) -> bool:
        """Hash one target path into temp index without touching .git/index.

        Returns False if the path was skipped because it is ignored by .gitignore.
        """
        disk_path = self._repo_file(repo_path)
        already_tracked = self._is_tracked_in_index(repo_path, index_file)
        if respect_gitignore and not already_tracked and self._is_gitignored(repo_path):
            return False
        if disk_path.exists():
            st = disk_path.lstat()
            if not stat.S_ISREG(st.st_mode):
                return False
            mode = '100755' if os.name != 'nt' and st.st_mode & 0o111 else '100644'
            self._store_blob(repo_path, index_file, mode, disk_path.read_bytes())
            return True
        # File does not exist before AI creates it: ensure it is absent in baseline tree.
        if already_tracked:
            self._exec("update-index", "--force-remove", "--", repo_path, index_file=index_file)
        return True

    def _store_blob(self, repo_path: str, index_file: Path, mode: str, data: bytes) -> None:
        code, out, err = self._exec('hash-object', '-w', '--stdin', stdin_bytes=data, index_file=index_file)
        if code != 0:
            raise ShadowGitError(f"Could not hash {repo_path}: {err.decode('utf-8', errors='replace').strip()}")
        oid = out.decode('ascii').strip()
        code, _, err = self._exec(
            'update-index', '--add', '--cacheinfo', f'{mode},{oid},{repo_path}', index_file=index_file,
        )
        if code != 0:
            raise ShadowGitError(
                f"Could not update shadow index for {repo_path}: {err.decode('utf-8', errors='replace').strip()}"
            )

    def _commit_index_as_ai_base(self) -> str:
        code, tree_out, err = self._exec("write-tree", index_file=self.temp_index)
        if code != 0:
            raise ShadowGitError(f"Could not write shadow tree: {err.decode('utf-8', errors='replace').strip()}")
        tree_oid = tree_out.decode("ascii").strip()
        head = self.head_commit()
        cmd = ["commit-tree", tree_oid, "-m", "DataPug AI shadow baseline"]
        if head:
            cmd[2:2] = ["-p", head]
        code, commit_out, err = self._exec(*cmd, index_file=self.temp_index)
        if code != 0:
            raise ShadowGitError(f"Could not commit shadow baseline: {err.decode('utf-8', errors='replace').strip()}")
        commit_oid = commit_out.decode("ascii").strip()
        code, _, err = self._exec("update-ref", AI_BASE_REF, commit_oid, index_file=self.temp_index)
        if code != 0:
            raise ShadowGitError(f"Could not update {AI_BASE_REF}: {err.decode('utf-8', errors='replace').strip()}")
        return commit_oid

    @_synchronized
    def snapshot_before_ai(
        self,
        paths: list[str] | tuple[str, ...],
        *,
        prompt: str = "",
        turn_id: str = "",
        respect_gitignore: bool = True,
    ) -> str:
        """Capture pre-AI working-tree state for targeted paths into ``refs/ide/ai-base``.

        - First turn: seeds temp index once from ``.git/index`` (or ``HEAD`` / empty),
          hashes only targeted paths, and updates ``refs/ide/ai-base``.
        - Follow-up turns while ``AI_REVIEW`` is active: keeps ``refs/ide/ai-base``
          fixed for already-tracked paths, only adding newly targeted untouched paths,
          and appends turn/prompt metadata in the sidecar JSON.
        """
        self._ensure_shadow_repo()
        if not self.is_real_git:
            self.ensure_work_base()
        existing_base, meta = self._review_state()
        tracked: dict[str, dict[str, object]] = dict(meta.get("tracked", {}))
        turns: list[dict[str, object]] = list(meta.get("turns", []))

        if existing_base is None:
            meta["workspace"] = str(self.workspace)
            self._seed_temp_index()
        else:
            # Ensure temp_index matches the current refs/ide/ai-base tree.
            self._exec("read-tree", existing_base, index_file=self.temp_index)

        now = time.time()
        changed_index = existing_base is None
        added_paths: list[str] = []
        for raw_path in paths:
            ws_rel = _normalize_rel_path(raw_path)
            repo_rel = self._to_repo_path(ws_rel)
            if ws_rel in tracked:
                # Keep the last known fingerprint through follow-ups. A subsequent
                # AI write must not turn earlier external edits into safe revert targets.
                entry = tracked[ws_rel]
                current = _file_fingerprint(self._repo_file(repo_rel))
                if self._is_externally_modified(entry, str(current['sha256']) if current else ''):
                    entry['external'] = True
                entry['pending'] = True
                continue
            if not self._hash_file_into_index(repo_rel, self.temp_index, respect_gitignore=respect_gitignore):
                continue
            disk_path = self._repo_file(repo_rel)
            tracked[ws_rel] = {
                "repo_path": repo_rel,
                "existed_before": disk_path.exists(),
                "prompt": prompt,
                "turn_id": turn_id,
                "timestamp": now,
                "post_ai": None,
            }
            changed_index = True
            added_paths.append(ws_rel)

        commit_oid = self._commit_index_as_ai_base() if changed_index else existing_base
        assert commit_oid is not None
        turns.append({
            "turn_id": turn_id or f"turn-{len(turns) + 1}",
            "prompt": prompt,
            "paths": [_normalize_rel_path(p) for p in paths],
            "timestamp": now,
        })
        meta["tracked"] = tracked
        meta["turns"] = turns[-50:]
        meta["commit"] = commit_oid
        if existing_base is None:
            meta["head_at_start"] = (self.head_commit() or "") if self.is_real_git else ""
        self._write_meta(meta)
        return commit_oid

    @_synchronized
    def record_after_ai(self, paths: list[str] | tuple[str, ...]) -> None:
        """Record on-disk mtime/size/sha256 fingerprints after AI finishes writing."""
        if not self.ai_base_commit():
            return
        meta = self._read_meta()
        tracked: dict[str, dict[str, object]] = dict(meta.get("tracked", {}))
        for raw_path in paths:
            ws_rel = _normalize_rel_path(raw_path)
            entry = tracked.get(ws_rel)
            if entry is None:
                continue
            repo_rel = str(entry.get("repo_path") or self._to_repo_path(ws_rel))
            disk_path = self._repo_file(repo_rel)
            entry["post_ai"] = _file_fingerprint(disk_path) or {"exists": False}
            entry.pop('pending', None)
            tracked[ws_rel] = entry
        meta["tracked"] = tracked
        self._write_meta(meta)

    def _review_state(self) -> tuple[str | None, dict[str, Any]]:
        """Read under _lock; a later user deletion supersedes that file's AI edits."""
        base = self.ai_base_commit()
        if base is None:
            return None, {}
        meta = self._read_meta()
        tracked = meta.get("tracked")
        if not isinstance(tracked, dict) or not tracked:
            return base, meta  # Keep the metadata-free crash recovery path.

        removed = []
        for path, entry in tracked.items():
            post = entry.get("post_ai") if isinstance(entry, dict) else None
            if not isinstance(post, dict) or post.get('exists') is not True or entry.get('pending'):
                continue  # AI deleted the file, or its write was never confirmed.
            try:
                (self.workspace / _normalize_rel_path(path)).lstat()
            except FileNotFoundError:
                removed.append(path)
            except OSError as exc:
                raise ShadowGitError(f"Cannot inspect AI review file {path}.") from exc

        if removed:
            if len(removed) == len(tracked):
                self._clear_ai_review(base)
                return None, {}
            for path in removed:
                del tracked[path]
            # Persist the reduced set so a later Revert All (even after a
            # restart or a recreation at the same name) cannot restore the file.
            try:
                self._write_meta(meta)
            except OSError as exc:
                raise ShadowGitError("Could not update the remaining AI review files.") from exc
        return base, meta

    @_synchronized
    def has_active_ai_review(self) -> bool:
        base, _ = self._review_state()
        return base is not None

    @_synchronized
    def tracked_ai_paths(self) -> tuple[str, ...]:
        base, meta = self._review_state()
        if base is None:
            return ()
        tracked = meta.get("tracked", {})
        if isinstance(tracked, dict) and tracked:
            return tuple(sorted(tracked.keys()))
        # Crash fallback when refs/ide/ai-base exists without sidecar metadata.
        return tuple(d.path for d in self._discover_ai_review_without_meta())

    def turn_metadata(self, path: str) -> TurnMetadata:
        ws_rel = _normalize_rel_path(path)
        meta = self._read_meta()
        tracked = meta.get("tracked", {})
        if isinstance(tracked, dict) and ws_rel in tracked:
            entry = tracked[ws_rel]
            return TurnMetadata(
                prompt=str(entry.get("prompt", "")),
                turn_id=str(entry.get("turn_id", "")),
                timestamp=float(entry.get("timestamp", 0.0) or 0.0),
            )
        turns = meta.get("turns", [])
        if isinstance(turns, list) and turns:
            last = turns[-1]
            return TurnMetadata(
                prompt=str(last.get("prompt", "")),
                turn_id=str(last.get("turn_id", "")),
                timestamp=float(last.get("timestamp", 0.0) or 0.0),
            )
        return TurnMetadata()

    def _read_ref_blob(self, ref: str, repo_path: str, *, restoring: bool = False) -> tuple[str, bytes] | None:
        """Return ``(mode, raw_bytes)`` for a blob at ``ref:repo_path``, or None."""
        code, entry, _ = self._exec("ls-tree", "-z", ref, "--", repo_path, index_file=self.read_index)
        if code and restoring:
            raise ShadowGitError(f'Cannot inspect the review baseline for {repo_path}.')
        if code != 0 or not entry:
            return None
        info, _, _ = entry.partition(b"\t")
        parts = info.split()
        if len(parts) < 3 or parts[1] != b"blob":
            if restoring:
                raise ShadowGitError(f'Not a regular review file: {repo_path}.')
            return None
        mode = parts[0].decode("ascii", errors="ignore")
        oid = parts[2].decode("ascii", errors="ignore")
        code, size_out, _ = self._exec("cat-file", "-s", oid, index_file=self.read_index)
        if code and restoring:
            raise ShadowGitError(f'Cannot read the review baseline for {repo_path}.')
        if code != 0:
            return None
        if int(size_out.strip() or b"0") > _MAX_BLOB_BYTES:
            raise ShadowGitError(f"Blob {repo_path} exceeds the 2 MiB limit.")
        code, data, _ = self._exec("cat-file", "blob", oid, index_file=self.read_index, limit=_MAX_BLOB_BYTES)
        if code and restoring:
            raise ShadowGitError(f'Cannot restore the review baseline for {repo_path}.')
        if code != 0:
            return None
        return mode, data

    @_synchronized
    def show_ref_file(self, ref: str, path: str) -> str | None:
        """Read UTF-8 text of ``path`` at ``ref`` purely from Git objects."""
        repo_path = self._to_repo_path(path)
        blob = self._read_ref_blob(ref, repo_path)
        if blob is None:
            return None
        _, data = blob
        return _decode_utf8_text(data)

    @staticmethod
    def _is_externally_modified(entry: dict[str, object], revision: str) -> bool:
        recorded = entry.get('post_ai')
        if entry.get('external') or not isinstance(recorded, dict):
            return True
        if not revision:
            return recorded.get('exists') is not False
        return recorded.get('exists') is not True or recorded.get('sha256') != revision

    def _discover_ai_review_without_meta(self) -> list[FileDiff]:
        base = self.ai_base_commit()
        if base is None:
            return []
        self._exec("read-tree", base, index_file=self.read_index)
        code, raw, _ = self._exec(
            "diff", "--unified=3", "-M", "--no-color", "--no-ext-diff",
            "--src-prefix=a/", "--dst-prefix=b/", base,
            index_file=self.read_index,
        )
        if code != 0:
            return []
        diffs = []
        for item in parse_unified_diff(raw):
            ws_path = self._from_repo_path(item.path)
            if ws_path is not None:
                ws_old = self._from_repo_path(item.old_path) or ws_path
                diffs.append(FileDiff(ws_path, ws_old, item.status, item.hunks, item.binary))
        return diffs

    @_synchronized
    def diff_ai_review(self, path: str | None = None) -> list[FileDiff]:
        """Return ``refs/ide/ai-base`` -> working tree diffs for tracked AI files."""
        base, meta = self._review_state()
        if base is None:
            return []
        tracked = meta.get("tracked", {})
        if not isinstance(tracked, dict) or not tracked:
            discovered = self._discover_ai_review_without_meta()
            if path is not None:
                target = _normalize_rel_path(path)
                return [item for item in discovered if item.path == target]
            return discovered

        names = [_normalize_rel_path(path)] if path is not None else sorted(tracked.keys())
        results: list[FileDiff] = []
        read_tree_loaded = False
        for ws_rel in names:
            entry = tracked.get(ws_rel)
            if not isinstance(entry, dict):
                continue
            repo_rel = str(entry.get("repo_path") or self._to_repo_path(ws_rel))
            base_blob = self._read_ref_blob(base, repo_rel)
            base_bytes = base_blob[1] if base_blob is not None else None
            disk_path = self._repo_file(repo_rel)
            disk_bytes = _safe_read_disk_bytes(disk_path)

            if base_bytes == disk_bytes:
                continue
            revision = sha256(disk_bytes).hexdigest() if disk_bytes is not None else ''
            ext_mod = self._is_externally_modified(entry, revision)
            if base_bytes is None and disk_bytes is not None:
                results.append(_added_file_diff(ws_rel, disk_bytes, externally_modified=ext_mod))
                continue
            if base_bytes is not None and disk_bytes is None:
                results.append(_deleted_file_diff(ws_rel, base_bytes, externally_modified=ext_mod))
                continue
            assert base_bytes is not None and disk_bytes is not None
            if _is_binary_bytes(base_bytes) or _is_binary_bytes(disk_bytes):
                results.append(FileDiff(ws_rel, ws_rel, "modified", (), binary=True, externally_modified=ext_mod))
                continue
            # Use Git's own diff engine against refs/ide/ai-base (isolated temp index, loaded once).
            if not read_tree_loaded:
                self._exec("read-tree", base, index_file=self.read_index)
                read_tree_loaded = True
            code, raw, _ = self._exec(
                "diff", "--unified=3", "--no-color", "--no-ext-diff",
                "--src-prefix=a/", "--dst-prefix=b/", base, "--", repo_rel,
                index_file=self.read_index,
            )
            if code != 0 or not raw:
                continue
            parsed = parse_unified_diff(raw)
            for item in parsed:
                results.append(
                    FileDiff(
                        path=ws_rel,
                        old_path=ws_rel,
                        status=item.status,
                        hunks=item.hunks,
                        binary=item.binary,
                        externally_modified=ext_mod,
                    )
                )
        return results

    def _prune_resolved_ai_path(self, ws_rel: str) -> bool:
        """Drop a path from tracked AI review if its diff vs ai-base is now empty.

        Returns True if the entire AI review session is now empty and cleaned up.
        """
        meta = self._read_meta()
        tracked = dict(meta.get("tracked", {}))
        tracked.pop(ws_rel, None)
        if not tracked:
            self.accept_all()
            return True
        meta["tracked"] = tracked
        self._write_meta(meta)
        return False

    @_synchronized
    def accept_hunk(self, path: str, hunk_index: int) -> bool:
        """Advance only ``hunk_index`` in ``refs/ide/ai-base``.

        Returns True if the file now has zero unresolved AI hunks (unlocked).
        """
        ws_rel = _normalize_rel_path(path)
        diffs = self.diff_ai_review(ws_rel)
        if not diffs:
            self._prune_resolved_ai_path(ws_rel)
            return True
        file_diff = diffs[0]
        if file_diff.binary or file_diff.status in {"added", "deleted"} or len(file_diff.hunks) <= 1:
            return self.accept_file(ws_rel)
        if not 0 <= hunk_index < len(file_diff.hunks):
            raise ShadowGitError(f"Hunk index {hunk_index} out of range for {ws_rel}.")

        base = self.ai_base_commit()
        assert base is not None
        self._exec("read-tree", base, index_file=self.temp_index)
        hunk = file_diff.hunks[hunk_index]
        code, _, err = self._exec(
            "apply", "--cached", "--unidiff-zero", "--whitespace=nowarn",
            stdin_bytes=hunk.raw_patch,
            index_file=self.temp_index,
        )
        if code != 0:
            msg = err.decode("utf-8", errors="replace").strip()
            raise ShadowGitError(f"Could not accept hunk {hunk_index + 1} for {ws_rel}: {msg}")
        self._commit_index_as_ai_base()
        if not self.diff_ai_review(ws_rel):
            self._prune_resolved_ai_path(ws_rel)
            return True
        return False

    @_synchronized
    def accept_partial(self, reviewed: FileDiff, select: Callable[[str, str], str]) -> bool:
        """Advance the shadow blob to a reviewed intermediate text, never the worktree or real index."""
        path = _normalize_rel_path(reviewed.path)
        base, meta = self._review_state()
        if (not base or reviewed.status not in {'added', 'modified'} or reviewed.binary
                or reviewed.externally_modified or not reviewed.hunks or self.diff_ai_review(path) != [reviewed]):
            raise ShadowGitError('AI review changed on disk. Refresh before accepting this edit.')
        repo_path = self._to_repo_path(path)
        blob = self._read_ref_blob(base, repo_path)
        disk = _safe_read_disk_bytes(self._repo_file(repo_path))
        recorded = meta.get('tracked', {}).get(path, {}).get('post_ai')
        if (disk is None or not recorded or recorded.get('sha256') != sha256(disk).hexdigest()
                or (blob is None) != (reviewed.status == 'added')):
            raise ShadowGitError('Cannot verify the AI review baseline. Refresh before accepting this edit.')
        mode, original = blob if blob is not None else ('100644', b'')
        before, after = _decode_utf8_text(original), _decode_utf8_text(disk)
        if before is None or after is None or mode not in {'100644', '100755'}:
            raise ShadowGitError('Partial review requires a regular UTF-8 file.')
        selected = select(before.removeprefix('\ufeff'), after.removeprefix('\ufeff'))
        bom = (before if blob is not None else after).startswith('\ufeff')
        data = selected.encode('utf-8-sig' if bom else 'utf-8')
        if data == original or len(data) > _MAX_BLOB_BYTES:
            raise ShadowGitError('Cannot isolate the selected edit. Review the file instead.')
        code, _, _ = self._exec('read-tree', base, index_file=self.temp_index)
        if code != 0:
            raise ShadowGitError('Cannot load the shadow review baseline.')
        self._store_blob(repo_path, self.temp_index, mode, data)
        self._commit_index_as_ai_base()
        if data == disk:
            self._prune_resolved_ai_path(path)
            return True
        return False

    @_synchronized
    def accept_file(self, path: str) -> bool:
        """Accept all pending AI edits for ``path`` and advance its shadow baseline."""
        ws_rel = _normalize_rel_path(path)
        base, meta = self._review_state()
        if base is None or (meta.get("tracked") and ws_rel not in meta["tracked"]):
            return True
        repo_rel = self._to_repo_path(ws_rel)
        self._exec("read-tree", base, index_file=self.temp_index)
        self._hash_file_into_index(repo_rel, self.temp_index, respect_gitignore=False)
        self._commit_index_as_ai_base()
        self._prune_resolved_ai_path(ws_rel)
        return True

    @_synchronized
    def accept_all(self) -> None:
        """Accept every pending AI change: delete ``refs/ide/ai-base`` and temp index."""
        self._clear_ai_review(self.ai_base_commit())

    def _clear_ai_review(self, base: str | None) -> None:
        if base is not None:
            code, _, _ = self._exec("update-ref", "-d", AI_BASE_REF, base, index_file=self.temp_index)
            if code:
                raise ShadowGitError("Could not clear the AI review baseline. Refresh before retrying.")
        self.temp_index.unlink(missing_ok=True)
        self.meta_path.unlink(missing_ok=True)

    def _revert_plan(self, files: _FilePublisher, base: str, tracked: dict[str, dict[str, object]],
                     path: str | None, hunk_index: int | None) -> RevertConfirmation:
        # Preflight *every* target before reverting even the first clean file.
        revisions = []
        conflicts = []
        names = sorted(tracked) if path is None else [path] if path in tracked else []
        for name in names:
            if not isinstance(tracked[name], dict) or name != _normalize_rel_path(name):
                raise ShadowGitError('Invalid AI review metadata. Cannot safely revert these files.')
            disk = files.editable_path(name)
            identity = files._identity(name)
            if identity is not None and not stat.S_ISREG(identity.st_mode):
                raise ShadowGitError(f'Not a regular review file: {name}.')
            revision = _byte_revision(disk) if identity is not None else ''
            revisions.append((name, revision))
            if self._is_externally_modified(tracked[name], revision):
                conflicts.append(name)

        hunk = None
        if path is not None and hunk_index is not None and revisions:
            diffs = self.diff_ai_review(path)
            if not diffs:
                raise ShadowGitError(f'No current AI hunk for {path}. Refresh before reverting.')
            if diffs[0].status not in {'added', 'deleted'} and not diffs[0].binary:
                if not 0 <= hunk_index < len(diffs[0].hunks):
                    raise ShadowGitError(f'Hunk index {hunk_index} out of range for {path}.')
                hunk = diffs[0].hunks[hunk_index]
        return RevertConfirmation(self.workspace, base, path, hunk_index, hunk, tuple(revisions), tuple(conflicts))

    def _reverse_hunk(self, path: str, disk: Path, revision: str, mode: str, hunk: DiffHunk) -> bytes:
        # Apply only to the scratch index. A worktree `git apply -R` could race
        # another editor, and would bypass the same capture checks as Revert All.
        data = _safe_read_disk_bytes(disk)
        if data is None or sha256(data).hexdigest() != revision:
            raise ShadowGitError(f'{path} changed on disk before reverting.')
        repo_path = self._to_repo_path(path)
        self._store_blob(repo_path, self.read_index, mode, data)
        code, _, err = self._exec('apply', '--cached', '-R', '--unidiff-zero', '--whitespace=nowarn',
                                  stdin_bytes=hunk.raw_patch, index_file=self.read_index)
        if code:
            msg = err.decode('utf-8', errors='replace').strip()
            raise ShadowGitError(f'Could not revert hunk {hunk.index + 1} for {path}: {msg}')
        code, result, _ = self._exec('cat-file', 'blob', f':{repo_path}', index_file=self.read_index,
                                     limit=_MAX_BLOB_BYTES)
        if code:
            raise ShadowGitError(f'Could not read the reverted hunk for {path}.')
        return result

    def _revert(self, path: str | None, hunk_index: int | None,
                confirmation: RevertConfirmation | None) -> tuple[tuple[str, ...], bool]:
        """Return affected paths and whether the requested file is fully resolved."""
        base, meta = self._review_state()
        if base is None:
            if confirmation is not None:
                raise ShadowGitError('AI Review has ended. Nothing was reverted.')
            return (), True
        tracked = meta.get('tracked')
        if not isinstance(tracked, dict) or not tracked:
            # Orphan recovery: no post-write fingerprints means no implicit consent.
            tracked = {item.path: {} for item in self._discover_ai_review_without_meta()}
        try:
            files = _FilePublisher(self.workspace)
            plan = self._revert_plan(files, base, tracked, path, hunk_index)
        except (DbtError, OSError) as exc:
            raise ShadowGitError(f'Cannot verify AI review files: {exc}') from exc
        if confirmation is not None and confirmation != plan:
            raise ShadowGitError('AI Review or files changed again. Review the changes before reverting.')
        if plan.conflicts and confirmation is None:
            raise ExternalEditConflict(plan)
        if not plan.revisions:
            return (), True

        published = []
        try:
            resolved = True
            for name, before in plan.revisions:
                blob = self._read_ref_blob(base, self._to_repo_path(name), restoring=True)
                mode, data = blob if blob is not None else ('100644', None)
                if mode not in {'100644', '100755'}:
                    raise ShadowGitError(f'Not a regular review file: {name}.')
                if plan.hunk is not None:
                    data = self._reverse_hunk(name, files.editable_path(name), before, mode, plan.hunk)
                    resolved = blob is not None and data == blob[1]
                after = sha256(data).hexdigest() if data is not None else None
                if before == (after or ''):
                    if plan.hunk is not None:
                        raise ShadowGitError(f'The selected hunk no longer applies to {name}.')
                    continue
                published.append(files._publish(name, before, after, data, files._identity(name),
                                                mode=0o755 if mode == '100755' else 0o644))

            if self.ai_base_commit() != base or self._read_meta() != meta:
                raise ShadowGitError('AI Review changed during revert. Refresh before retrying.')
            for change in published:
                change.check(files)
            if path is None or (resolved and len(tracked) == 1):
                self._clear_ai_review(base)
            else:
                if resolved:
                    del tracked[path]
                else:
                    # Only the selected hunk was authorized. Never bless other
                    # external edits, or fingerprint a later save as our own.
                    change = published[0]
                    assert change.identity is not None
                    tracked[path]['post_ai'] = {'exists': True, 'sha256': change.after,
                                                'size': change.identity.st_size, 'mtime_ns': change.identity.st_mtime_ns}
                    tracked[path].pop('pending', None)
                    if plan.conflicts:
                        tracked[path]['external'] = True
                meta['tracked'] = tracked
                self._write_meta(meta)
        except (DbtError, OSError, ShadowGitError) as exc:
            errors = _rollback_files(files, published)
            if errors:
                raise ShadowGitError(f'Revert failed: {exc} Rollback incomplete; inspect: ' + '; '.join(errors)) from exc
            raise ShadowGitError(f'Revert failed: {exc}') from exc
        for change in published:
            change.finish()
        return tuple(name for name, _ in plan.revisions), resolved

    @_synchronized
    def revert_hunk(self, path: str, hunk_index: int, *, confirmation: RevertConfirmation | None = None) -> bool:
        """Reverse one hunk, or the entire file for additions, deletions and binary changes."""
        _, resolved = self._revert(_normalize_rel_path(path), hunk_index, confirmation)
        return resolved

    @_synchronized
    def revert_file(self, path: str, *, confirmation: RevertConfirmation | None = None) -> bool:
        """Restore a single file to the current AI review baseline."""
        _, resolved = self._revert(_normalize_rel_path(path), None, confirmation)
        return resolved

    @_synchronized
    def revert_all(self, *, confirmation: RevertConfirmation | None = None) -> tuple[str, ...]:
        """Restore the entire review only after checking every outstanding path."""
        paths, _ = self._revert(None, None, confirmation)
        return paths

    @_synchronized
    def diff_working_tree(self, path: str | None = None, *, base_commit: str | None = None) -> list[FileDiff]:
        """Return native Git diff (``base_commit`` or ``HEAD`` -> working tree) or shadow baseline diff."""
        base = (
            base_commit
            if base_commit is not None
            else (self.head_commit() if self.is_real_git else self.ensure_work_base())
        )
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if base is not None:
            self._exec("read-tree", base, index_file=self.read_index)
        else:
            self._exec("read-tree", "--empty", index_file=self.read_index)

        results: list[FileDiff] = []
        seen_paths: set[str] = set()
        if base is not None:
            args = [
                "diff", "--unified=3", "-M", "--no-color", "--no-ext-diff",
                "--src-prefix=a/", "--dst-prefix=b/",
            ]
            if path is not None:
                args.extend(["--", self._to_repo_path(path)])
            elif self.project_prefix:
                args.extend(["--", self.project_prefix.rstrip("/")])
            code, raw, _ = self._exec(*args, index_file=self.read_index)
            if code == 0 and raw:
                for item in parse_unified_diff(raw):
                    ws_path = self._from_repo_path(item.path)
                    if ws_path is None:
                        continue
                    ws_old = self._from_repo_path(item.old_path) or ws_path
                    seen_paths.add(ws_path)
                    results.append(FileDiff(ws_path, ws_old, item.status, item.hunks, item.binary))

        # Include untracked non-ignored files as ``added`` so new files appear in GIT_DIFF too.
        if self.is_real_git:
            ls_args = ["ls-files", "--others", "--exclude-standard", "-z"]
            if path is not None:
                ls_args.extend(["--", self._to_repo_path(path)])
            elif self.project_prefix:
                ls_args.extend(["--", self.project_prefix.rstrip("/")])
            code, untracked_raw, _ = self._exec(*ls_args, index_file=self.read_index)
            if code == 0 and untracked_raw:
                for entry in untracked_raw.split(b"\x00"):
                    if not entry:
                        continue
                    repo_rel = entry.decode("utf-8", errors="surrogateescape")
                    ws_rel = self._from_repo_path(repo_rel)
                    if ws_rel is None or ws_rel in seen_paths:
                        continue
                    disk_path = self._repo_file(repo_rel)
                    if disk_path.exists() and disk_path.is_file():
                        if disk_path.stat().st_size > _MAX_BLOB_BYTES:
                            results.append(FileDiff(ws_rel, ws_rel, "added", (), binary=True))
                        else:
                            results.append(_added_file_diff(ws_rel, disk_path.read_bytes()))
                        seen_paths.add(ws_rel)
        else:
            # Non-Git folder: detect newly created editable project files absent from work-base in one ls-tree call.
            base_paths: set[str] = set()
            if base is not None:
                code, tree_raw, _ = self._exec(
                    "ls-tree", "-r", "--name-only", "-z", base,
                    index_file=self.read_index,
                )
                if code == 0 and tree_raw:
                    base_paths = {
                        entry.decode("utf-8", errors="surrogateescape")
                        for entry in tree_raw.split(b"\x00")
                        if entry
                    }
            target_norm = _normalize_rel_path(path) if path is not None else None
            for ws_rel in self._iter_shadow_project_files():
                if ws_rel in seen_paths or ws_rel in base_paths:
                    continue
                if target_norm is not None and ws_rel != target_norm:
                    continue
                disk_path = self._repo_file(ws_rel)
                if disk_path.exists() and disk_path.is_file():
                    results.append(_added_file_diff(ws_rel, disk_path.read_bytes()))
                    seen_paths.add(ws_rel)
        return sorted(results, key=lambda d: d.path)

    @_synchronized
    def diff_working_tree_with_drafts(
        self,
        drafts: dict[str, str] | None = None,
        path: str | None = None,
        *,
        base_commit: str | None = None,
    ) -> list[FileDiff]:
        """Return ``base_commit`` / ``HEAD`` (or shadow ``work-base``) -> working tree diffs overlaid with live drafts."""
        base_diffs = {item.path: item for item in self.diff_working_tree(path=path, base_commit=base_commit)}
        if not drafts:
            return sorted(base_diffs.values(), key=lambda d: d.path)
        base = base_commit if base_commit is not None else self.base_commit()
        for raw_path, live_text in drafts.items():
            try:
                ws_rel = _normalize_rel_path(raw_path)
            except ShadowGitError:
                continue
            if path is not None and ws_rel != _normalize_rel_path(path):
                continue
            head_text = self.show_ref_file(base, ws_rel) if base else None
            if head_text == live_text:
                base_diffs.pop(ws_rel, None)
                continue
            repo_rel = self._to_repo_path(ws_rel)
            draft_diff = build_text_file_diff(ws_rel, head_text, live_text, repo_path=repo_rel)
            if draft_diff is not None:
                base_diffs[ws_rel] = draft_diff
            else:
                base_diffs.pop(ws_rel, None)
        return sorted(base_diffs.values(), key=lambda d: d.path)

    @_synchronized
    def revert_git_hunk(self, path: str, hunk_index: int, *, base_commit: str | None = None) -> None:
        """Reverse-apply one hunk from ``base_commit`` / ``HEAD`` (or shadow baseline) -> working tree."""
        ws_rel = _normalize_rel_path(path)
        diffs = self.diff_working_tree(ws_rel, base_commit=base_commit)
        if not diffs:
            return
        file_diff = diffs[0]
        if file_diff.status == "added":
            self._repo_file(self._to_repo_path(ws_rel)).unlink(missing_ok=True)
            return
        if file_diff.status == "deleted":
            base = base_commit if base_commit is not None else self.base_commit()
            if base:
                blob = self._read_ref_blob(base, self._to_repo_path(ws_rel))
                if blob is not None:
                    disk_path = self._repo_file(self._to_repo_path(ws_rel))
                    disk_path.parent.mkdir(parents=True, exist_ok=True)
                    disk_path.write_bytes(blob[1])
            return
        if not 0 <= hunk_index < len(file_diff.hunks):
            raise ShadowGitError(f"Hunk index {hunk_index} out of range for {ws_rel}.")
        hunk = file_diff.hunks[hunk_index]
        code, _, err = self._exec(
            "apply", "-R", "--unidiff-zero", "--whitespace=nowarn",
            stdin_bytes=hunk.raw_patch,
            index_file=self.read_index,
        )
        if code != 0:
            raise ShadowGitError(
                f"Could not revert Git hunk {hunk_index + 1} for {ws_rel}: {err.decode('utf-8', errors='replace').strip()}"
            )

    def _validate_ref(self, ref: str) -> str:
        clean = ref.strip()
        if not clean or clean.startswith("-") or "\x00" in clean or any(ord(c) < 32 for c in clean):
            raise ShadowGitError(f"Invalid Git ref: {ref!r}")
        commit = self._resolve_ref(clean)
        if commit is None:
            raise ShadowGitError(f"Git ref not found: {clean!r}")
        return commit

    def merge_base(self, base_ref: str, target_ref: str) -> str | None:
        base_oid = self._validate_ref(base_ref)
        target_oid = self._validate_ref(target_ref)
        code, out, _ = self._exec("merge-base", base_oid, target_oid, index_file=self.read_index)
        if code != 0:
            return None
        return out.decode("ascii", errors="ignore").strip() or None

    @_synchronized
    def diff_refs(self, base_ref: str, target_ref: str, *, three_dot: bool = True) -> RefComparison:
        """Non-destructively compare two Git refs in memory (never checkout/stash)."""
        if not self.is_real_git:
            raise ShadowGitError("Branch Compare requires a Git repository.")
        base_oid = self._validate_ref(base_ref)
        target_oid = self._validate_ref(target_ref)
        used_fallback = False
        effective_base = base_oid
        if three_dot:
            mb = self.merge_base(base_ref, target_ref)
            if mb is not None:
                effective_base = mb
            else:
                used_fallback = True
        range_spec = f"{base_ref}...{target_ref}" if (three_dot and not used_fallback) else f"{base_ref}..{target_ref}"
        args = [
            "diff", "--unified=3", "-M", "--no-color", "--no-ext-diff",
            "--src-prefix=a/", "--dst-prefix=b/", range_spec,
        ]
        if self.project_prefix:
            args.extend(["--", self.project_prefix.rstrip("/")])
        code, raw, err = self._exec(*args, index_file=self.read_index)
        if code != 0:
            raise ShadowGitError(f"Could not compare {range_spec}: {err.decode('utf-8', errors='replace').strip()}")
        files: list[FileDiff] = []
        for item in parse_unified_diff(raw):
            ws_path = self._from_repo_path(item.path)
            if ws_path is None:
                continue
            ws_old = self._from_repo_path(item.old_path) or ws_path
            files.append(FileDiff(ws_path, ws_old, item.status, item.hunks, item.binary))
        return RefComparison(
            base_ref=base_ref.strip(),
            target_ref=target_ref.strip(),
            three_dot=three_dot,
            base_commit=effective_base,
            target_commit=target_oid,
            files=tuple(sorted(files, key=lambda d: d.path)),
            used_two_dot_fallback=used_fallback,
        )

    @_synchronized
    def list_refs(self) -> tuple[str, ...]:
        """List local branches, remote branches, tags, and HEAD (read-only)."""
        if not self.is_real_git:
            return ()
        code, out, _ = self._exec(
            "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes", "refs/tags",
            index_file=self.read_index,
        )
        refs: list[str] = []
        if self.head_commit() is not None:
            refs.append("HEAD")
        if code == 0 and out:
            for line in out.decode("utf-8", errors="replace").splitlines():
                name = line.strip()
                if name and not name.endswith("/HEAD") and name not in refs:
                    refs.append(name)
        return tuple(refs)

    @_synchronized
    def default_branch(self) -> str:
        """Detect the default comparison branch without touching the worktree."""
        if not self.is_real_git:
            return "HEAD"
        code, out, _ = self._exec("symbolic-ref", "--short", "refs/remotes/origin/HEAD", index_file=self.read_index)
        if code == 0 and out.strip():
            ref = out.decode("utf-8", errors="replace").strip()
            short = ref.split("/", 1)[-1]
            if self._resolve_ref(short):
                return short
            if self._resolve_ref(ref):
                return ref
        for candidate in ("main", "master", "dev", "develop"):
            if self._resolve_ref(candidate):
                return candidate
        return "HEAD"

    @_synchronized
    def detect_orphaned_review(self) -> OrphanedReview | None:
        """Detect a leftover ``refs/ide/ai-base`` from a prior session/crash."""
        commit, meta = self._review_state()
        if commit is None:
            return None
        diffs = self.diff_ai_review()
        paths = tuple(d.path for d in diffs)
        if not paths:
            # Stale empty shadow ref with zero diffs: clean up quietly.
            self._clear_ai_review(commit)
            return None
        turns = meta.get("turns", [])
        prompt = str(turns[-1].get("prompt", "")) if isinstance(turns, list) and turns else ""
        timestamp = float(turns[-1].get("timestamp", 0.0) or 0.0) if isinstance(turns, list) and turns else 0.0
        return OrphanedReview(commit=commit, paths=paths, prompt=prompt, timestamp=timestamp)

    @_synchronized
    def reconcile_repository_state(self) -> RepoStateDelta:
        """Re-detect enclosing Git repository state after external Git or shell actions."""
        detected = self._detect_real_repo()
        if detected is not None:
            new_is_real = True
            new_work_tree, new_git_dir = detected
            rel = self.workspace.relative_to(new_work_tree).as_posix()
            new_prefix = "" if rel in {"", "."} else rel + "/"
        else:
            new_is_real = False
            new_work_tree = self.workspace
            new_git_dir = self.state_dir / "repo.git"
            new_prefix = ""

        changed = (
            new_is_real != self.is_real_git
            or new_work_tree != self.work_tree
            or new_git_dir != self.git_dir
            or new_prefix != self.project_prefix
        )
        if changed:
            self.is_real_git = new_is_real
            self.work_tree = new_work_tree
            self.git_dir = new_git_dir
            self.project_prefix = new_prefix
            self.read_index.unlink(missing_ok=True)

        head_oid = self.head_commit() if self.is_real_git else self.base_commit()
        ai_active = self.has_active_ai_review()
        ai_review_reset = False
        head_changed = False
        ext_paths: list[str] = []
        if ai_active:
            meta = self._read_meta()
            head_at_start = str(meta.get("head_at_start") or "")
            if self.is_real_git and head_at_start and head_oid != head_at_start:
                # Real Git switched branches / moved HEAD underneath an active AI review:
                # clear the stale pre-checkout refs/ide/ai-base so diffs do not compute
                # against an old branch commit hash.
                head_changed = True
                self.accept_all()
                ai_active = False
                ai_review_reset = True
            else:
                try:
                    for item in self.diff_ai_review():
                        if item.externally_modified:
                            ext_paths.append(item.path)
                except ShadowGitError:
                    pass
        return RepoStateDelta(
            repo_kind_changed=changed,
            is_real_git=self.is_real_git,
            work_tree=self.work_tree,
            git_dir=self.git_dir,
            head_oid=head_oid,
            ai_review_active=ai_active,
            externally_modified_ai_paths=tuple(ext_paths),
            head_changed=head_changed,
            ai_review_reset=ai_review_reset,
        )

    @_synchronized
    def cleanup_temp_files(self) -> None:
        """Remove scratch temp index files on normal exit without discarding active reviews."""
        self.read_index.unlink(missing_ok=True)
        if not self.has_active_ai_review():
            self.temp_index.unlink(missing_ok=True)
            self.meta_path.unlink(missing_ok=True)


def _validate_branch_name(branch: str) -> str:
    clean = branch.strip()
    if (
        not clean
        or clean.startswith(("-", ".", "/"))
        or clean.endswith((".", "/", ".lock"))
        or ".." in clean
        or "@{" in clean
        or "//" in clean
        or any(ch.isspace() or ord(ch) < 32 or ch in "~^:?*[\\" for ch in clean)
    ):
        raise ShadowGitError(f"Invalid branch name: {branch!r}")
    return clean


def initialize_git_repository(
    workspace: str | Path,
    *,
    initial_branch: str = "main",
    create_initial_commit: bool = True,
    create_gitignore: bool = True,
) -> GitInitResult:
    """Explicitly initialize a real Git repository in ``workspace``.

    Only invoked when the user explicitly opts in via Initialize Git.
    Catches missing ``git`` executables, permission errors, and Git command
    failures and raises ``ShadowGitError`` with a user-facing message.
    """
    root = Path(workspace).expanduser().resolve()
    if not root.is_dir():
        raise ShadowGitError(f"Project directory does not exist: {root}")
    branch = _validate_branch_name(initial_branch)
    executable = shutil.which("git")
    if executable is None:
        raise ShadowGitError(
            "Git is not installed or not on PATH. Install Git and restart DataPug to initialize a repository."
        )

    base_args = [
        executable,
        "--no-pager",
        "--literal-pathspecs",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "submodule.recurse=false",
        "-c", "gc.auto=0",
        "-c", "maintenance.auto=false",
    ]
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
    )

    def _run(*args: str) -> tuple[int, str, str]:
        try:
            with subprocess.Popen(
                [*base_args, *args],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as proc:
                timed_out = False

                def _kill() -> None:
                    nonlocal timed_out
                    timed_out = True
                    proc.kill()

                timer = Timer(_GIT_TIMEOUT, _kill)
                timer.start()
                try:
                    out, err = proc.communicate()
                finally:
                    timer.cancel()
                if timed_out:
                    raise ShadowGitError("Git command timed out while initializing repository.")
                return (
                    proc.returncode,
                    out.decode("utf-8", errors="replace").strip(),
                    err.decode("utf-8", errors="replace").strip(),
                )
        except ShadowGitError:
            raise
        except OSError as exc:
            raise ShadowGitError(f"Could not execute Git: {exc}") from exc

    # Refuse to nest or re-initialize an existing repository.
    code, top, _ = _run("rev-parse", "--show-toplevel")
    if code == 0 and top:
        raise ShadowGitError(f"This project is already inside a Git repository ({top}).")

    # Initialize the repository on the requested branch (supporting Git < 2.28 fallback).
    code, _, err = _run("init", "-b", branch)
    if code != 0:
        if "unknown switch" in err.lower() or "usage:" in err.lower():
            code, _, err = _run("init")
            if code == 0:
                code, _, err = _run("symbolic-ref", "HEAD", f"refs/heads/{branch}")
        if code != 0:
            raise ShadowGitError(f"Could not initialize Git repository: {err or 'git init failed'}")

    created_gitignore = False
    gitignore_path = root / ".gitignore"
    if create_gitignore and not os.path.lexists(gitignore_path):
        try:
            gitignore_path.write_text(default_gitignore_text(), encoding="utf-8", newline="\n")
            created_gitignore = True
        except OSError as exc:
            raise ShadowGitError(f"Initialized .git, but could not create .gitignore: {exc}") from exc

    initial_commit: str | None = None
    used_fallback_author = False
    if create_initial_commit:
        # An existing .gitignore may not exclude private configuration. Use the same
        # explicit project file inventory as Add all, even without a .gitignore.
        from datapug.dbt import DbtError
        from datapug.dbt_git import git_pathspec_file, git_status, project_stage_paths

        try:
            status = git_status(root)
            if status is None:
                raise DbtError("Cannot inspect the new repository.")
            paths = project_stage_paths(status)
            if paths:
                with git_pathspec_file(paths) as spec:
                    code, _, err = _run("add", "-A", spec, "--pathspec-file-nul")
                if code:
                    raise DbtError(err or "git add failed")
        except (DbtError, OSError) as exc:
            raise ShadowGitError(f"Initialized .git, but could not stage project files: {exc}") from exc
        name_code, name_val, _ = _run("config", "--get", "user.name")
        email_code, email_val, _ = _run("config", "--get", "user.email")
        commit_args: list[str] = []
        if name_code != 0 or not name_val:
            commit_args.extend(["-c", "user.name=DataPug User"])
            used_fallback_author = True
        if email_code != 0 or not email_val:
            commit_args.extend(["-c", "user.email=user@datapug.local"])
            used_fallback_author = True
        commit_args.extend(["commit", "--allow-empty", "-m", "Initial commit"])
        code, _, err = _run(*commit_args)
        if code != 0:
            raise ShadowGitError(f"Initialized .git, but could not create initial commit: {err or 'git commit failed'}")
        hcode, hout, _ = _run("rev-parse", "HEAD")
        if hcode == 0 and hout:
            initial_commit = hout

    return GitInitResult(
        root=root,
        branch=branch,
        initial_commit=initial_commit,
        created_gitignore=created_gitignore,
        used_fallback_author=used_fallback_author,
    )
