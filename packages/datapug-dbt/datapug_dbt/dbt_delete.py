"""Review and delete one local dbt project file, model, test file or subfolder, without editing references."""
from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from datapug_dbt.dbt import DbtError, _linked, _safe_root
from datapug_dbt.dbt_create import ARTIFACT_ROOTS, _MODEL_SUFFIXES
from datapug_dbt.dbt_files import (
    _CONTROL_FILES, _EDITABLE, _EXCLUDED, _TREE_LIMIT, DbtFile, DbtFiles, _RecoveryError, _same_entry,
)
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_index import _yaml_document
from datapug_dbt.dbt_move import _canonical, _check_spelling

_FOLDER_ENTRY_LIMIT = 1_000
_FOLDER_BYTES_LIMIT = 16 * 1024 * 1024
_FOLDER_MAX_DEPTH = 128
_FIXED_PROJECT_FILES = frozenset({'dbt_project.yml', 'packages.yml', 'dependencies.yml', 'package-lock.yml', 'selectors.yml'})
_OPTIONAL_PATH_LISTS = ('docs-paths', 'asset-paths', 'function-paths')
_EXCLUDED_PATH_KEYS = ('target-path', 'log-path', 'packages-install-path')
_TEST_YAML_CHAR_LIMIT = 16 * 1024 * 1024
DeleteFileKind = Literal['model', 'test', 'file']


@dataclass(frozen=True)
class DbtFileDelete:
    path: str
    root: Path
    before: DbtFile
    _identity: os.stat_result
    kind: DeleteFileKind


@dataclass(frozen=True)
class DbtFolderFile:
    path: str
    before: DbtFile
    _identity: os.stat_result


@dataclass(frozen=True)
class DbtFolderDir:
    path: str
    _identity: os.stat_result


@dataclass(frozen=True)
class DbtFolderDelete:
    path: str
    root: Path
    files: tuple[DbtFolderFile, ...]
    directories: tuple[DbtFolderDir, ...]  # Deepest-first; last entry is `path` itself.
    _identity: os.stat_result


def _reparse(path: Path) -> bool:
    # is_symlink/is_junction do not cover every Windows reparse tag.
    if os.name != 'nt':
        return False
    try:
        return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except (FileNotFoundError, NotADirectoryError):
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
        raise DbtError('Reparse points are not supported for file deletion.')
    return DbtFiles(project.root)


def _source_roots(project: DbtFiles, kind: DeleteFileKind) -> dict[str, tuple[Path, ...]]:
    models = project.directories('model-paths', 'models')
    if kind == 'model':
        return {suffix: models for suffix in _MODEL_SUFFIXES}
    tests = project.directories('test-paths', 'tests')
    return {'.sql': tests, '.yml': models + tests, '.yaml': models + tests}


def _source_path(project: DbtFiles, relative: Path, kind: DeleteFileKind,
                 roots: dict[str, tuple[Path, ...]]) -> bool:
    target = project.root / relative
    parents = roots.get(relative.suffix.lower(), ())
    return (any(root in target.parents for root in parents)
            and not (kind == 'test' and any(target.is_relative_to(root / 'fixtures')
                                           for root in roots['.sql'])))


def _unit_test_file(file: DbtFile, path: str) -> bool:
    data, _ = _yaml_document(file.text, path)
    tests = data.get('unit_tests')
    return (not data.keys() - {'version', 'unit_tests'} and isinstance(tests, list)
            and bool(tests) and all(isinstance(test, dict) for test in tests))


def _is_deletable_file_path(relative: Path) -> bool:
    name_folded = relative.name.casefold()
    return (
        not any(part.startswith('.') for part in relative.parts)
        and relative.name not in _CONTROL_FILES
        and name_folded not in _EXCLUDED
        and name_folded not in _FIXED_PROJECT_FILES
        and relative.suffix.lower() in _EDITABLE
    )


def can_delete_file_path(path: str) -> bool:
    """Fast path-only check for offering Delete File on an already-opened project file."""
    try:
        relative = _canonical(path)
    except DbtError:
        return False
    return _is_deletable_file_path(relative)


def _policy(project: DbtFiles, relative: Path, dirty: Collection[str], kind: DeleteFileKind) -> None:
    path = relative.as_posix()
    if kind == 'file':
        if project.config_error:
            raise DbtError('Fix dbt_project.yml before deleting a file.')
        name_folded = relative.name.casefold()
        if name_folded in _FIXED_PROJECT_FILES:
            raise DbtError(f'Cannot delete protected dbt project file: {path}.')
        if any(part.startswith('.') for part in relative.parts) or relative.name in _CONTROL_FILES or name_folded in _EXCLUDED:
            raise DbtError(f'Cannot delete hidden or protected file: {path}.')
        target = project.editable_path(path)
        if relative.suffix.lower() not in _EDITABLE or not project._visible(target):
            raise DbtError(f'Select an editable local project file (.sql, .yml, .yaml, .md, .csv, .py): {path}.')
    else:
        target = project.editable_path(path)
        if not _source_path(project, relative, kind, _source_roots(project, kind)):
            raise DbtError('Select a SQL or Python model under a configured model-path.' if kind == 'model' else
                           'Select a SQL test under a configured test-path, or a standalone unit-test YAML file. '
                           'Fixture files cannot be deleted as tests.')
    _check_spelling(project.root, relative)
    controls = {Path('dbt_project.yml'), Path('.dbtignore')}
    for parent in relative.parents:
        directory = project.root / parent
        if _reparse(directory) or parent.parts and _nested(directory):
            raise DbtError(f'Cannot delete a file through a reparse point or inside a nested project: {path}.')
        controls.add(parent / '.gitignore')
        if parent.parts:
            controls.add(parent / 'dbt_project.yml')  # May exist only as a new editor page.
    watched = {p.as_posix().casefold() for p in controls} | {path.casefold()}
    for page in dirty:
        if page.casefold() in watched:
            raise DbtError(f'Save or discard the unsaved or stale dbt page {page} before deleting the file.')
    if _reparse(target) or any(_reparse(project.root / p) for p in controls):
        raise DbtError(f'Reparse points are not supported for file deletion: {path}.')
    if DbtIgnore(project).match_file(path):
        raise DbtError(f'Project ignore rules exclude {path}.')


def deletable_files(project: DbtFiles, *, kind: DeleteFileKind = 'model') -> tuple[str, ...]:
    """List owned source files in a bounded walk; inspect YAML only to exclude shared properties."""
    try:
        project = _fresh(project)
        if kind == 'file' and project.config_error:
            raise DbtError('Fix dbt_project.yml before deleting a file.')
        if _reparse(project.root / '.gitignore') or _reparse(project.root / '.dbtignore'):
            raise DbtError('Reparse points are not supported for file deletion.')
        ignored = DbtIgnore(project)

        if kind == 'file':
            def skip_file_dir(relative: str) -> bool:
                directory = project.root / Path(relative)
                return (_reparse(directory) or _nested(directory) or _reparse(directory / '.gitignore')
                        or ignored.git_ignored(relative))

            result = []
            for p in project.paths(ignore_directory=skip_file_dir, include_companions=False):
                path = Path(p)
                if (not _is_deletable_file_path(path) or not project._visible(project.root / path)
                        or _reparse(project.root / path) or ignored.match_file(p)):
                    continue
                result.append(p)
            return tuple(result)

        by_suffix = _source_roots(project, kind)
        roots = {p.relative_to(project.root) for paths in by_suffix.values() for p in paths}
        ancestors = {parent for root in roots for parent in root.parents}

        def skip(relative: str) -> bool:
            path = Path(relative)
            directory = project.root / path
            return ((path not in ancestors and path not in roots and roots.isdisjoint(path.parents))
                    or _reparse(directory) or _nested(directory) or _reparse(directory / '.gitignore')
                    or ignored.git_ignored(relative))

        result = []
        yaml_chars = 0
        for p in project.paths(ignore_directory=skip):
            path = Path(p)
            if (not _source_path(project, path, kind, by_suffix)
                    or _reparse(project.root / path) or ignored.match_file(p)):
                continue
            if kind == 'test' and path.suffix.lower() in {'.yml', '.yaml'}:
                try:
                    file = project.read(p)
                except DbtError:
                    continue
                yaml_chars += len(file.text)
                if yaml_chars > _TEST_YAML_CHAR_LIMIT:
                    raise DbtError('Test YAML exceeds the deletion-picker size limit. Open the test file directly.')
                try:
                    if not _unit_test_file(file, p):
                        continue
                except DbtError:
                    continue
            result.append(p)
        return tuple(result)
    except OSError as exc:
        label = 'project' if kind == 'file' else kind
        raise DbtError(f'Cannot list {label} files for deletion: {exc}') from exc


def plan_file_delete(project: DbtFiles, path: str, *, kind: DeleteFileKind = 'model',
                     dirty: Collection[str] = ()) -> DbtFileDelete:
    """Review an exact source path and bind its bytes and filesystem identity to the plan."""
    relative = _canonical(path)
    try:
        project = _fresh(project)
        _policy(project, relative, dirty, kind)
        identity = project._identity(path)
        if identity is None or not stat.S_ISREG(identity.st_mode):
            noun = 'file' if kind == 'file' else f'{kind} file'
            raise DbtError(f'Select an existing regular {noun}: {path}.')
        before = project.read(path)
        if kind == 'test' and relative.suffix.lower() in {'.yml', '.yaml'} and not _unit_test_file(before, path):
            raise DbtError('This YAML is not a standalone unit-test file. Edit its test entries instead; '
                           'shared properties files cannot be deleted as tests.')
        if not _same_entry(project.editable_path(path), identity):
            raise DbtError(f'{path} changed while reviewing deletion.')
        return DbtFileDelete(path, project.root, before, identity, kind)
    except OSError as exc:
        raise DbtError(f'Cannot review {path} for deletion: {exc}') from exc


def apply_file_delete(project: DbtFiles, plan: DbtFileDelete, *, dirty: Collection[str] = ()) -> None:
    """Capture only the reviewed entry and keep it recoverable until the final checks pass."""
    if project.root != plan.root:
        raise DbtError('This deletion belongs to another dbt project.')
    relative = _canonical(plan.path)
    try:
        project = _fresh(project)
        _policy(project, relative, dirty, plan.kind)
        path = project.editable_path(plan.path)
        if not _same_entry(path, plan._identity) or project.read(plan.path) != plan.before:
            raise DbtError(f'{plan.path} changed on disk. Review a new deletion before applying.')
        change = project._publish(plan.path, plan.before, None, None, plan._identity)
    except OSError as exc:
        raise DbtError(f'Cannot delete {plan.path}: {exc}') from exc
    try:
        # Ownership and ignore rules can change while the entry is being captured.
        _policy(_fresh(project), relative, dirty, plan.kind)
        if (change.original is None or not _same_entry(change.original, plan._identity)
                or project._read_file(change.original, plan.path) != plan.before):
            raise DbtError(f'{plan.path} changed on disk during deletion.')
        change.check(project)
    except (DbtError, OSError) as exc:
        change.rollback(project)  # Never replace a recreated name, even to roll back.
        raise DbtError(f'Deletion of {plan.path} rolled back: {exc}') from exc
    change.finish()


def _protected_roots(project: DbtFiles) -> set[str]:
    if project.config_error:
        raise DbtError('Fix dbt_project.yml before deleting a folder.')
    protected: set[Path] = set(project.excluded)
    for key, default in ARTIFACT_ROOTS.values():
        for directory in project.directories(key, default):
            protected.add(directory.relative_to(project.root))
    for key in _OPTIONAL_PATH_LISTS:
        if key in project.config:
            values = project.config[key]
            if not isinstance(values, list):
                raise DbtError(f'{key} must be a list of relative directories.')
            for value in values:
                protected.add(project._path(value).relative_to(project.root))
    for key in _EXCLUDED_PATH_KEYS:
        if key in project.config:
            protected.add(project._path(project.config[key]).relative_to(project.root))
    result: set[str] = set()
    for rel in protected:
        for part in (rel, *rel.parents):
            if part.parts:
                result.add(part.as_posix().casefold())
    return result


def _folder_policy(project: DbtFiles, relative: Path, dirty: Collection[str], *,
                   require_exists: bool = True) -> tuple[set[str], DbtIgnore]:
    if not relative.parts:
        raise DbtError('Cannot delete the dbt project root folder.')
    path = relative.as_posix()
    protected = _protected_roots(project)
    if path.casefold() in protected:
        raise DbtError(f'Cannot delete configured or protected dbt folder: {path}.')
    target = project._path(path)
    if not project._visible(target / '_'):
        raise DbtError(f'Cannot delete hidden or excluded folder: {path}.')
    _check_spelling(project.root, relative if require_exists else relative.parent)
    controls = {Path('dbt_project.yml'), Path('.dbtignore')}
    for parent in relative.parents:
        directory = project.root / parent
        if _linked(directory) or _reparse(directory) or (parent.parts and _nested(directory)):
            raise DbtError(f'Cannot delete a folder through a reparse point or inside a nested project: {path}.')
        controls.add(parent / '.gitignore')
        if parent.parts:
            controls.add(parent / 'dbt_project.yml')  # May exist only as a new editor page.
    if require_exists:
        try:
            info = target.lstat()
        except FileNotFoundError:
            raise DbtError(f'Select an existing local folder: {path}.') from None
        if _linked(target) or _reparse(target):
            raise DbtError(f'Reparse points are not supported for folder deletion: {path}.')
        if not stat.S_ISDIR(info.st_mode):
            raise DbtError(f'Select an existing local folder: {path}.')
        if _nested(target):
            raise DbtError(f'Cannot delete a nested dbt project: {path}.')
        controls.add(relative / 'dbt_project.yml')
        controls.add(relative / '.gitignore')
    watched = {p.as_posix().casefold() for p in controls}
    folder_folded = Path(path.casefold())
    for page in dirty:
        folded = page.casefold()
        if folded in watched or Path(folded).is_relative_to(folder_folded):
            raise DbtError(f'Save or discard the unsaved or stale dbt page {page} before deleting the folder.')
    if any(_linked(project.root / p) or _reparse(project.root / p) for p in controls):
        raise DbtError(f'Reparse points are not supported for folder deletion: {path}.')
    ignored = DbtIgnore(project)
    if ignored.match_directory(path):
        raise DbtError(f'Project ignore rules exclude {path}.')
    return protected, ignored


def _check_occupied_folder(relative: Path, files: Sequence[DbtFolderFile], occupied: Collection[str]) -> None:
    folder_folded = Path(relative.as_posix().casefold())
    known = {item.path.casefold() for item in files}
    for page in occupied:
        folded = page.casefold()
        if Path(folded).is_relative_to(folder_folded) and folded not in known:
            raise DbtError(f'Close or discard the uncreated dbt page {page} before deleting the folder.')


def _scan_folder(project: DbtFiles, disk_root: Path, logical_root: Path,
                 protected: set[str], ignored: DbtIgnore) -> DbtFolderDelete:
    root_posix = logical_root.as_posix()
    root_info = disk_root.lstat()
    if _linked(disk_root) or _reparse(disk_root) or not stat.S_ISDIR(root_info.st_mode):
        raise DbtError(f'Select an existing local folder: {root_posix}.')
    files: list[DbtFolderFile] = []
    directories: list[DbtFolderDir] = []
    entries_seen = 0
    total_bytes = 0

    def walk(current_disk: Path, current_rel: Path, depth: int) -> None:
        nonlocal entries_seen, total_bytes
        if depth > _FOLDER_MAX_DEPTH:
            raise DbtError(f'Folder {root_posix} exceeds the directory depth limit.')
        with os.scandir(current_disk) as it:
            children = sorted(it, key=lambda item: item.name.casefold())
        for entry in children:
            entries_seen += 1
            if entries_seen > _FOLDER_ENTRY_LIMIT:
                raise DbtError(f'Folder {root_posix} exceeds the {_FOLDER_ENTRY_LIMIT:,}-entry safety limit '
                               'for deletion in DataPug.')
            child_disk = current_disk / entry.name
            child_rel = current_rel / entry.name
            rel_posix = child_rel.as_posix()
            if entry.is_symlink() or _linked(child_disk) or _reparse(child_disk):
                raise DbtError(f'Reparse points or symlinks are not supported for folder deletion: {rel_posix}.')
            info = child_disk.lstat()
            if stat.S_ISDIR(info.st_mode):
                if entry.name.startswith('.') or not project._visible(project.root / child_rel / '_'):
                    raise DbtError(f'Cannot delete {root_posix} because it contains hidden or excluded folder {rel_posix}.')
                if rel_posix.casefold() in protected:
                    raise DbtError(f'Cannot delete {root_posix} because it contains configured or protected dbt folder {rel_posix}.')
                if _nested(child_disk):
                    raise DbtError(f'Cannot delete {root_posix} because it contains a nested dbt project: {rel_posix}.')
                if _linked(child_disk / '.gitignore') or _reparse(child_disk / '.gitignore'):
                    raise DbtError(f'Reparse points are not supported for folder deletion: {rel_posix}/.gitignore.')
                if ignored.match_directory(rel_posix):
                    raise DbtError(f'Cannot delete {root_posix} because project ignore rules exclude {rel_posix}.')
                walk(child_disk, child_rel, depth + 1)
                directories.append(DbtFolderDir(rel_posix, info))
            elif stat.S_ISREG(info.st_mode):
                name_folded = entry.name.casefold()
                if (entry.name.startswith('.') or entry.name in _CONTROL_FILES
                        or name_folded in _EXCLUDED or name_folded in _FIXED_PROJECT_FILES):
                    raise DbtError(f'Cannot delete {root_posix} because it contains protected or hidden file {rel_posix}.')
                if child_rel.suffix.lower() not in _EDITABLE or not project._visible(project.root / child_rel):
                    raise DbtError(f'Cannot delete {root_posix} because it contains non-editable file {rel_posix}. '
                                   'Remove it outside DataPug first.')
                if ignored.match_file(rel_posix):
                    raise DbtError(f'Cannot delete {root_posix} because project ignore rules exclude {rel_posix}.')
                before = project._read_file(child_disk, rel_posix)
                if not _same_entry(child_disk, info):
                    raise DbtError(f'{rel_posix} changed while reviewing folder deletion.')
                total_bytes += info.st_size
                if total_bytes > _FOLDER_BYTES_LIMIT:
                    raise DbtError(f'Folder {root_posix} exceeds the 16 MiB safety limit for deletion in DataPug.')
                files.append(DbtFolderFile(rel_posix, before, info))
            else:
                raise DbtError(f'Cannot delete {root_posix} because it contains a non-regular entry: {rel_posix}.')

    walk(disk_root, logical_root, 0)
    directories.append(DbtFolderDir(root_posix, root_info))
    files.sort(key=lambda item: item.path.casefold())
    return DbtFolderDelete(root_posix, project.root, tuple(files), tuple(directories), root_info)


def _file_signature(item: DbtFolderFile) -> tuple:
    info = item._identity
    return (item.path, item.before, info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


def _dir_signature(item: DbtFolderDir) -> tuple:
    info = item._identity
    return (item.path, info.st_dev, info.st_ino, info.st_mode)


def _same_folder_plan(left: DbtFolderDelete, right: DbtFolderDelete) -> bool:
    return (
        left.path == right.path
        and left.root == right.root
        and (left._identity.st_dev, left._identity.st_ino, left._identity.st_mode)
            == (right._identity.st_dev, right._identity.st_ino, right._identity.st_mode)
        and tuple(_dir_signature(item) for item in left.directories)
            == tuple(_dir_signature(item) for item in right.directories)
        and tuple(_file_signature(item) for item in left.files)
            == tuple(_file_signature(item) for item in right.files)
    )


def deletable_folders(project: DbtFiles) -> tuple[str, ...]:
    """List deletable project-relative folders in one bounded walk, without reading file contents."""
    try:
        project = _fresh(project)
        protected = _protected_roots(project)
        if (_linked(project.root / '.gitignore') or _reparse(project.root / '.gitignore')
                or _linked(project.root / '.dbtignore') or _reparse(project.root / '.dbtignore')):
            raise DbtError('Reparse points are not supported for folder deletion.')
        ignored = DbtIgnore(project)
        deletable: list[str] = []
        visited = 0

        def walk(current_disk: Path, current_rel: Path, depth: int) -> int | None:
            nonlocal visited
            if depth > _FOLDER_MAX_DEPTH:
                return None
            with os.scandir(current_disk) as it:
                children = sorted(it, key=lambda item: item.name.casefold())
            visited += len(children)
            if visited > _TREE_LIMIT:
                raise DbtError(f"The project exceeds the explorer's {_TREE_LIMIT:,}-entry limit.")
            clean = True
            count = 0
            for entry in children:
                child_disk = current_disk / entry.name
                child_rel = current_rel / entry.name
                rel_posix = child_rel.as_posix()
                if entry.is_symlink() or _linked(child_disk) or _reparse(child_disk):
                    clean = False
                    continue
                info = child_disk.lstat()
                if stat.S_ISDIR(info.st_mode):
                    if entry.name.startswith('.') or not project._visible(child_disk / '_'):
                        clean = False
                        continue
                    is_protected = rel_posix.casefold() in protected
                    if _nested(child_disk) or _linked(child_disk / '.gitignore') or _reparse(child_disk / '.gitignore'):
                        clean = False
                        continue
                    if ignored.match_directory(rel_posix):
                        clean = False
                        continue
                    child_count = walk(child_disk, child_rel, depth + 1)
                    if is_protected or child_count is None:
                        clean = False
                    else:
                        if child_count <= _FOLDER_ENTRY_LIMIT:
                            deletable.append(rel_posix)
                        count += 1 + child_count
                elif stat.S_ISREG(info.st_mode):
                    if not current_rel.parts:
                        continue  # Project-root files do not affect subfolder eligibility.
                    name_folded = entry.name.casefold()
                    if (entry.name.startswith('.') or entry.name in _CONTROL_FILES
                            or name_folded in _EXCLUDED or name_folded in _FIXED_PROJECT_FILES
                            or child_rel.suffix.lower() not in _EDITABLE
                            or not project._visible(child_disk)
                            or ignored.match_file(rel_posix)):
                        clean = False
                    else:
                        count += 1
                else:
                    clean = False
            return count if clean else None

        walk(project.root, Path(), 0)
        return tuple(sorted(deletable, key=str.casefold))
    except OSError as exc:
        raise DbtError(f'Cannot list folders for deletion: {exc}') from exc


def plan_folder_delete(project: DbtFiles, path: str, *, dirty: Collection[str] = (),
                       occupied: Collection[str] = ()) -> DbtFolderDelete:
    """Review one exact folder and bind every contained file and subdirectory to the plan."""
    relative = _canonical(path)
    try:
        project = _fresh(project)
        protected, ignored = _folder_policy(project, relative, dirty, require_exists=True)
        plan = _scan_folder(project, project._path(path), relative, protected, ignored)
        _check_occupied_folder(relative, plan.files, occupied)
        return plan
    except OSError as exc:
        raise DbtError(f'Cannot review folder {path} for deletion: {exc}') from exc


def _capture_folder(project: DbtFiles, relative: Path, dirty: Collection[str]) -> tuple[Path, Path]:
    _folder_policy(project, relative, dirty, require_exists=True)
    target = project._path(relative.as_posix())
    private = Path(tempfile.mkdtemp(prefix='.datapug-recovery-', dir=target.parent))
    held = private / 'captured'
    try:
        target.rename(held)
    except OSError:
        try:
            private.rmdir()
        except OSError:
            pass
        raise
    return held, private


def _rollback_folder(project: DbtFiles, relative: str, held: Path, private: Path) -> None:
    try:
        _safe_root(project.root)
        target = project._path(relative)
        if _linked(target.parent) or _reparse(target.parent):
            raise DbtError('The parent folder became a reparse point.')
        if os.path.lexists(target):
            raise DbtError('The folder was recreated during rollback.')
        held.rename(target)
        private.rmdir()
    except (DbtError, OSError) as exc:
        retained = held.relative_to(project.root).as_posix()
        raise _RecoveryError(
            f'Rollback incomplete: could not restore {relative}; inspect captured folder at {retained}: {exc}'
        ) from exc


def _discard_folder(held: Path, relative: Path, plan: DbtFolderDelete, private: Path) -> None:
    try:
        for item in plan.files:
            (held / Path(item.path).relative_to(relative)).unlink(missing_ok=True)
        for directory in plan.directories:
            folder_rel = Path(directory.path)
            disk = held if folder_rel == relative else held / folder_rel.relative_to(relative)
            disk.rmdir()
        private.rmdir()
    except OSError:
        pass  # A private staging artifact is not a public project input.


def apply_folder_delete(project: DbtFiles, plan: DbtFolderDelete, *, dirty: Collection[str] = (),
                        occupied: Collection[str] = ()) -> None:
    """Capture the reviewed folder atomically and keep it recoverable until final checks pass."""
    if project.root != plan.root:
        raise DbtError('This deletion belongs to another dbt project.')
    relative = _canonical(plan.path)
    try:
        fresh = _fresh(project)
        current = plan_folder_delete(fresh, plan.path, dirty=dirty, occupied=occupied)
        if not _same_folder_plan(current, plan):
            raise DbtError(f'{plan.path} changed on disk. Review a new folder deletion before applying.')
        held, private = _capture_folder(fresh, relative, dirty)
    except OSError as exc:
        raise DbtError(f'Cannot delete {plan.path}: {exc}') from exc
    try:
        # Ownership, ignore rules, and folder contents can change up to capture.
        after = _fresh(project)
        protected, ignored = _folder_policy(after, relative, dirty, require_exists=False)
        if os.path.lexists(after._path(plan.path)):
            raise DbtError(f'{plan.path} was recreated during deletion.')
        if _linked(held) or _reparse(held):
            raise DbtError(f'Reparse points are not supported for folder deletion: {plan.path}.')
        captured = _scan_folder(after, held, relative, protected, ignored)
        if not _same_folder_plan(captured, plan):
            raise DbtError(f'{plan.path} changed on disk during deletion.')
        _check_occupied_folder(relative, captured.files, occupied)
        if os.path.lexists(after._path(plan.path)):
            raise DbtError(f'{plan.path} was recreated during deletion.')
    except (DbtError, OSError) as exc:
        _rollback_folder(project, plan.path, held, private)
        raise DbtError(f'Deletion of {plan.path} rolled back: {exc}') from exc
    _discard_folder(held, relative, plan, private)
