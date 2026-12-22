"""Confined local filesystem guards, atomic file publication, and project error base."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import ntpath
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
from typing import Any

_FILE_LIMIT = 2 * 1024 * 1024
_TREE_LIMIT = 20_000
_EDITABLE = {".sql", ".yml", ".yaml", ".md", ".csv", ".py"}
_CONTROL_FILES = {".gitignore", ".dbtignore"}
_COMPANION_FILES = {
    ".sqlfluff", ".sqlfluffignore", "pyproject.toml",
    ".env.example", ".env.sample", ".env.template",
    "makefile", "gnumakefile", "justfile", ".justfile",
    ".pre-commit-config.yaml", ".datapug.toml",
}
_COMPANION_SUFFIXES = {".sh", ".bash", ".zsh", ".ps1", ".json"}
_REQUIREMENTS_RE = re.compile(r"^requirements(?:[._-][A-Za-z0-9._-]+)?\.txt$", re.IGNORECASE)
_SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".jks"}
_LOCKFILES = {"package-lock.json", "npm-shrinkwrap.json", "composer.lock", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock"}
_SECRET_COMPANION_RE = re.compile(
    r"(?:^|[._-])(?:secret|secrets|credential|credentials|password|passwords|token|tokens|apikey|api_key|private_key|service[-_]?account)(?:$|[._-])",
    re.IGNORECASE,
)
_EXCLUDED = {"profiles.yml", "profiles.yaml", ".npmrc", ".pypirc", ".netrc", ".env"}
_ENV_EXAMPLE_FILES = {".env.example", ".env.sample", ".env.template"}
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class ProjectError(ValueError):
    """An actionable project, Git, or file error, safe to show in forms and status surfaces."""

    def __init__(self, message: str, *, run_message: str = "", run_span: tuple[int, int] | None = None) -> None:
        super().__init__(message)
        # Unlike a project form, a Run status must not echo file paths, literals, or variable values.
        self.run_message = run_message
        self.run_span = run_span
        self.line_only = False
        self.expanded_location: tuple[int, int] | None = None


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _safe_root(value: str | Path) -> Path:
    if not str(value).strip():
        raise ProjectError("Choose a local project directory containing dbt_project.yml.")
    try:
        original = Path(value).expanduser()
    except RuntimeError as exc:
        raise ProjectError("Choose an existing local project directory.") from exc
    if ".." in original.parts:
        raise ProjectError("Project paths cannot contain '..' traversal.")
    root = original.absolute()
    if any(_linked(item) for item in (root, *root.parents)):
        raise ProjectError("Symlink/junction project paths are refused; choose the real directory.")
    if not root.is_dir():
        raise ProjectError(f"Project directory does not exist: {root}")
    return root.resolve()


def _relative(value: str) -> Path:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise ProjectError("Use a nonempty project-relative path with '/' separators.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ProjectError(f"Absolute paths and '..' traversal are refused: {value}")
    if any(ntpath.isreserved(part) for part in path.parts):
        raise ProjectError("Project paths cannot contain reserved names or control characters.")
    if any(part.lower() in {"profiles.yml", "profiles.yaml"} for part in path.parts):
        raise ProjectError("Credential profiles are not accessible as dbt project files.")
    return Path(*path.parts)


def _is_github_workflow(relative: Path) -> bool:
    return (
        len(relative.parts) == 3
        and relative.parts[0] == ".github"
        and relative.parts[1] == "workflows"
        and not relative.name.startswith(".")
        and relative.suffix.lower() in {".yml", ".yaml"}
    )


def _is_secret_file(relative: Path, *, companion: bool = False) -> bool:
    name = relative.name
    folded = name.casefold()
    if folded in _ENV_EXAMPLE_FILES:
        return False
    if folded in _LOCKFILES or relative.suffix.lower() == ".lock":
        return True
    if folded in _EXCLUDED or folded.startswith(".env.") or folded.startswith(("id_rsa", "id_ed25519")):
        return True
    if relative.suffix.lower() in _SECRET_SUFFIXES:
        return True
    if companion and _SECRET_COMPANION_RE.search(relative.stem):
        return True
    return False


def _is_companion_name(relative: Path) -> bool:
    if _is_github_workflow(relative):
        return True
    name = relative.name
    folded = name.casefold()
    if folded in _COMPANION_FILES or folded in _CONTROL_FILES:
        return True
    if _REQUIREMENTS_RE.fullmatch(name):
        return True
    if not name.startswith(".") and relative.suffix.lower() in _COMPANION_SUFFIXES:
        return True
    return False


def is_ai_candidate_path(relative: str) -> bool:
    """Fast path-only check mirroring editable authoring paths for in-memory draft lists."""
    try:
        rel = _relative(relative)
    except ProjectError:
        return False
    if _is_companion_name(rel) or _is_secret_file(rel, companion=False):
        return False
    return not rel.name.startswith(".") and rel.suffix.lower() in _EDITABLE


def file_revision(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _save_bytes(text: str, bom: bool) -> bytes:
    if not bom and text.startswith("\ufeff"):
        raise ProjectError("Remove the leading byte-order mark from the editor text before saving.")
    try:
        data = text.encode("utf-8-sig" if bom else "utf-8")
    except UnicodeError as exc:
        raise ProjectError("Save requires valid UTF-8 text.") from exc
    if len(data) > _FILE_LIMIT or _CONTROL_CHARS_RE.search(text):
        raise ProjectError("Save requires UTF-8 text of at most 2 MiB without control characters.")
    return data


def _stage_bytes(directory: Path, data: bytes, *, prefix: str) -> Path:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=prefix, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        return temp
    except OSError:
        if temp is not None:
            temp.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class ProjectFile:
    text: str
    revision: str  # Empty only for a file that hasn't been created yet.
    bom: bool = False


def _byte_revision(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _matches_snapshot(path: Path, relative: str, expected: ProjectFile | str) -> bool:
    # Git restores raw bytes (including BOMs and binary files), not editor text.
    if isinstance(expected, str):
        return _byte_revision(path) == expected
    return _FilePublisher._read_file(path, relative) == expected


def _same_entry(path: Path, expected: os.stat_result) -> bool:
    actual = path.lstat()
    # POSIX rename/link updates ctime; on Windows ctime can be the creation time.
    return (os.path.samestat(actual, expected) and actual.st_mode == expected.st_mode
            and actual.st_mtime_ns == expected.st_mtime_ns and actual.st_size == expected.st_size)


def _discard(held: Path, *, captured: bool = False) -> None:
    try:
        held.unlink(missing_ok=True)
        if captured:
            held.parent.rmdir()
    except OSError:
        pass  # A private staging artifact is not a public project input.


class _RecoveryError(ProjectError):
    """A failed publication retained private files whose paths must reach the caller."""


def _restore(project: _FilePublisher, relative: str, held: Path) -> None:
    """Restore only into a vacant name. On failure the private entry is recovery data."""
    try:
        _safe_root(project.root)
        target = project.editable_path(relative)
        project._path(held.parent.relative_to(project.root).as_posix())
        if os.name == "nt" and not stat.S_ISREG(held.lstat().st_mode):
            held.rename(target)  # Windows refuses occupied targets, including directories.
            held.parent.rmdir()
            return
        if held.is_symlink():
            os.link(held, target, follow_symlinks=False)
        else:
            os.link(held, target)  # POSIX rename would overwrite an occupied target.
        if not os.path.samestat(held.lstat(), target.lstat()):
            raise ProjectError(f"{relative} changed during restoration.")
        _discard(held, captured=True)
    except (ProjectError, OSError) as exc:
        raise _RecoveryError(f"Rollback incomplete: could not restore {relative}; inspect captured entry at "
                             f"{held.relative_to(project.root).as_posix()}: {exc}") from exc


def _capture(project: _FilePublisher, relative: str, expected: os.stat_result, before: ProjectFile | str) -> Path:
    _safe_root(project.root)
    path = project.editable_path(relative)
    private = Path(tempfile.mkdtemp(prefix=".datapug-recovery-", dir=path.parent))
    held = private / "captured"
    try:
        path.rename(held)  # Only the destination in this private directory is known vacant.
    except OSError:
        private.rmdir()
        raise
    try:
        if (not stat.S_ISREG(expected.st_mode) or not _same_entry(held, expected)
                or not _matches_snapshot(held, relative, before)):
            raise ProjectError(f"{relative} changed on disk during capture.")
    except (ProjectError, OSError):
        _restore(project, relative, held)
        raise
    return held


@dataclass(frozen=True)
class _Publication:
    relative: str
    original: Path | None
    staged: Path | None
    identity: os.stat_result | None
    after: ProjectFile | str | None

    def check(self, project: _FilePublisher) -> None:
        path = project.editable_path(self.relative)
        if self.after is None:
            if not os.path.lexists(path):
                return
        elif (self.identity is not None and _same_entry(path, self.identity)
              and _matches_snapshot(path, self.relative, self.after)
              and _same_entry(path, self.identity)):
            return
        raise ProjectError(f"{self.relative} changed on disk after publication.")

    def finish(self) -> None:
        if self.original is not None:
            _discard(self.original, captured=True)
        if self.staged is not None:
            _discard(self.staged)

    def rollback(self, project: _FilePublisher) -> None:
        held = None
        try:
            if self.after is not None:
                if self.identity is None:
                    raise ProjectError("Missing published file identity.")
                held = _capture(project, self.relative, self.identity, self.after)
            if self.original is not None:
                _restore(project, self.relative, self.original)
            elif os.path.lexists(project.editable_path(self.relative)):
                raise ProjectError("The path was recreated during rollback.")
        except (ProjectError, OSError) as exc:
            recovery = [p.relative_to(project.root).as_posix() for p in (self.original, held, self.staged)
                        if p is not None and os.path.lexists(p)]
            retained = " Retained: " + ", ".join(recovery) if recovery else ""
            raise ProjectError(f"{self.relative}: {exc}.{retained}") from exc
        if held is not None:
            _discard(held, captured=True)
        if self.staged is not None:
            _discard(self.staged)


def _rollback_files(project: _FilePublisher, published: list[_Publication]) -> list[str]:
    errors = []
    for change in reversed(published):
        try:
            change.rollback(project)
        except ProjectError as exc:
            errors.append(str(exc))
    return errors


class _FilePublisher:
    """Confined capture, exclusive publication and rollback, independent of dbt config."""

    config_error: str = ""

    def __init__(self, directory: str | Path) -> None:
        self.root = _safe_root(directory)

    def _path(self, relative: str) -> Path:
        path = self.root
        for part in _relative(relative).parts:
            path /= part
            if _linked(path):
                raise ProjectError(f"Symlink/junction paths are refused: {relative}")
        return path

    def editable_path(self, relative: str) -> Path:
        path = self._path(relative)
        if any(part.casefold() == ".git" for part in path.relative_to(self.root).parts):
            raise ProjectError(f"Cannot publish into Git metadata: {relative}")
        return path

    def _visible(self, path: Path) -> bool:
        relative = path.relative_to(self.root)
        if _is_github_workflow(relative):
            return True
        return not any(
            part.startswith(".") or part.casefold() in {"__pycache__", "node_modules", "venv"}
            for part in relative.parts[:-1]
        )

    def read(self, relative: str, *, missing: bool = False, compute_revision: bool = True) -> ProjectFile:
        return self._read_file(self.editable_path(relative), relative, missing=missing, compute_revision=compute_revision)

    @staticmethod
    def _read_file(path: Path, relative: str, *, missing: bool = False, compute_revision: bool = True) -> ProjectFile:
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise ProjectError(f"Not a regular file: {relative}")
            with path.open("rb") as handle:
                data = handle.read(_FILE_LIMIT + 1)
            if len(data) > _FILE_LIMIT:
                raise ProjectError(f"{relative} exceeds the 2 MiB editor limit.")
            text = data.decode("utf-8-sig")
        except FileNotFoundError as exc:
            if missing:
                return ProjectFile("", "")
            raise ProjectError(f"File not found: {relative}") from exc
        except (OSError, UnicodeError) as exc:
            raise ProjectError(f"Cannot read {relative} as UTF-8 text.") from exc
        if _CONTROL_CHARS_RE.search(text):
            raise ProjectError(f"Not an editable text file: {relative}")
        rev = file_revision(text) if compute_revision else ""
        return ProjectFile(text, rev, data.startswith(b"\xef\xbb\xbf"))

    def _identity(self, relative: str) -> os.stat_result | None:
        try:
            return self.editable_path(relative).lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ProjectError(f"Cannot inspect {relative} on disk.") from exc

    def _publish(self, relative: str, before: ProjectFile | str, after: ProjectFile | str | None, data: bytes | None,
                 identity: os.stat_result | None, *, mode: int | None = None) -> _Publication:
        """Capture the actual entry, then publish exclusively. Keep originals until commit."""
        path = self.editable_path(relative)
        staged = held = output_identity = None
        try:
            revision = before if isinstance(before, str) else before.revision
            if bool(revision) != (identity is not None):
                raise ProjectError(f"{relative} changed on disk before publication.")
            if data is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                staged = _stage_bytes(path.parent, data, prefix=".datapug-")
                if identity is not None:
                    mode = stat.S_IMODE(identity.st_mode)
                if mode is not None:
                    staged.chmod(mode)
                output_identity = staged.stat()
            _safe_root(self.root)
            if identity is not None:
                held = _capture(self, relative, identity, before)
            if staged is not None:
                os.link(staged, self.editable_path(relative))
            return _Publication(relative, held, staged, output_identity, after)
        except (ProjectError, OSError) as exc:
            try:
                if held is not None:
                    _restore(self, relative, held)
            except ProjectError as failure:
                locations = f" Proposed file retained at {staged.relative_to(self.root).as_posix()}." if staged else ""
                raise _RecoveryError(f"Could not save {relative}: {exc}. {failure}.{locations}") from exc
            if staged is not None:
                if isinstance(exc, ProjectError) and identity is not None:
                    raise _RecoveryError(f"{exc} Proposed file retained at {staged.relative_to(self.root).as_posix()}.") from exc
                _discard(staged)
            if isinstance(exc, _RecoveryError):
                raise
            raise ProjectError(f"Could not save {relative}: {exc}.") from exc


_project_files_opener: Callable[[Path], _FilePublisher] | None = None


def register_project_files_opener(opener: Callable[[Path], _FilePublisher] | None) -> None:
    """Register an extension's project-aware file opener (e.g. DbtFiles)."""
    global _project_files_opener
    _project_files_opener = opener


def open_project_files(directory: str | Path, *, require_project: bool = False) -> _FilePublisher | None:
    """Open a project directory with the registered extension opener, or fall back to _FilePublisher."""
    root = Path(directory)
    if _project_files_opener is None and os.path.lexists(root / "dbt_project.yml"):
        try:
            from datapug.extensions import ensure_extensions_loaded
            ensure_extensions_loaded()
        except ImportError:
            pass
    if _project_files_opener is not None:
        return _project_files_opener(root)
    if require_project:
        return _FilePublisher(root)
    return None
