"""Plan a literal dbt source declaration without rendering templates or saving files."""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Collection
from pathlib import Path

import yaml
from yaml.tokens import BlockEntryToken, FlowEntryToken, KeyToken

from d8r.dbt import DbtError
from d8r.dbt_edits import DbtDraft
from d8r.dbt_files import DbtFile, DbtFiles, _FILE_LIMIT
from d8r.dbt_ignore import DbtIgnore
from d8r.dbt_index import _child, _resource_name, _yaml_document

_MAX_FILES = 512
_SCAN_LIMIT = 16 * 1024 * 1024
_YAML = {'.yml', '.yaml'}
_PROJECT_METADATA = {'dbt_project.yml', 'packages.yml', 'dependencies.yml', 'package-lock.yml', 'selectors.yml'}


def _name(value: object, where: str) -> str:
    if not _resource_name(value) or not value.strip():
        raise DbtError(f'{where} must be a nonempty literal name of at most 256 characters.')
    return value


def _empty_document(text: str) -> bool:
    return all(not line or line.startswith('#') for line in map(str.strip, text.splitlines()))


def _document(text: str, path: str) -> tuple[dict, yaml.Node]:
    try:
        return _yaml_document(text, path)
    except DbtError:
        # Parser exceptions can quote content from an unrelated properties file.
        raise DbtError(f'Invalid YAML in {path}. Resolve syntax, duplicate keys or analysis limits before staging sources.') from None


def _entries(data: dict, key: str, path: str) -> list[dict]:
    items = data.get(key, [])
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise DbtError(f'{path}: {key} must be a list of mappings.')
    return items


def _enabled(entry: dict, path: str, inherited: bool = True) -> bool:
    config = entry.get('config', {})
    if not isinstance(config, dict):
        raise DbtError(f'{path}: source config must be a mapping.')
    return config.get('enabled', entry.get('enabled', inherited)) is True


def _append(text: str, node: yaml.Node, fragment: list | dict, newline: str) -> str:
    """Insert into one block/flow collection; never reserialize neighboring YAML."""
    start, end = node.start_mark.index, node.end_mark.index
    if node.flow_style:
        # The scanner distinguishes a trailing comma from one inside a scalar/comment.
        previous = None
        for token in yaml.scan(text, Loader=yaml.SafeLoader):
            if token.start_mark.index < start:
                continue
            if token.start_mark.index == end - 1:
                break
            previous = token
        pos = end - 1
        separator = '' if not node.value else ' ' if isinstance(previous, FlowEntryToken) else ', '
        insertion = separator + json.dumps(fragment, ensure_ascii=False)[1:-1]
    else:
        # Collection marks may include anchor/tag prefixes. The actual first key/dash
        # gives the indentation even for a compact mapping directly after a list dash.
        kind = BlockEntryToken if isinstance(node, yaml.SequenceNode) else KeyToken
        token = next(t for t in yaml.scan(text, Loader=yaml.SafeLoader)
                     if t.start_mark.index >= start and isinstance(t, kind))
        indent = ' ' * token.start_mark.column
        fragment_text = yaml.safe_dump(fragment, sort_keys=False, allow_unicode=True, width=1000)
        lines = newline.join(indent + line for line in fragment_text.rstrip('\n').split('\n'))
        line_start = max(text.rfind('\n', 0, end), text.rfind('\r', 0, end)) + 1
        if text[line_start:end].strip() or end == len(text) and end != line_start:
            pos, insertion = end, newline + lines
        else:
            pos, insertion = line_start, lines + newline
    return text[:pos] + insertion + text[pos:]


def _updated(before: DbtFile, path: str, index: int | None, source: str, table: str) -> str:
    text = before.text
    newline = '\r\n' if '\r\n' in text else '\r' if '\r' in text else '\n'
    if _empty_document(text):
        text += (newline if text and not text.endswith(('\n', '\r')) else '') + 'version: 2' + newline
    data, root = _document(text, path)
    sources = data.get('sources', [])
    group_node = _child(root, 'sources')
    addition = {'name': table}
    if index is None:
        group = {'name': source, 'tables': [addition]}
        expected = {**data, 'sources': [*sources, group]}
        target, fragment = (group_node, [group]) if group_node else (root, {'sources': [group]})
    else:
        group = sources[index]
        updated = sources.copy()
        updated[index] = {**group, 'tables': [*group.get('tables', []), addition]}
        expected = {**data, 'sources': updated}
        owner = group_node.value[index]
        tables = _child(owner, 'tables')
        target, fragment = (tables, [addition]) if tables else (owner, {'tables': [addition]})
    result = _append(text, target, fragment, newline)
    if len(result.encode('utf-8')) > _FILE_LIMIT:
        raise DbtError(f'{path} would exceed the 2 MiB editor limit.')
    if _document(result, path)[0] != expected:
        raise DbtError(f'{path}: the declaration shares a YAML alias or would change unrelated data.')
    return result


def plan_source_table(project: DbtFiles, read_file: Callable[[str], DbtFile], schema: str, table: str, *,
                      path: str | None = None, draft_paths: Collection[str] = ()) -> tuple[DbtDraft, str, str]:
    """Return a draft (unchanged if already declared) and the two literal source() names."""
    _name(schema, 'Schema')
    _name(table, 'Table')
    roots = project.directories('model-paths', 'models')
    ignored = DbtIgnore(project)

    def eligible(relative: str) -> bool:
        name = Path(relative)
        return (name.suffix.lower() in _YAML and relative.casefold() not in _PROJECT_METADATA
                and any((project.root / name).is_relative_to(root) for root in roots))

    def validate(relative: str) -> str:
        canonical = project.editable_path(relative).relative_to(project.root).as_posix()
        if canonical != relative or not eligible(relative) or ignored.match_file(relative):
            raise DbtError('Choose a non-ignored, project-relative YAML file under a configured model-path.')
        return relative

    if path is not None:
        validate(path)
    if len(draft_paths) > 20_000:
        raise DbtError('Too many open project drafts to check source declarations safely.')
    paths = {p for p in (*project.paths(ignore_directory=ignored.git_ignored), *draft_paths) if eligible(p)}
    default = (roots[0] / 'sources.yml').relative_to(project.root).as_posix()
    if path is None:
        paths.add(default)  # The callback can see an unsaved conventional file even before it exists on disk.
    if path:
        paths.add(path)
    paths = {validate(p) for p in paths if not ignored.match_file(p)}
    if len(paths) > _MAX_FILES:
        raise DbtError('Too many model-path YAML files to check source declarations safely.')

    snapshots: dict[str, DbtFile] = {}
    declaration_files: set[str] = set()
    candidates = []
    matches = []
    names: set[str] = set()
    bindings: Counter[tuple[str, str]] = Counter()
    total = 0
    for relative in sorted(paths):
        before = snapshots[relative] = read_file(relative)
        size = len(before.text.encode('utf-8'))
        total += size
        if size > _FILE_LIMIT or total > _SCAN_LIMIT:
            raise DbtError('Source declaration YAML exceeds the safe scan limit.')
        if _empty_document(before.text):
            continue
        data, _ = _document(before.text, relative)
        if 'sources' in data:
            declaration_files.add(relative)
        for index, group in enumerate(_entries(data, 'sources', relative)):
            name = _name(group.get('name'), f'{relative}: source name')
            physical = _name(group.get('schema', name), f'{relative}: source schema')
            names.add(name)
            enabled = _enabled(group, relative) and 'overrides' not in group
            if physical == schema:
                candidates.append((relative, index, name, enabled))
            for item in _entries(group, 'tables', relative):
                logical = _name(item.get('name'), f'{relative}: source table name')
                bindings[name, logical] += 1
                if physical == schema and _name(item.get('identifier', logical), f'{relative}: identifier') == table:
                    matches.append((relative, name, logical, enabled and _enabled(item, relative)))

    if matches:
        if len(matches) != 1:
            raise DbtError(f'Multiple source declarations bind {schema}.{table}; resolve the ambiguity first.')
        relative, name, logical, enabled = matches[0]
        if not enabled or bindings[name, logical] != 1 or path is not None and path != relative:
            raise DbtError(f'Conflicting or disabled declaration for {schema}.{table} in {relative}.')
        before = snapshots[relative]
        return DbtDraft(relative, before, before.text), name, logical

    if candidates:
        selected = [item for item in candidates if path is None or item[0] == path]
        if len(selected) != 1:
            raise DbtError(f'Schema {schema!r} already has source groups; choose the exact YAML file of one group.')
        relative, index, name, enabled = selected[0]
        if not enabled or bindings[name, table]:
            raise DbtError(f'Conflicting or disabled source binding for {name}.{table} in {relative}.')
    else:
        if schema in names:
            raise DbtError(f'Source name {schema!r} already refers to a different physical schema.')
        # A conventional file may be empty or may contain only model properties.
        choices = declaration_files or {p for p, snapshot in snapshots.items() if Path(p).stem.casefold() == 'sources'
                                         and (snapshot.revision or snapshot.text)}
        if not path and len(choices) > 1:
            raise DbtError('Multiple source declaration files; choose the exact YAML path for the new group.')
        relative, index, name = path or next(iter(choices), default), None, schema
    validate(relative)
    before = snapshots[relative]
    return DbtDraft(relative, before, _updated(before, relative, index, name, table)), name, table
