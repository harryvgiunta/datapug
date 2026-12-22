"""Plan a literal dbt source declaration without rendering templates or saving files."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from datapug_dbt._dbt_properties import nested_owner, properties_name
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_edits import DbtDraft, _append_yaml
from datapug_dbt.dbt_files import DbtFile, DbtFiles, _FILE_LIMIT
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_index import DbtIndex, _child, _resource_name, _yaml_document

_MAX_FILES = 512
_SCAN_LIMIT = 16 * 1024 * 1024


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
        if not isinstance(group_node, yaml.SequenceNode):
            raise DbtError(f'{path}: the declaration shares a YAML alias or would change unrelated data.')
        owner = group_node.value[index]
        tables = _child(owner, 'tables')
        target, fragment = (tables, [addition]) if tables else (owner, {'tables': [addition]})
    result = _append_yaml(text, target, fragment, newline)
    if len(result.encode('utf-8')) > _FILE_LIMIT:
        raise DbtError(f'{path} would exceed the 2 MiB editor limit.')
    if _document(result, path)[0] != expected:
        raise DbtError(f'{path}: the declaration shares a YAML alias or would change unrelated data.')
    return result


@dataclass(frozen=True)
class MissingSource:
    group: str
    table: str
    physical: bool = False  # A catalog schema, rather than the logical name in source().


def _eligible(project: DbtFiles, relative: str, roots: tuple[Path, ...]) -> bool:
    name = Path(relative)
    return (properties_name(relative)
            and project.is_ai_readable(relative)
            and any(root in (project.root / name).parents for root in roots))


def _validate(project: DbtFiles, relative: str, roots: tuple[Path, ...], ignored: DbtIgnore) -> str:
    path = project.editable_path(relative)
    if (path.relative_to(project.root).as_posix() != relative or not _eligible(project, relative, roots)
            or nested_owner(project, relative) or ignored.match_file(relative) or path.exists() and not path.is_file()):
        raise DbtError('Choose a non-ignored, project-relative YAML file under a configured model-path.')
    return relative


def validate_source_path(project: DbtFiles, relative: str) -> str:
    return _validate(project, relative, project.directories('model-paths', 'models'), DbtIgnore(project))


@dataclass
class _SourceScan:
    default: str
    snapshots: dict[str, DbtFile] = field(default_factory=dict)
    declaration_files: set[str] = field(default_factory=set)
    names: set[str] = field(default_factory=set)
    groups: dict[str, list[tuple[str, int, str, bool]]] = field(default_factory=lambda: defaultdict(list))
    logical_groups: dict[str, list[tuple[str, int, str, bool]]] = field(default_factory=lambda: defaultdict(list))
    matches: dict[tuple[str, str], list[tuple[str, str, str, bool]]] = field(default_factory=lambda: defaultdict(list))
    bindings: Counter[tuple[str, str]] = field(default_factory=Counter)
    unknown_physical_schema: bool = False

    def binding(self, schema: str, table: str, path: str | None) -> tuple[str, str, str] | None:
        matches = self.matches.get((schema, table))
        if not matches:
            return None
        if len(matches) != 1:
            raise DbtError(f'Multiple source declarations bind {schema}.{table}; resolve the ambiguity first.')
        relative, name, logical, enabled = matches[0]
        if not enabled or self.bindings[name, logical] != 1 or path is not None and path != relative:
            raise DbtError(f'Conflicting or disabled declaration for {schema}.{table} in {relative}.')
        return relative, name, logical

    def destination(self, request: MissingSource) -> tuple[str, int | None, str] | None:
        group, table = request.group, request.table
        candidates = (self.groups if request.physical else self.logical_groups).get(group, ())
        if (request.physical and (self.unknown_physical_schema or self.matches.get((group, table)))) or self.bindings[group, table]:
            return None
        if not candidates:
            if group in self.names or self.matches.get((group, table)) or self.default not in self.snapshots:
                return None
            return self.default, None, group
        if len(candidates) != 1:
            return None
        path, index, other, enabled = candidates[0]
        schema, name = (group, other) if request.physical else (other, group)
        if (not enabled or self.bindings[name, table] or self.matches.get((schema, table))
                or len(self.logical_groups.get(name, ())) > 1):
            return None
        return path, index, name

    def draft(self, request: MissingSource) -> DbtDraft:
        destination = self.destination(request)
        if destination is None:
            raise DbtError('The source is already declared, disabled or ambiguous. Refresh the dbt project.')
        path, index, name = destination
        before = self.snapshots[path]
        return DbtDraft(path, before, _updated(before, path, index, name, request.table))


def _scan(project: DbtFiles, read_file: Callable[[str], DbtFile], relations: Collection[tuple[str, str]],
          draft_paths: Collection[str], *, target: str | None = None,
          logical_requests: Collection[tuple[str, str]] = (), index_snapshot: DbtIndex | None = None) -> _SourceScan:
    roots = project.directories('model-paths', 'models')
    ignored = DbtIgnore(project)

    if target is not None:
        _validate(project, target, roots, ignored)
    if len(draft_paths) > 20_000:
        raise DbtError('Too many open project drafts to check source declarations safely.')
    nested = {Path(p).parent for p in draft_paths if p.endswith('/dbt_project.yml')}
    indexed = set(index_snapshot.properties_paths) if index_snapshot is not None else None
    inventory = indexed if indexed is not None else (*project.ai_paths(ignore_directory=ignored.git_ignored), *draft_paths)
    paths = {p for p in inventory if _eligible(project, p, roots) and not nested_owner(project, p, nested)}
    default = (roots[0] / 'sources.yml').relative_to(project.root).as_posix()
    if nested_owner(project, target or default, nested):
        raise DbtError('Choose a properties destination owned by this dbt project, not a nested project.')
    paths.add(target or default)  # The conventional file might only exist as an editor draft.
    paths = {_validate(project, p, roots, ignored) for p in paths if not ignored.match_file(p)}
    writable = paths
    if indexed is not None:
        # Indexed declarations outside model-paths prevent duplicates, but must not become write destinations.
        paths = writable.union(p for p in indexed
                               if properties_name(p) and not nested_owner(project, p, nested))
        if len({p.casefold() for p in paths}) != len(paths):
            raise DbtError('Conflicting case variants of a properties path; use a unique YAML destination.')
    if len(paths) > _MAX_FILES:
        raise DbtError('Too many YAML files to check source declarations safely.')

    scan = _SourceScan(target or default)
    schemas = {schema for schema, _ in relations}
    total = 0
    for relative in sorted(paths):
        before = scan.snapshots[relative] = read_file(relative)
        if indexed is not None and relative not in indexed and (before.revision or before.text):
            raise DbtError('Properties inventory changed. Refresh the dbt project before staging sources.')
        size = len(before.text.encode('utf-8'))
        total += size
        if size > _FILE_LIMIT or total > _SCAN_LIMIT:
            raise DbtError('Source declaration YAML exceeds the safe scan limit.')
        if _empty_document(before.text):
            continue
        data, _ = _document(before.text, relative)
        if 'sources' in data:
            scan.declaration_files.add(relative)
        for index, group in enumerate(_entries(data, 'sources', relative)):
            name = _name(group.get('name'), f'{relative}: source name')
            physical = group.get('schema', name)
            if index_snapshot is not None and not _resource_name(physical):
                scan.unknown_physical_schema = True
                physical = ''  # Logical source() names bind independently of a templated schema.
            else:
                physical = _name(physical, f'{relative}: source schema')
            scan.names.add(name)
            enabled = _enabled(group, relative) and 'overrides' not in group and relative in writable
            scan.logical_groups[name].append((relative, index, physical, enabled))
            if physical in schemas:
                same_database = index_snapshot is None or not group.get('database')
                scan.groups[physical].append((relative, index, name, enabled and same_database))
            for item in _entries(group, 'tables', relative):
                logical = _name(item.get('name'), f'{relative}: source table name')
                scan.bindings[name, logical] += 1
                if physical in schemas or logical_requests:
                    identifier = _name(item.get('identifier', logical), f'{relative}: identifier')
                    relation = (physical, identifier)
                    if relation in relations or (name, identifier) in logical_requests:
                        scan.matches[relation].append((relative, name, logical, enabled and _enabled(item, relative)
                                                       and (index_snapshot is None or not group.get('database'))))
    return scan


def scan_missing_sources(index: DbtIndex, read_file: Callable[[str], DbtFile], requests: Collection[MissingSource],
                         draft_paths: Collection[str], default: str = '') -> _SourceScan:
    names = {(r.group, r.table) for r in requests}
    scan = _scan(index.project, read_file, names, draft_paths, target=default or None, index_snapshot=index,
                 logical_requests={(r.group, r.table) for r in requests if not r.physical})
    for resource in index.resources.values():
        if resource.kind == 'source' and not resource.path:
            scan.names.add(resource.source)  # Never create a local group for an installed package's source.
    return scan


def plan_model_sources(index: DbtIndex, read_file: Callable[[str], DbtFile], requests: Collection[MissingSource],
                       draft_paths: Collection[str], default: str, model_outputs: set[tuple[str | None, str | None]]
                       ) -> tuple[dict[MissingSource, tuple[str, str]], list[DbtDraft]]:
    """Plan all declarations against one inventory, including already staged companion properties."""
    if not requests:
        return {}, []
    if len(requests) > 64:
        raise DbtError('A model can register at most 64 distinct input relations in one proposal.')
    scan = scan_missing_sources(index, read_file, requests, draft_paths, default)
    names, texts = {}, {}
    additions = {}
    for request in requests:
        group, table = request.group, request.table
        if not request.physical and (resource := index.resolve('source', (group, table), {})):
            if resource.path:
                if scan.bindings[group, table] != 1 or resource.path not in scan.snapshots:
                    raise DbtError(f'Conflicting source declarations for {group}.{table}.')
                texts.setdefault(resource.path, scan.snapshots[resource.path].text)
            names[request] = group, table
            continue
        physical = group
        if not request.physical and (groups := scan.logical_groups.get(group)) and len(groups) == 1:
            physical = groups[0][2]
        if any(pattern in model_outputs for pattern in ((physical, table), (None, table), (physical, None), (None, None))):
            continue  # Not enough evidence to declare a physical output of a model, snapshot or seed as a source.
        if match := scan.binding(physical, table, None):
            path, source, logical = match
            names[request] = source, logical
            texts.setdefault(path, scan.snapshots[path].text)
            continue
        # A provider may use the physical schema as the group in source(). Keep
        # the source name already assigned to that schema, including for new tables.
        target = (MissingSource(group, table, physical=True) if group not in scan.logical_groups and group in scan.groups
                  else request)
        destination = scan.destination(target)
        if destination is None:
            raise DbtError(f'Cannot safely register {group}.{table}: check the source destination, disabled or ambiguous declarations.')
        path, position, source = destination
        names[request] = source, table
        additions[path, position, source, table] = None

    # Two physical/logical mentions may designate the same addition; newly
    # introduced groups need only one entry.
    next_index = Counter(path for groups in scan.logical_groups.values() for path, *_ in groups)
    new_groups = {}
    for path, position, group, table in additions:
        before = scan.snapshots[path]
        if position is None:
            position = new_groups.get((path, group))
            if position is None:
                new_groups[path, group] = next_index[path]
                next_index[path] += 1
        current = DbtFile(texts.get(path, before.text), before.revision, before.bom)
        texts[path] = _updated(current, path, position, group, table)
    return names, [DbtDraft(path, scan.snapshots[path], text) for path, text in texts.items()]


def validate_source_bindings(project: DbtFiles, read_file: Callable[[str], DbtFile], draft_paths: Collection[str],
                             bindings: dict[tuple[str, str], tuple[str, str, str]]) -> None:
    """Resolve all tool-returned source() calls against the final proposed project in one scan."""
    scan = _scan(project, read_file, bindings.keys(), draft_paths)
    for (schema, table), expected in bindings.items():
        if scan.binding(schema, table, expected[0]) != expected:
            raise DbtError(f'The source binding for {schema}.{table} changed; request a new draft.')


def plan_source_table(project: DbtFiles, read_file: Callable[[str], DbtFile], schema: str, table: str, *,
                      path: str | None = None, draft_paths: Collection[str] = (),
                      default: str = '') -> tuple[DbtDraft, str, str]:
    """Return a draft (unchanged if already declared) and the two literal source() names."""
    _name(schema, 'Schema')
    _name(table, 'Table')
    scan = _scan(project, read_file, {(schema, table)}, draft_paths, target=path or default or None)
    if match := scan.binding(schema, table, path):
        relative, name, logical = match
        before = scan.snapshots[relative]
        return DbtDraft(relative, before, before.text), name, logical

    candidates = scan.groups.get(schema)
    if candidates:
        selected = [item for item in candidates if path is None or item[0] == path]
        if len(selected) != 1:
            raise DbtError(f'Schema {schema!r} already has source groups; choose the exact YAML file of one group.')
        relative, index, name, enabled = selected[0]
        if not enabled or scan.bindings[name, table]:
            raise DbtError(f'Conflicting or disabled source binding for {name}.{table} in {relative}.')
    else:
        if schema in scan.names:
            raise DbtError(f'Source name {schema!r} already refers to a different physical schema.')
        # A conventional file may be empty or may contain only model properties.
        choices = scan.declaration_files or {p for p, snapshot in scan.snapshots.items() if Path(p).stem.casefold() == 'sources'
                                             and (snapshot.revision or snapshot.text)}
        if not path and not default and len(choices) > 1:
            raise DbtError('Multiple source declaration files; choose the exact YAML path for the new group.')
        relative, index, name = path or default or next(iter(choices), scan.default), None, schema
    if relative not in scan.snapshots:
        raise DbtError('Choose a non-ignored YAML file under a configured model-path.')
    before = scan.snapshots[relative]
    return DbtDraft(relative, before, _updated(before, relative, index, name, table)), name, table
