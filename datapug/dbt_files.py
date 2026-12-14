"""Confined, source-agnostic access to the editable files in a dbt project."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from datapug.dbt import DbtError, _SAFE_LOADER, _UniqueLoader, _call, _expression_end, _linked, _relative, _safe_root, _yaml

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
_REFERENCE = re.compile(r"\{\{(-)?\s*(?:ref|source)\s*\(")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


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
    """Fast path-only check mirroring DbtFiles.is_ai_readable for in-memory draft lists."""
    try:
        rel = _relative(relative)
    except DbtError:
        return False
    if _is_companion_name(rel) or _is_secret_file(rel, companion=False):
        return False
    return not rel.name.startswith(".") and rel.suffix.lower() in _EDITABLE


def file_revision(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _save_bytes(text: str, bom: bool) -> bytes:
    if not bom and text.startswith("\ufeff"):
        raise DbtError("Remove the leading byte-order mark from the editor text before saving.")
    try:
        data = text.encode("utf-8-sig" if bom else "utf-8")
    except UnicodeError as exc:
        raise DbtError("Save requires valid UTF-8 text.") from exc
    if len(data) > _FILE_LIMIT or _CONTROL_CHARS_RE.search(text):
        raise DbtError("Save requires UTF-8 text of at most 2 MiB without control characters.")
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
class DbtFile:
    text: str
    revision: str  # Empty only for a file that hasn't been created yet.
    bom: bool = False


def _byte_revision(path: Path) -> str:
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def _matches_snapshot(path: Path, relative: str, expected: DbtFile | str) -> bool:
    # Git restores raw bytes (including BOMs and binary files), not editor text.
    if isinstance(expected, str):
        return _byte_revision(path) == expected
    return DbtFiles._read_file(path, relative) == expected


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


class _RecoveryError(DbtError):
    """A failed publication retained private files whose paths must reach the caller."""


def _restore(project: _FilePublisher, relative: str, held: Path) -> None:
    """Restore only into a vacant name. On failure the private entry is recovery data."""
    try:
        _safe_root(project.root)
        target = project.editable_path(relative)
        project._path(held.parent.relative_to(project.root).as_posix())
        if os.name == 'nt' and not stat.S_ISREG(held.lstat().st_mode):
            held.rename(target)  # Windows refuses occupied targets, including directories.
            held.parent.rmdir()
            return
        if held.is_symlink():
            os.link(held, target, follow_symlinks=False)
        else:
            os.link(held, target)  # POSIX rename would overwrite an occupied target.
        if not os.path.samestat(held.lstat(), target.lstat()):
            raise DbtError(f'{relative} changed during restoration.')
        _discard(held, captured=True)
    except (DbtError, OSError) as exc:
        raise _RecoveryError(f'Rollback incomplete: could not restore {relative}; inspect captured entry at '
                             f'{held.relative_to(project.root).as_posix()}: {exc}') from exc


def _capture(project: _FilePublisher, relative: str, expected: os.stat_result, before: DbtFile | str) -> Path:
    _safe_root(project.root)
    path = project.editable_path(relative)
    private = Path(tempfile.mkdtemp(prefix='.datapug-recovery-', dir=path.parent))
    held = private / 'captured'
    try:
        path.rename(held)  # Only the destination in this private directory is known vacant.
    except OSError:
        private.rmdir()
        raise
    try:
        if (not stat.S_ISREG(expected.st_mode) or not _same_entry(held, expected)
                or not _matches_snapshot(held, relative, before)):
            raise DbtError(f'{relative} changed on disk during capture.')
    except (DbtError, OSError):
        _restore(project, relative, held)
        raise
    return held


@dataclass(frozen=True)
class _Publication:
    relative: str
    original: Path | None
    staged: Path | None
    identity: os.stat_result | None
    after: DbtFile | str | None

    def check(self, project: _FilePublisher) -> None:
        path = project.editable_path(self.relative)
        if self.after is None:
            if not os.path.lexists(path):
                return
        elif (self.identity is not None and _same_entry(path, self.identity)
              and _matches_snapshot(path, self.relative, self.after)
              and _same_entry(path, self.identity)):
            return
        raise DbtError(f'{self.relative} changed on disk after publication.')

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
                    raise DbtError('Missing published file identity.')
                held = _capture(project, self.relative, self.identity, self.after)
            if self.original is not None:
                _restore(project, self.relative, self.original)
            elif os.path.lexists(project.editable_path(self.relative)):
                raise DbtError('The path was recreated during rollback.')
        except (DbtError, OSError) as exc:
            recovery = [p.relative_to(project.root).as_posix() for p in (self.original, held, self.staged)
                        if p is not None and os.path.lexists(p)]
            retained = ' Retained: ' + ', '.join(recovery) if recovery else ''
            raise DbtError(f'{self.relative}: {exc}.{retained}') from exc
        if held is not None:
            _discard(held, captured=True)
        if self.staged is not None:
            _discard(self.staged)


def _rollback_files(project: _FilePublisher, published: list[_Publication]) -> list[str]:
    errors = []
    for change in reversed(published):
        try:
            change.rollback(project)
        except DbtError as exc:
            errors.append(str(exc))
    return errors


@dataclass(frozen=True)
class DbtModel:
    path: str
    name: str
    properties: str
    row: int = 0
    version: str = ""


class _FilePublisher:
    """Confined capture, exclusive publication and rollback, independent of dbt config."""

    def __init__(self, directory: str | Path) -> None:
        self.root = _safe_root(directory)

    def _path(self, relative: str) -> Path:
        path = self.root
        for part in _relative(relative).parts:
            path /= part
            if _linked(path):
                raise DbtError(f"Symlink/junction paths are refused: {relative}")
        return path

    def editable_path(self, relative: str) -> Path:
        path = self._path(relative)
        if any(part.casefold() == '.git' for part in path.relative_to(self.root).parts):
            raise DbtError(f'Cannot publish into Git metadata: {relative}')
        return path

    def _identity(self, relative: str) -> os.stat_result | None:
        try:
            return self.editable_path(relative).lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise DbtError(f'Cannot inspect {relative} on disk.') from exc

    def _publish(self, relative: str, before: DbtFile | str, after: DbtFile | str | None, data: bytes | None,
                 identity: os.stat_result | None, *, mode: int | None = None) -> _Publication:
        """Capture the actual entry, then publish exclusively. Keep originals until commit."""
        path = self.editable_path(relative)
        staged = held = output_identity = None
        try:
            revision = before if isinstance(before, str) else before.revision
            if bool(revision) != (identity is not None):
                raise DbtError(f'{relative} changed on disk before publication.')
            if data is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                staged = _stage_bytes(path.parent, data, prefix='.datapug-')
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
        except (DbtError, OSError) as exc:
            try:
                if held is not None:
                    _restore(self, relative, held)
            except DbtError as failure:
                locations = f' Proposed file retained at {staged.relative_to(self.root).as_posix()}.' if staged else ''
                raise _RecoveryError(f'Could not save {relative}: {exc}. {failure}.{locations}') from exc
            if staged is not None:
                if isinstance(exc, DbtError) and identity is not None:
                    raise _RecoveryError(f'{exc} Proposed file retained at {staged.relative_to(self.root).as_posix()}.') from exc
                _discard(staged)
            if isinstance(exc, _RecoveryError):
                raise
            raise DbtError(f'Could not save {relative}: {exc}.') from exc


class DbtFiles(_FilePublisher):
    """Opening broken YAML must not require a valid conversion/manifest index."""

    def __init__(self, directory: str | Path) -> None:
        super().__init__(directory)
        try:
            project = self.read("dbt_project.yml")
        except DbtError as exc:
            raise DbtError("Open the directory containing dbt_project.yml. " + str(exc)) from exc
        self.config_revision = project.revision
        self.config_error = ""
        try:
            self.config = _yaml(project.text, self.root / "dbt_project.yml")
        except DbtError as exc:
            self.config, self.config_error = {}, str(exc)
        self.name = self.config.get("name", "")
        self.excluded = {Path(".git"), Path("target"), Path("logs"), Path("dbt_packages"), Path("dbt_modules")}
        for key in ("target-path", "log-path", "packages-install-path"):
            if key in self.config:
                try:
                    self.excluded.add(_relative(self.config[key]))
                except DbtError:
                    pass  # Still allow the project file to be repaired in the editor.

    def _visible(self, path: Path) -> bool:
        relative = path.relative_to(self.root)
        if _is_github_workflow(relative):
            return not any(relative.is_relative_to(excluded) for excluded in self.excluded)
        return not (any(part.startswith(".") or part.casefold() in {"__pycache__", "node_modules", "venv"}
                        for part in relative.parts[:-1]) or any(
            relative.is_relative_to(excluded) for excluded in self.excluded
        ))

    def is_companion_path(self, relative: str) -> bool:
        """True for UI-editable companion config/CI/script files that stay isolated from AI context."""
        try:
            rel = _relative(relative)
        except DbtError:
            return False
        return _is_companion_name(rel)

    def is_ai_readable(self, relative: str) -> bool:
        """True only for core dbt-authoring files allowed into AI context (never companion configs/secrets)."""
        try:
            path = self.editable_path(relative)
        except DbtError:
            return False
        rel = path.relative_to(self.root)
        if _is_companion_name(rel):
            return False
        return not rel.name.startswith(".") and rel.suffix.lower() in _EDITABLE

    def editable_path(self, relative: str) -> Path:
        path = self._path(relative)
        rel = path.relative_to(self.root)
        companion = _is_companion_name(rel)
        if _is_secret_file(rel, companion=companion):
            raise DbtError(f"Not an editable dbt project file: {relative}")
        if _is_github_workflow(rel):
            if not self._visible(path):
                raise DbtError(f"Not an editable dbt project file: {relative}")
            return path
        if (not companion and (rel.name.startswith(".") or rel.suffix.lower() not in _EDITABLE)
                or not (relative == "dbt_project.yml" or self._visible(path))):
            raise DbtError(f"Not an editable dbt project file: {relative}")
        return path

    def paths(self, *, ignore_directory: Callable[[str], bool] | None = None,
              folders_out: set[Path] | None = None,
              include_companions: bool = True) -> tuple[str, ...]:
        """List editable paths, optionally collecting visible project-relative folders in the same walk."""
        paths = []
        visited = 0
        try:
            for directory, folders, files in self.root.walk(follow_symlinks=False):
                visited += len(files) + len(folders)
                if visited > _TREE_LIMIT:
                    raise DbtError(f"The project exceeds the explorer's {_TREE_LIMIT:,}-entry limit.")
                parent = directory.relative_to(self.root)
                kept_folders = []
                for name in sorted(folders):
                    child = directory / name
                    if _linked(child):
                        continue
                    rel_dir = (parent / name).as_posix() + "/"
                    if ignore_directory and ignore_directory(rel_dir):
                        continue
                    # Explicitly allow .github/workflows without exposing arbitrary dot-directories.
                    if parent == Path(".") and name == ".github":
                        if include_companions and (child / "workflows").is_dir() and not _linked(child / "workflows"):
                            kept_folders.append(name)
                        continue
                    if parent == Path(".github"):
                        if include_companions and name == "workflows":
                            kept_folders.append(name)
                        continue
                    if not name.startswith(".") and self._visible(child / "_"):
                        kept_folders.append(name)
                folders[:] = kept_folders
                if folders_out is not None:
                    folders_out.update(parent / name for name in folders if name != ".github")
                in_workflows = parent == Path(".github/workflows")
                for name in files:
                    rel = parent / name
                    if in_workflows:
                        if not include_companions or name.startswith(".") or rel.suffix.lower() not in {".yml", ".yaml"}:
                            continue
                        if _is_secret_file(rel, companion=True):
                            continue
                    else:
                        companion = _is_companion_name(rel)
                        if not include_companions and companion:
                            continue
                        if _is_secret_file(rel, companion=companion):
                            continue
                        if not companion and (name.startswith(".") or rel.suffix.lower() not in _EDITABLE):
                            continue
                    path = directory / name
                    try:
                        info = path.lstat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or _linked(path):
                        continue
                    relative = rel.as_posix()
                    if relative != "dbt_project.yml" and not self._visible(path):
                        continue
                    paths.append(relative)
        except OSError as exc:
            raise DbtError("Cannot list files in the dbt project.") from exc
        return tuple(sorted(paths, key=str.casefold))

    def ai_paths(self, *, ignore_directory: Callable[[str], bool] | None = None) -> tuple[str, ...]:
        """List only core dbt-authoring files eligible for AI context (excludes companion configs/scripts)."""
        return self.paths(ignore_directory=ignore_directory, include_companions=False)

    def read(self, relative: str, *, missing: bool = False, compute_revision: bool = True) -> DbtFile:
        return self._read_file(self.editable_path(relative), relative, missing=missing, compute_revision=compute_revision)

    @staticmethod
    def _read_file(path: Path, relative: str, *, missing: bool = False, compute_revision: bool = True) -> DbtFile:
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise DbtError(f"Not a regular file: {relative}")
            with path.open("rb") as handle:
                data = handle.read(_FILE_LIMIT + 1)
            if len(data) > _FILE_LIMIT:
                raise DbtError(f"{relative} exceeds the 2 MiB editor limit.")
            text = data.decode("utf-8-sig")
        except FileNotFoundError as exc:
            if missing:
                return DbtFile("", "")
            raise DbtError(f"File not found: {relative}") from exc
        except (OSError, UnicodeError) as exc:
            raise DbtError(f"Cannot read {relative} as UTF-8 text.") from exc
        if _CONTROL_CHARS_RE.search(text):
            raise DbtError(f"Not an editable text file: {relative}")
        rev = file_revision(text) if compute_revision else ""
        return DbtFile(text, rev, data.startswith(b"\xef\xbb\xbf"))

    def save(self, relative: str, text: str, expected: str) -> DbtFile:
        """Publish a draft without overwriting an external editor's intervening save."""
        identity = self._identity(relative)
        before = self.read(relative, missing=True)
        if before.revision != expected:
            raise DbtError(f"{relative} changed on disk. Review Git Diff or reload before saving.")
        if before.revision and text == before.text:
            return before
        after = DbtFile(text, file_revision(text), before.bom)
        change = self._publish(relative, before, after, _save_bytes(text, before.bom), identity)
        try:
            change.check(self)
        except (DbtError, OSError) as exc:
            change.rollback(self)
            raise DbtError(f'{relative} changed on disk during publication.') from exc
        change.finish()
        return after

    def directories(self, key: str, default: str) -> tuple[Path, ...]:
        if self.config_error:
            raise DbtError(self.config_error)
        paths = self.config.get(key, [default])
        if not isinstance(paths, list) or not paths:
            raise DbtError(f"{key} must be a nonempty list of relative directories.")
        return tuple(self._path(value) for value in paths)

    def test_file(self, name: str) -> str:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", name):
            raise DbtError("Name a test with letters, digits and underscores, starting with a letter or underscore.")
        roots = self.directories("test-paths", "tests")
        if any(self.read((root / f"{name}.sql").relative_to(self.root).as_posix(), missing=True).revision for root in roots):
            raise DbtError(f"A dbt test named {name!r} already exists at that path.")
        return (roots[0] / f"{name}.sql").relative_to(self.root).as_posix()

    def _models(self, *, ignore_directory: Callable[[str], bool] | None = None) -> tuple[list[str], list[str]]:
        roots = self.directories("model-paths", "models")
        paths = [path for path in self.ai_paths(ignore_directory=ignore_directory)
                 if any((self.root / path).is_relative_to(root) for root in roots)]
        return ([path for path in paths if Path(path).suffix.lower() in {".sql", ".py"}],
                [path for path in paths if Path(path).suffix.lower() in {".yml", ".yaml"}])

    def models(self, *, ignore_directory: Callable[[str], bool] | None = None) -> tuple[str, ...]:
        return tuple(self._models(ignore_directory=ignore_directory)[0])

    def _properties(self, paths: list[str], drafts: dict[str, str]):
        for path in sorted(set(paths) | set(drafts)):
            if Path(path).suffix.lower() not in {".yml", ".yaml"} or not self.is_ai_readable(path):
                continue
            try:
                text = drafts[path] if path in drafts else self.read(path, compute_revision=False).text
                loader = _UniqueLoader(text)
                try:
                    node = loader.get_single_node()
                    data = loader.construct_document(node) if node is not None else None
                finally:
                    loader.dispose()
                if not isinstance(data, dict):
                    continue
            except (DbtError, yaml.YAMLError, RecursionError, TypeError, ValueError, OverflowError, LookupError, AttributeError):
                # A malformed neighbor must not block navigation in the rest of the project.
                continue
            yield path, data, node

    @staticmethod
    def _entries(value: object, key: str) -> list[dict]:
        items = value.get(key) if isinstance(value, dict) else None
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    @staticmethod
    def _row(node: yaml.Node | None, group: str, index: int) -> int:
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode) and key.value == group and isinstance(value, yaml.SequenceNode):
                    return value.value[index].start_mark.line if index < len(value.value) else 0
        return 0

    def model(self, path: str, drafts: dict[str, str] | None = None) -> DbtModel | None:
        """Map a model filename (including defined_in/default version names) to its YAML entry."""
        models, files = self._models()
        if path not in models:
            return None
        stem = Path(path).stem
        matches = []
        for properties, data, node in self._properties(files, drafts or {}):
            entries = data.get("models")
            for index, entry in enumerate(entries if isinstance(entries, list) else []):
                name = entry.get("name") if isinstance(entry, dict) else None
                if not isinstance(name, str):
                    continue
                row = self._row(node, "models", index)
                versions = self._entries(entry, "versions")
                if versions:
                    for version in versions:
                        number = version.get("v")
                        defined = version.get("defined_in", f"{name}_v{number}")
                        if number is not None and isinstance(defined, str) and Path(defined).stem == stem:
                            matches.append(DbtModel(path, name, properties, row, str(number)))
                elif name == stem:
                    matches.append(DbtModel(path, name, properties, row))
        if len(matches) > 1:
            raise DbtError(f"Multiple YAML entries describe {path}; resolve the ambiguity first.")
        if matches:
            return matches[0]
        if sum(Path(other).stem == stem for other in models) > 1:
            raise DbtError(f"Multiple models use the name {stem!r}; rename them before adding properties.")
        sibling = Path(path).with_suffix(".yaml").as_posix()
        properties = sibling if sibling in files or sibling in (drafts or {}) else Path(path).with_suffix(".yml").as_posix()
        return DbtModel(path, stem, properties)

    def resource_properties(self, relative: str, document: str, drafts: dict[str, str]) -> tuple[str, int] | None:
        """Look up properties for a non-model SQL resource by dbt's resource name."""
        path = self.editable_path(relative)
        groups = []
        names = {path.stem}
        for key, default, group, tag in (
            ("snapshot-paths", "snapshots", "snapshots", "snapshot"),
            ("macro-paths", "macros", "macros", "macro"),
            ("analysis-paths", "analyses", "analyses", None),
            ("test-paths", "tests", "data_tests", None),
        ):
            roots = self.config.get(key, [default])
            if not roots or not any(path.is_relative_to(root) for root in self.directories(key, default)):
                continue
            groups.append(group)
            if group == "data_tests":
                groups.append("tests")
            if tag:
                names.update(re.findall(r"\{%-?\s*" + tag + r"\s+([A-Za-z_]\w*)", document))
        if not groups:
            return None
        matches = {}
        for candidate, data, node in self._properties(list(self.ai_paths()), drafts):
            for group in groups:
                entries = data.get(group)
                for index, item in enumerate(entries if isinstance(entries, list) else []):
                    name = item.get("name") if isinstance(item, dict) else None
                    if isinstance(name, str) and name in names:
                        matches.setdefault(candidate, self._row(node, group, index))
        if len(matches) > 1:
            raise DbtError(f"Multiple YAML files describe {relative}; choose the file in the explorer.")
        return next(iter(matches.items()), None)

    def definition(self, kind: str, args: list, kwargs: dict,
                   drafts: dict[str, str] | None = None) -> tuple[str, int]:
        models, files = self._models()
        if kind == "source":
            if len(args) != 2 or kwargs or not all(isinstance(value, str) for value in args):
                raise DbtError("source() requires two literal names.")
            matches = []
            for path, data, node in self._properties(files, drafts or {}):
                entries = data.get("sources")
                for index, source in enumerate(entries if isinstance(entries, list) else []):
                    if (isinstance(source, dict) and source.get("name") == args[0] and
                            any(table.get("name") == args[1] for table in self._entries(source, "tables"))):
                        matches.append((path, self._row(node, "sources", index)))
        else:
            if (len(args) not in {1, 2} or not all(isinstance(value, str) for value in args)
                    or len(kwargs) > 1 or set(kwargs) - {"v", "version"}):
                raise DbtError("ref() requires literal model/package names and optional version=.")
            if len(args) == 2 and args[0] != self.name:
                raise DbtError("Open the referenced package as its own dbt project to navigate its files.")
            name = args[-1]
            requested = kwargs.get("version", kwargs.get("v"))
            stems = {name} if requested is None else set()
            for _, data, _ in self._properties(files, drafts or {}):
                for entry in self._entries(data, "models"):
                    versions = self._entries(entry, "versions")
                    if entry.get("name") != name or not versions:
                        continue
                    latest = entry.get("latest_version")
                    if latest is None:
                        numbers = [v for item in versions if (v := item.get("v")) is not None]
                        try:
                            latest = max(numbers, key=float)
                        except (ValueError, TypeError):
                            pass  # A nonnumeric version needs an explicit latest_version.
                    version = str(requested if requested is not None else latest)
                    stems.discard(name)
                    for item in versions:
                        if str(item.get("v")) == version:
                            defined = item.get("defined_in", f"{name}_v{version}")
                            if isinstance(defined, str):
                                stems.add(defined.removesuffix(".sql").removesuffix(".py"))
            matches = [(path, 0) for path in models if Path(path).stem in stems]
        if len(matches) != 1:
            reason = "Multiple definitions" if matches else "No local definition"
            raise DbtError(f"{reason} for {kind}{tuple(args)!r} in this dbt project.")
        return matches[0]


def reference_at(text: str, offset: int) -> tuple[str, list, dict] | None:
    """Find a literal Jinja ref/source under the cursor without evaluating templates."""
    for match in _REFERENCE.finditer(text):
        if match.start() > offset:
            break
        try:
            start = match.start() + (3 if match[1] else 2)
            end = _expression_end(text, start)
            if offset < end + 2:
                return _call(text[start:end].rstrip().removesuffix("-"))
        except DbtError:
            if offset < match.end():
                raise
    return None
