"""Create new editable dbt project files without replacing files or open drafts."""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from datapug_dbt.dbt import DbtError, _relative, _safe_root
from datapug_dbt.dbt_files import (
    DbtFile, DbtFiles, _TREE_LIMIT, _is_companion_name, _is_github_workflow, _is_secret_file,
)
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_index import _yaml_document, reserved_test_directory

_MODEL_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}")
_MODEL_SUFFIXES = {".sql", ".py"}
_PROPERTIES_LIMIT = 16 * 1024 * 1024


ArtifactKind = Literal["test", "macro"]
FolderKind = ArtifactKind | Literal["model", "analysis", "snapshot", "seed"]
ARTIFACT_ROOTS: dict[FolderKind, tuple[str, str]] = {
    "model": ("model-paths", "models"), "test": ("test-paths", "tests"), "macro": ("macro-paths", "macros"),
    "analysis": ("analysis-paths", "analyses"), "snapshot": ("snapshot-paths", "snapshots"),
    "seed": ("seed-paths", "seeds"),
}
_ALTERNATE_SUFFIXES = {"seed": (".csv",), "snapshot": (".sql", ".yml", ".yaml")}


@dataclass(frozen=True)
class ArtifactFolder:
    kind: FolderKind
    path: Path  # Project-relative, never an absolute filesystem target.

    @property
    def ai_kind(self) -> ArtifactKind | None:
        return self.kind if self.kind in ("test", "macro") else None

    def destination(self, project: DbtFiles, name: Path) -> Path:
        suffixes = _ALTERNATE_SUFFIXES.get(self.kind, (".sql",))
        suffix = name.suffix.lower() or suffixes[0]
        if suffix not in suffixes:
            raise DbtError(f"Choose a {' or '.join(suffixes)} filename for the new {self.kind}.")
        roots = project.directories(*ARTIFACT_ROOTS[self.kind])
        if not any(self.path.is_relative_to(root.relative_to(project.root)) for root in roots):
            raise DbtError(f"The selected folder is no longer under a configured {self.kind} path.")
        path = self.path / name.with_suffix(suffix)
        if self.kind == "test" and reserved_test_directory((project.root / path).parent, roots):
            raise DbtError("dbt does not discover singular tests under generic/ or fixtures/. Choose another folder.")
        return path


def _check_models(project: DbtFiles, roots: tuple[Path, ...], name: str, ignored: DbtIgnore,
                  *, published: str | None = None) -> None:
    properties = []
    for relative in project.paths(ignore_directory=ignored.git_ignored):
        path = project.root / relative
        if relative == published or not any(root in path.parents for root in roots) or ignored.match_file(relative):
            continue
        suffix = path.suffix.lower()
        if suffix in _MODEL_SUFFIXES and path.stem.casefold() == name.casefold():
            raise DbtError(f"Model {name!r} already exists: {relative}.")
        if suffix in {".yml", ".yaml"}:
            properties.append(relative)

    # A versioned model's logical ref() name can differ from every file stem.
    size = 0
    for relative in properties:
        text = project.read(relative).text
        size += len(text.encode("utf-8"))
        if size > _PROPERTIES_LIMIT:
            raise DbtError("Model properties exceed the 16 MiB limit for checking model names.")
        if not text.strip():
            continue
        try:
            data, _ = _yaml_document(text, relative)
        except DbtError:
            # A YAML parser error can echo unrelated project contents into the chat.
            raise DbtError(f"Cannot check model names in {relative}. Fix its YAML before creating the model.") from None
        models = data.get("models")
        for item in models if isinstance(models, list) else ():
            if (isinstance(item, dict) and item.get("versions") and isinstance(item.get("name"), str)
                    and item["name"].casefold() == name.casefold()):
                raise DbtError(f"Versioned model {name!r} already exists: {relative}.")


def _check_new_name(project: DbtFiles, path: Path, roots: tuple[Path, ...], ignored: DbtIgnore,
                    occupied: Iterable[str], *, is_model: bool) -> None:
    relative = path.as_posix()
    if is_model and not _MODEL_NAME.fullmatch(path.stem):
        raise DbtError("Use letters, digits and underscores for a model name, starting with a letter or underscore.")
    folded = Path(relative.casefold())
    for count, value in enumerate(occupied, start=1):
        if count > _TREE_LIMIT:
            raise DbtError("Too many open project files to check for conflicts.")
        other = _relative(value)
        other_folded = Path(other.as_posix().casefold())
        if folded.is_relative_to(other_folded) or other_folded.is_relative_to(folded):
            raise DbtError(f"{relative} conflicts with an open project page: {value}.")
        if (is_model and other.suffix.lower() in _MODEL_SUFFIXES and other.stem.casefold() == path.stem.casefold()
                and any(root in (project.root / other).parents for root in roots)):
            raise DbtError(f"A model named {path.stem!r} already has an open page: {value}.")
    if is_model:
        _check_models(project, roots, path.stem, ignored)


def _create_path(destination: str, *, allow_companions: bool = False) -> Path:
    path = _relative(destination)
    if path.as_posix() != destination or not path.name:
        raise DbtError("Choose a project-relative file without dot, hidden, or empty path components.")
    if any(part.startswith(".") for part in path.parts):
        allowed_dot_companion = (
            allow_companions
            and not any(part in {".", ".."} for part in path.parts)
            and _is_companion_name(path)
            and not _is_secret_file(path, companion=True)
            and (_is_github_workflow(path) or not any(part.startswith(".") for part in path.parts[:-1]))
        )
        if not allowed_dot_companion:
            raise DbtError("Choose a project-relative file without dot, hidden, or empty path components.")
    return path


def _model_path(path: Path, project: DbtFiles, roots: tuple[Path, ...], subfolders: bool,
                folder: ArtifactFolder | None) -> Path:
    rooted = any((project.root / path).is_relative_to(root) for root in roots)
    if folder is not None:
        if rooted:
            if folder.path not in path.parents:
                raise DbtError("Create the model in the selected folder.")
            path = path.relative_to(folder.path)
        return folder.destination(project, path)
    if len(path.parts) == 1 or (subfolders and not rooted):
        path = roots[0].relative_to(project.root) / path
    if not path.suffix:
        path = path.with_suffix(".sql")
    if path.suffix.lower() != ".sql":
        raise DbtError("Choose a .sql filename for the new model.")
    return path


def project_file_destination(project: DbtFiles, destination: str, *, model: bool, occupied: Iterable[str] = (),
                             model_subfolders: bool = False, requested_model: str | None = None,
                             folder: ArtifactFolder | None = None, allow_companions: bool = False) -> str:
    """Resolve a create-only path; compare any named model request before checking for collisions."""
    _safe_root(project.root)
    path = _create_path(destination, allow_companions=allow_companions and not model and folder is None)
    if folder is not None and not model:
        path = folder.destination(project, path)

    if project.config_error and (model or path.suffix.lower() in _MODEL_SUFFIXES):
        raise DbtError("Fix dbt_project.yml before creating a model or SQL file.")
    roots = project.directories("model-paths", "models") if model or path.suffix.lower() in _MODEL_SUFFIXES else ()
    if model:
        path = _model_path(path, project, roots, model_subfolders, folder)
        if requested_model and requested_model != destination:
            expected = _model_path(_create_path(requested_model), project, roots, model_subfolders, folder)
            if expected.as_posix() != path.as_posix():
                raise DbtError("Use the model name or path requested by the user.")
    relative = path.as_posix()
    if not allow_companions and project.is_companion_path(relative):
        raise DbtError(f"Companion or CI configuration files cannot be created here: {relative}.")
    absolute = project.editable_path(relative)
    under_models = any(root in absolute.parents for root in roots)
    if model and not under_models:
        raise DbtError("Create the model under a configured model-path.")
    is_model = under_models and path.suffix.lower() in _MODEL_SUFFIXES
    ignored = DbtIgnore(project)
    if ignored.match_file(relative):
        raise DbtError(f"Project ignore rules exclude {relative}.")
    if absolute.exists():
        raise DbtError(f"{relative} already exists; nothing was overwritten.")

    _check_new_name(project, path, roots, ignored, occupied, is_model=is_model)
    return relative


def singular_test_destination(project: DbtFiles, destination: str) -> str:
    path = _create_path(destination)
    if path.suffix.lower() not in {"", ".sql"} or not _MODEL_NAME.fullmatch(path.stem):
        raise DbtError("Use a .sql test filename with letters, digits and underscores.")
    roots = tuple(root.relative_to(project.root) for root in project.directories(*ARTIFACT_ROOTS['test']))
    if len(path.parts) == 1:
        project.test_file(path.stem)  # Preserve the cross-root bare-name collision check.
    root = next((r for r in roots if r in path.parents), roots[0])
    name = path.relative_to(root) if root in path.parents else path
    return project_file_destination(project, name.as_posix(), model=False, folder=ArtifactFolder('test', root))


def create_project_file(project: DbtFiles, destination: str, text: str, *, model: bool,
                        occupied: Iterable[str] = (), folder: ArtifactFolder | None = None,
                        reviewed_path: str | None = None, allow_companions: bool = False) -> tuple[str, DbtFile]:
    """Publish a new file and return its canonical editor path and saved revision."""
    relative = project_file_destination(project, destination, model=model, occupied=occupied,
                                        model_subfolders=model, folder=folder, allow_companions=allow_companions)
    if reviewed_path is not None and relative != reviewed_path:
        raise DbtError("The project destination changed. Generate a new draft for the intended path.")
    return relative, project.save(relative, text, expected="")
