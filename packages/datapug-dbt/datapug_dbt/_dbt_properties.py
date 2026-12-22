"""Ownership checks for proposed dbt properties files, including not-yet-created files."""
from collections.abc import Collection
from pathlib import Path

from datapug_dbt.dbt import _linked
from datapug_dbt.dbt_files import DbtFiles


_PROJECT_METADATA = frozenset({'dbt_project', 'packages', 'dependencies', 'package-lock', 'selectors', 'vars', 'profiles'})


def properties_name(relative: str) -> bool:
    path = Path(relative)
    return (path.suffix.lower() in {'.yml', '.yaml'}
            and not (len(path.parts) == 1 and path.stem.casefold() in _PROJECT_METADATA))


def nested_owner(project: DbtFiles, relative: str, draft_roots: Collection[Path] = ()) -> bool:
    path = project.editable_path(relative).relative_to(project.root)
    for parent in path.parents:
        if parent == Path('.'):
            break
        marker = project.root / parent / 'dbt_project.yml'
        if parent in draft_roots or marker.exists() or _linked(marker):
            return True
    return False
