"""Names-only evidence for a delegated dbt model filename. Never read model SQL or user rows."""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from heapq import nsmallest
from pathlib import Path

from datapug._dbt_properties import properties_name
from datapug.dbt import DbtError, _yaml
from datapug.dbt_files import _EXCLUDED, DbtFile, DbtFiles

DraftReader = Callable[[DbtFiles, str], DbtFile]
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_index import _resource_name
from datapug.dbt_source_edits import _enabled

_WORD = re.compile(r'[^\W_]+')
_EXAMPLES = 16
_GENERIC = {'dbt', 'model', 'sql', 'query'}


def _words(value: str) -> set[str]:
    return {word.removesuffix('s') for word in _WORD.findall(value.casefold()) if len(word) > 1}


def naming_examples(home: str, read_file: DraftReader, request: str, document: str,
                    catalog: Iterable[str] | None) -> dict:
    project = DbtFiles(home)
    ignored = DbtIgnore(project)
    requested, authored = _words(request[:32_000]) - _GENERIC, _words(document[:32_000]) - _GENERIC

    def rank(name: str):
        words = _words(name)
        return -len(words & requested), -len(words & authored), name.casefold(), name

    def examples(names: Iterable[str]) -> list[str]:
        return nsmallest(_EXAMPLES, (n for n in names if len(n) <= 256 and n.isprintable()), key=rank)

    def skip_folder(relative: str) -> bool:
        return (Path(relative).name.casefold() in _EXCLUDED or ignored.git_ignored(relative)
                or os.path.lexists(project.root / relative / 'dbt_project.yml'))

    models, properties = project._models(ignore_directory=skip_folder)
    packet = {'project': project.name if _resource_name(project.name) else None,
              'model_files': examples(p for p in models if not ignored.match_file(p))}
    if catalog is None:
        return packet

    def declared_sources():
        # Naming is advisory: bound even a project made entirely of properties files.
        remaining = 4 * 1024 * 1024
        paths = (p for p in properties if properties_name(p) and not ignored.match_file(p))
        for path in nsmallest(64, paths, key=rank):
            try:
                text = read_file(project, path).text
                remaining -= len(text)
                if remaining < 0:
                    break
                data = _yaml(text, Path(path), allow_empty=True)
                for source in project._entries(data, 'sources'):
                    group = source.get('name')
                    if not _resource_name(group) or not _enabled(source, path):
                        continue
                    for table in project._entries(source, 'tables'):
                        name = table.get('name')
                        if _resource_name(name) and _enabled(table, path):
                            yield f'{group}.{name}'
            except (DbtError, OSError):
                continue  # A broken neighbor is not naming evidence. Never send parser/driver errors.

    packet['declared_sources'] = examples(declared_sources())
    packet['cached_tables'] = examples(catalog)
    return packet
