"""Review and delete one local dbt model source, without editing its references."""
from __future__ import annotations

import os
import stat
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from datapug.dbt import DbtError
from datapug.dbt_create import _MODEL_SUFFIXES
from datapug.dbt_files import DbtFile, DbtFiles, _same_entry
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_move import _canonical, _check_spelling


@dataclass(frozen=True)
class DbtModelDelete:
    path: str
    root: Path
    before: DbtFile
    _identity: os.stat_result


def _reparse(path: Path) -> bool:
    # is_symlink/is_junction do not cover every Windows reparse tag.
    if os.name != 'nt':
        return False
    try:
        return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False


def _nested(directory: Path) -> bool:
    try:
        (directory / 'dbt_project.yml').lstat()
    except FileNotFoundError:
        return False
    return True  # Even a broken or linked project marker is a boundary.


def _fresh(project: DbtFiles) -> DbtFiles:
    if (_reparse(project.root) or any(_reparse(p) for p in project.root.parents)
            or _reparse(project.root / 'dbt_project.yml')):
        raise DbtError('Reparse points are not supported for model deletion.')
    return DbtFiles(project.root)


def _policy(project: DbtFiles, relative: Path, dirty: Collection[str]) -> None:
    path = relative.as_posix()
    target = project.editable_path(path)
    roots = project.directories('model-paths', 'models')
    if relative.suffix.lower() not in _MODEL_SUFFIXES or not any(root in target.parents for root in roots):
        raise DbtError('Select a SQL or Python model under a configured model-path.')
    _check_spelling(project.root, relative)
    controls = {Path('dbt_project.yml'), Path('.dbtignore')}
    for parent in relative.parents:
        directory = project.root / parent
        if _reparse(directory) or parent.parts and _nested(directory):
            raise DbtError(f'Cannot delete a model through a reparse point or inside a nested project: {path}.')
        controls.add(parent / '.gitignore')
        if parent.parts:
            controls.add(parent / 'dbt_project.yml')  # May exist only as a new editor page.
    watched = {p.as_posix().casefold() for p in controls} | {path.casefold()}
    for page in dirty:
        if page.casefold() in watched:
            raise DbtError(f'Save or discard the unsaved or stale dbt page {page} before deleting the model.')
    if _reparse(target) or any(_reparse(project.root / p) for p in controls):
        raise DbtError(f'Reparse points are not supported for model deletion: {path}.')
    if DbtIgnore(project).match_file(path):
        raise DbtError(f'Project ignore rules exclude {path}.')


def deletable_models(project: DbtFiles) -> tuple[str, ...]:
    """List model source paths in one bounded explorer walk, without reading model contents."""
    try:
        project = _fresh(project)
        roots = {p.relative_to(project.root) for p in project.directories('model-paths', 'models')}
        ancestors = {parent for root in roots for parent in root.parents}
        if _reparse(project.root / '.gitignore') or _reparse(project.root / '.dbtignore'):
            raise DbtError('Reparse points are not supported for model deletion.')
        ignored = DbtIgnore(project)

        def skip(relative: str) -> bool:
            path = Path(relative)
            directory = project.root / path
            return ((path not in ancestors and path not in roots and roots.isdisjoint(path.parents))
                    or _reparse(directory) or _nested(directory) or _reparse(directory / '.gitignore')
                    or ignored.git_ignored(relative))

        return tuple(p for p in project.paths(ignore_directory=skip)
                     if (path := Path(p)).suffix.lower() in _MODEL_SUFFIXES and not roots.isdisjoint(path.parents)
                     and not _reparse(project.root / path) and not ignored.match_file(p))
    except OSError as exc:
        raise DbtError(f'Cannot list models for deletion: {exc}') from exc


def plan_model_delete(project: DbtFiles, path: str, *, dirty: Collection[str] = ()) -> DbtModelDelete:
    """Review an exact source path and bind its bytes and filesystem identity to the plan."""
    relative = _canonical(path)
    try:
        project = _fresh(project)
        _policy(project, relative, dirty)
        identity = project._identity(path)
        if identity is None or not stat.S_ISREG(identity.st_mode):
            raise DbtError(f'Select an existing regular model file: {path}.')
        before = project.read(path)
        if not _same_entry(project.editable_path(path), identity):
            raise DbtError(f'{path} changed while reviewing deletion.')
        return DbtModelDelete(path, project.root, before, identity)
    except OSError as exc:
        raise DbtError(f'Cannot review {path} for deletion: {exc}') from exc


def apply_model_delete(project: DbtFiles, plan: DbtModelDelete, *, dirty: Collection[str] = ()) -> None:
    """Capture only the reviewed entry and keep it recoverable until the final checks pass."""
    if project.root != plan.root:
        raise DbtError('This deletion belongs to another dbt project.')
    relative = _canonical(plan.path)
    try:
        project = _fresh(project)
        _policy(project, relative, dirty)
        path = project.editable_path(plan.path)
        if not _same_entry(path, plan._identity) or project.read(plan.path) != plan.before:
            raise DbtError(f'{plan.path} changed on disk. Review a new deletion before applying.')
        change = project._publish(plan.path, plan.before, None, None, plan._identity)
    except OSError as exc:
        raise DbtError(f'Cannot delete {plan.path}: {exc}') from exc
    try:
        # Ownership and ignore rules can change while the entry is being captured.
        _policy(_fresh(project), relative, dirty)
        if (not _same_entry(change.original, plan._identity)
                or project._read_file(change.original, plan.path) != plan.before):
            raise DbtError(f'{plan.path} changed on disk during deletion.')
        change.check(project)
    except (DbtError, OSError) as exc:
        change.rollback(project)  # Never replace a recreated name, even to roll back.
        raise DbtError(f'Deletion of {plan.path} rolled back: {exc}') from exc
    change.finish()
