"""Reviewed, create-only directory moves of editable dbt project files."""
from __future__ import annotations

import os
import tempfile
from collections.abc import Collection
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from datapug_dbt.dbt import DbtError, _relative, _safe_root
from datapug_dbt.dbt_create import _MODEL_SUFFIXES, _check_models, _check_new_name
from datapug_dbt.dbt_files import DbtFile, DbtFiles
from datapug_dbt.dbt_ignore import DbtIgnore

_FIXED = {"dbt_project.yml", "packages.yml", "dependencies.yml", "package-lock.yml", "selectors.yml"}


@dataclass(frozen=True)
class DbtFileMove:
    source: str
    destination: str
    before: DbtFile
    root: Path
    _model: bool
    _enters_model_scope: bool
    _stamp: tuple[int, ...]


def _canonical(value: str) -> Path:
    path = _relative(value)
    if path.as_posix() != value or any(part.startswith(".") for part in path.parts):
        raise DbtError("Choose a canonical project-relative path without hidden or empty components.")
    return path


def _check_spelling(root: Path, relative: Path) -> None:
    # Path equality/exists can accept alternate case, Unicode or short-name
    # aliases. Linked pages and ignore rules use actual directory-entry names.
    parent = root
    try:
        for part in relative.parts:
            child = parent / part
            if not child.exists():
                break
            with os.scandir(parent) as entries:
                if not any(entry.name == part for entry in entries):
                    raise DbtError(f"Use the exact on-disk spelling of {relative.as_posix()}.")
            parent = child
    except OSError as exc:
        raise DbtError(f"Cannot inspect the project path: {relative.as_posix()}.") from exc


def _stamp(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns


def _check_pages(source: Path, destination: Path, dirty: Collection[str], occupied: Collection[str]) -> None:
    source, destination = (Path(path.as_posix().casefold()) for path in (source, destination))
    controls = {Path("dbt_project.yml"), Path(".dbtignore"), source}
    controls.update(parent / ".gitignore" for path in (source, destination) for parent in path.parents)
    for value in dirty:
        if Path(value.casefold()) in controls:
            raise DbtError(f"Save or discard the unsaved or stale dbt page {value} before moving the file.")
    for pages in (dirty, occupied):
        for value in pages:
            path = Path(value.casefold())
            if path != source and (path.is_relative_to(destination) or destination.is_relative_to(path)):
                raise DbtError(f"The destination conflicts with an open project page: {value}.")


def plan_file_move(project: DbtFiles, source: str, destination: str, *, model_only: bool = False,
                   dirty: Collection[str] = (), occupied: Collection[str] = ()) -> DbtFileMove:
    """Resolve a folder or unchanged filename to an exclusive destination, without writing."""
    return _plan(DbtFiles(project.root), source, destination, model_only, dirty, occupied)


def _plan(project: DbtFiles, source: str, destination: str, model_only: bool,
          dirty: Collection[str], occupied: Collection[str]) -> DbtFileMove:
    if project.config_error:
        raise DbtError("Fix dbt_project.yml before moving a project file.")
    folder_only = isinstance(destination, str) and destination.endswith("/")
    old = _canonical(source)
    new = _canonical(destination[:-1] if folder_only else destination)
    src = project.editable_path(source)
    if folder_only or new.name != old.name:
        # A trailing slash or an existing directory disambiguates dotted folder names.
        if not folder_only and new.suffix and not project._path(destination).is_dir():
            raise DbtError(f"Moving keeps the filename {old.name!r}; choose a folder or the same filename.")
        new /= old.name
    destination = new.as_posix()
    dst = project.editable_path(destination)
    _check_spelling(project.root, old)
    _check_spelling(project.root, new)
    if source.casefold() in _FIXED or destination.casefold() in _FIXED:
        raise DbtError("Project metadata files must stay at their fixed project paths.")
    if source.casefold() == destination.casefold():
        raise DbtError("Choose a different destination folder.")
    _check_pages(old, new, dirty, occupied)
    roots = project.directories("model-paths", "models") if src.suffix.lower() in _MODEL_SUFFIXES else ()
    model = any(root in src.parents for root in roots)
    if model_only and not model:
        raise DbtError("Select a SQL or Python model under a configured model-path.")
    destination_model = any(root in dst.parents for root in roots)
    if model and not destination_model:
        raise DbtError("Move the model to a folder under a configured model-path.")
    try:
        dst.lstat()
    except FileNotFoundError:
        for parent in new.parents:
            folder = project.root / parent
            if folder.exists():
                if not folder.is_dir():
                    raise DbtError(f"The destination parent is not a directory: {parent.as_posix()}.")
                break
    except OSError as exc:
        raise DbtError(f"Cannot inspect the move destination: {destination}.") from exc
    else:
        raise DbtError(f"Move destination already exists: {destination}.")
    ignored = DbtIgnore(project)
    if ignored.match_file(source) or ignored.match_file(destination):
        raise DbtError("Cannot move from or into a path excluded by .dbtignore or .gitignore.")
    if destination_model and not model:
        _check_new_name(project, new, roots, ignored, chain(dirty, occupied), is_model=True)
    try:
        identity = _stamp(src)
        before = project.read(source)
        if _stamp(src) != identity:
            raise DbtError(f"{source} changed while planning the move.")
    except OSError as exc:
        raise DbtError(f"Cannot inspect the move source: {source}.") from exc
    return DbtFileMove(source, destination, before, project.root, model, destination_model and not model, identity)


def _restore(project: DbtFiles, held: Path, relative: str) -> None:
    """Return a captured entry only to a still-vacant name."""
    retained = held.relative_to(project.root).as_posix()
    try:
        _safe_root(project.root)
        project._path(retained)
        os.link(held, project.editable_path(relative))
        held.unlink()
    except (DbtError, OSError) as exc:
        raise DbtError(f"Captured entry retained at {retained}; could not finish restoring {relative}: {exc}") from exc


def _rollback_link(project: DbtFiles, move: DbtFileMove, private: Path) -> None:
    _safe_root(project.root)
    src, dst = project.editable_path(move.source), project.editable_path(move.destination)
    if not os.path.samestat(src.lstat(), dst.lstat()) or _stamp(dst)[:2] != move._stamp[:2]:
        raise DbtError("A move endpoint was replaced; the destination was left intact.")
    # An editor can replace the destination even after this check. Verify what
    # we actually captured before removing anything, just as for the source.
    held = project._path((private / "destination").relative_to(project.root).as_posix())
    dst.rename(held)
    try:
        if (_stamp(held)[:2] != move._stamp[:2]
                or not os.path.samestat(held.lstat(), project.editable_path(move.source).lstat())):
            raise DbtError("An endpoint changed during rollback.")
        held.unlink()
    except (DbtError, OSError):
        _restore(project, held, move.destination)
        raise


def apply_file_move(project: DbtFiles, move: DbtFileMove, *, dirty: Collection[str] = (),
                    occupied: Collection[str] = ()) -> DbtFile:
    """Publish an exclusive link to the reviewed file before removing its old name."""
    if project.root != move.root:
        raise DbtError("This move belongs to another dbt project.")
    project = DbtFiles(project.root)  # Apply against the same refreshed configuration used to replan.
    current = _plan(project, move.source, move.destination, move._model, dirty, occupied)
    if current != move:
        raise DbtError(f"{move.source} changed on disk. Review a new move before applying.")

    folders: list[tuple[Path, os.stat_result]] = []
    published = False
    private = held = None
    try:
        # Create missing directories one at a time, so failed moves can remove
        # only the empty directories this operation actually created.
        for parent in reversed(Path(move.destination).parents):
            folder = project._path(parent.as_posix())
            if not folder.is_dir():
                folder.mkdir()
                folders.append((folder, folder.stat()))
        _safe_root(move.root)
        src = project.editable_path(move.source)
        dst = project.editable_path(move.destination)
        private = Path(tempfile.mkdtemp(dir=src.parent, prefix=".datapug-move-"))
        os.link(src, dst)  # Atomic no-replace publication; bytes, BOM and mode are unchanged.
        published = True
        _safe_root(move.root)
        if move._enters_model_scope:
            _check_models(project, project.directories("model-paths", "models"), dst.stem, DbtIgnore(project),
                          published=move.destination)
        captured = project._path((private / "source").relative_to(move.root).as_posix())
        project.editable_path(move.source).rename(captured)
        held = captured
        if (_stamp(captured) != move._stamp or project.read(move.destination) != move.before
                or _stamp(project.editable_path(move.destination)) != move._stamp):
            raise DbtError("The source or destination changed during the move.")
        if os.path.lexists(project.editable_path(move.source)):
            raise DbtError("The source was recreated during the move.")
        held.unlink()  # Only unlink a private name, never a public path somebody could have replaced.
        held = None
        if os.path.lexists(project.editable_path(move.source)):
            raise DbtError("The source was recreated during the move.")
    except (DbtError, OSError) as exc:
        if published:
            try:
                if held is not None:
                    _restore(project, held, move.source)
                assert private is not None
                _rollback_link(project, move, private)
            except (DbtError, OSError) as rollback:
                raise DbtError(f"Move failed: {exc} Rollback incomplete: {rollback} "
                               f"Inspect {move.source} and {move.destination} before retrying.") from exc
        for folder, identity in reversed(folders):
            try:
                _safe_root(move.root)
                checked = project._path(folder.relative_to(move.root).as_posix())
                if os.path.samestat(checked.lstat(), identity):
                    checked.rmdir()
            except (DbtError, OSError):
                break  # A replaced or nonempty directory no longer belongs to this operation alone.
        raise DbtError(f"Could not move {move.source} to {move.destination}: {exc}") from exc
    finally:
        if private is not None:
            try:
                _safe_root(move.root)
                project._path(private.relative_to(move.root).as_posix()).rmdir()
            except (DbtError, OSError):
                pass  # Never remove a recovery directory that still contains a captured file.
    return move.before
