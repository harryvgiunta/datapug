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

from datapug_dbt.dbt import DbtError, _SAFE_LOADER, _UniqueLoader, _call, _expression_end, _linked, _relative, _safe_root, _yaml
from datapug.fs import (
    _COMPANION_FILES,
    _COMPANION_SUFFIXES,
    _CONTROL_CHARS_RE,
    _CONTROL_FILES,
    _EDITABLE,
    _ENV_EXAMPLE_FILES,
    _EXCLUDED,
    _FILE_LIMIT,
    _LOCKFILES,
    _REQUIREMENTS_RE,
    _SECRET_COMPANION_RE,
    _SECRET_SUFFIXES,
    _TREE_LIMIT,
    ProjectFile as DbtFile,
    _FilePublisher,
    _Publication,
    _RecoveryError,
    _byte_revision,
    _capture,
    _discard,
    _is_companion_name,
    _is_github_workflow,
    _is_secret_file,
    _matches_snapshot,
    _restore,
    _rollback_files,
    _same_entry,
    _save_bytes,
    _stage_bytes,
    file_revision,
    is_ai_candidate_path,
    register_project_files_opener,
)

_REFERENCE = re.compile(r"\{\{(-)?\s*(?:ref|source)\s*\(")


@dataclass(frozen=True)
class DbtModel:
    path: str
    name: str
    properties: str
    row: int = 0
    version: str = ""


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


register_project_files_opener(DbtFiles)
