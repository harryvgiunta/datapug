"""Plan project-wide column documentation from authored projections and an offline catalog."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re

import yaml

from datapug._dbt_properties import nested_owner, properties_name
from datapug.dbt import DbtError
from datapug.dbt_analysis import documentation_projection
from datapug.dbt_edits import DbtDraft
from datapug.dbt_files import DbtFile, DbtFiles, _FILE_LIMIT
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_index import DbtIndex, _resource_name, _yaml_document
from datapug.sql import ColumnDef, SchemaContext, relation_parts
from datapug.yaml_form import YamlFormDocument, YamlFormError, YamlPath, _string


@dataclass
class _Evidence:
    columns: tuple[ColumnDef, ...]
    complete: bool
    label: str


def _catalog(schema: SchemaContext, dialect: str) -> dict:
    identities = {}
    for table in schema.tables:
        parts = relation_parts(table.name, dialect=dialect)
        if not parts:
            continue
        if len(parts) == 1 and schema.default_schema and dialect in {'duckdb', 'sqlite'}:
            parts = (schema.default_schema, *parts)
        if dialect != 'postgres':
            parts = tuple(p.lower() for p in parts)
        identities[parts] = table if parts not in identities else None
    return identities


def _evidence(index, resource, schema, catalog, dialect):
    if resource.kind == 'source':
        parts = relation_parts(resource.relation, dialect=dialect) if resource.relation else None
        table = catalog.get(parts if dialect == 'postgres' or not parts else tuple(p.lower() for p in parts))
        columns = table.columns if table else ()
        return _Evidence(columns, bool(columns), resource.relation or f'{resource.source}.{resource.name}')
    fields, complete = documentation_projection(index, resource, dialect, schema)
    columns = []
    for f in fields:
        col = f.column
        partial = getattr(f, 'partial', False)
        doc = col.doc if not partial and getattr(f, 'kind', '') != 'UNION output' else ''
        if not doc and not partial and f.origins:
            origins = []
            for origin in f.origins:
                source = index.resources.get(origin.key)
                label = ((source.relation or source.label) if source else origin.relation)
                origins.append(f'{label}.{origin.column}')
            doc = 'Derived from ' + ', '.join(dict.fromkeys(origins)) + '.'
        columns.append(ColumnDef(col.name, col.type, doc))
    return _Evidence(tuple(columns), complete, resource.label)


def _supplement(evidence: _Evidence, advisory: tuple[ColumnDef, ...]) -> _Evidence:
    hints = {col.name: col for col in advisory}
    columns = []
    for col in evidence.columns:
        hint = hints.pop(col.name, None)
        columns.append(ColumnDef(col.name, col.type or hint.type, col.doc or hint.doc) if hint else col)
    if not evidence.complete:
        columns.extend(hints.values())
    return _Evidence(tuple(columns), evidence.complete, evidence.label)


def _entries(owner, key):
    entries = owner.get(key, [])
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise DbtError(f'{key} is not a list of mappings.')
    return entries


def _entry(owner, key, name, *, field='name'):
    matches = [(i, item) for i, item in enumerate(_entries(owner, key)) if str(item.get(field)) == name]
    if len(matches) != 1:
        raise DbtError(f'No unique {key} entry for {name!r}.')
    return matches[0]


def _at(data, path):
    for part in path:
        data = data[part]
    return data


@dataclass
class _Changes:
    """Disjoint edits to concrete YAML nodes. New children never re-emit their siblings."""
    additions: dict[YamlPath, dict | list] = field(default_factory=dict)
    replacements: dict[YamlPath, str] = field(default_factory=dict)
    removals: list[YamlPath] = field(default_factory=list)

    def append(self, path, value):
        if path not in self.additions:
            self.additions[path] = value
        elif isinstance(value, list):
            self.additions[path].extend(value)
        else:
            self.additions[path].update(value)

    def extend_list(self, owner, path, key, items):
        if key in owner:
            self.append((*path, key), items)
        else:
            self.append(path, {key: items})

    def fill(self, entry, path, key, value):
        if value and (key not in entry or entry[key] is None or isinstance(entry[key], str) and not entry[key].strip()):
            if key in entry:
                self.replacements[(*path, key)] = value
            else:
                self.append(path, {key: value})

    def text(self, before, data, filename):
        if not (self.additions or self.replacements or self.removals):
            return before
        doc = YamlFormDocument(before)
        patches = []
        for path, value in self.replacements.items():
            node = doc._node(path)
            spelling = (' ' if node.start == node.end else '') + _string(value)
            patches.append(doc._rewrite(node.start, node.end, spelling))
            _at(data, path[:-1])[path[-1]] = value
        # Insert deepest children first when nested block collections end at the same offset.
        for path, fragment in sorted(self.additions.items(), key=lambda x: len(x[0]), reverse=True):
            node = doc._node(path)
            if node.block:
                body = yaml.safe_dump(fragment, sort_keys=False, allow_unicode=True, width=1000).rstrip('\n')
                body = body.replace('\n', '\n' + ' ' * node.column)
            else:
                # Emit only the new values. JSON scalars also obey YAML 1.1 typing.
                body = json.dumps(fragment, ensure_ascii=False)[1:-1]
            patches.append(doc._append(node, body))
            owner = _at(data, path)
            if isinstance(fragment, list):
                owner.extend(fragment)
            else:
                owner.update(fragment)
        # Splice in one pass even for hundreds of catalog columns.
        def apply(snapshot, patches):
            pieces, start = [], 0
            for a, b, text in sorted(patches, key=lambda p: (p[0], p[1])):
                if a < start:
                    raise DbtError('Overlapping YAML edits.')
                pieces.extend((snapshot._source[start:a], text))
                start = b
            pieces.append(snapshot._source[start:])
            return ''.join(pieces).replace('\n', snapshot._eol)
        text = apply(doc, patches)
        if self.removals:
            doc = YamlFormDocument(text) if patches else doc
            patches = []
            grouped = defaultdict(list)
            for path in self.removals:
                grouped[path[:-1]].append(path)
            for parent_path, paths in grouped.items():
                parent = doc._node(parent_path)
                for i, path in enumerate(sorted(paths, reverse=True)):
                    owner = parent
                    if len(paths) == len(parent.children) and i == len(paths) - 1:
                        owner = replace(parent, children=(path,))  # A block collection must not become null.
                    patches.append(doc._remove(owner, doc._node(path)))
                    del _at(data, parent_path)[path[-1]]
            text = apply(doc, patches)
        if len(text.encode('utf-8')) > _FILE_LIMIT or _yaml_document(text, filename)[0] != data:
            raise DbtError('The edit would change unrelated YAML values or exceed the file limit.')
        return text


def _fallback(name, datatype, label, *, declared=False):
    role = 'Declared column' if declared else 'Column'
    return f'{role} {name} in {label}' + (f' ({datatype}).' if datatype else '.')


def _row(col, label, dialect):
    entry = {'name': col.name, 'description': col.doc.strip() or _fallback(col.name, col.type, label)}
    if col.type:
        entry['data_type'] = col.type
    if dialect == 'postgres' and not re.fullmatch(r'[a-z_][a-z0-9_$]*', col.name):
        entry['quote'] = True
    return entry


def _column_rows(owner, selectors=False):
    entries = _entries(owner, 'columns')
    rows = []
    for i, entry in enumerate(entries):
        if selectors and 'name' not in entry and set(entry) <= {'include', 'exclude'}:
            continue
        if not _resource_name(entry.get('name')):
            raise DbtError('Columns contain nonliteral or unnamed entries.')
        rows.append((i, entry))
    return rows


def _match(entry, known, folded, dialect):
    name = entry['name']
    if name in known:
        return name
    if dialect != 'postgres' or entry.get('quote') is not True:
        matches = folded.get(name.lower(), ())
        if len(matches) > 1:
            raise DbtError(f'Ambiguous column spelling: {name!r}.')
        if matches:
            # A quoted mixed-case PostgreSQL output is not the unquoted lowercase name.
            if dialect != 'postgres' or matches[0] == name.lower():
                return matches[0]
    return None


def _sync(changes, owner, path, evidence, dialect, *, inherited=(), selectors=False, add=True):
    known = {col.name: col for col in evidence.columns}
    folded = defaultdict(list)
    for name in known:
        folded[name.lower()].append(name)
    seen = set()
    for _, entry in inherited:
        if (name := _match(entry, known, folded, dialect)) is not None:
            seen.add(name)
    own = set()
    for i, entry in _column_rows(owner, selectors):
        name = _match(entry, known, folded, dialect)
        key = name or entry['name']
        if key in own:
            raise DbtError('Duplicate authored column names.')
        own.add(key)
        col_path = (*path, 'columns', i)
        if name is None and evidence.complete:
            changes.removals.append(col_path)
            continue
        col = known.get(name)
        datatype = col.type if col else ''
        doc = col.doc if col else ''
        changes.fill(entry, col_path, 'description', doc.strip() or _fallback(
            key, datatype or entry.get('data_type', ''), evidence.label, declared=col is None))
        changes.fill(entry, col_path, 'data_type', datatype)
        seen.add(name)
    new = [_row(col, evidence.label, dialect) for name, col in known.items() if name not in seen] if add else []
    if new:
        changes.extend_list(owner, path, 'columns', new)


def _versioned(changes, entry, path, resources, dialect, warnings):
    versions = _entries(entry, 'versions')
    shared = _column_rows(entry)
    # A base declaration may serve a version that is disabled or could not be indexed.
    complete = len(resources) == len(versions) and all(ev.complete for _, ev in resources)
    union = {}
    for _, ev in resources:
        for col in ev.columns:
            previous = union.get(col.name)
            union[col.name] = col if previous is None else ColumnDef(
                col.name, col.type if previous.type == col.type else '', col.doc if previous.doc == col.doc else '')
    _sync(changes, entry, path, _Evidence(tuple(union.values()), complete, entry['name']), dialect, add=False)
    for resource, ev in resources:
        i, version = _entry(entry, 'versions', resource.version, field='v')
        rules = [row for row in _entries(version, 'columns') if 'name' not in row]
        if len(rules) > 1:
            raise DbtError('Multiple version column inclusion rules.')
        rule = rules[0] if rules else {}
        include, exclude = rule.get('include', '*'), rule.get('exclude', [])
        all_columns = isinstance(include, str) and include in {'*', 'all'}
        if not ((all_columns or isinstance(include, list) and all(isinstance(n, str) for n in include))
                and isinstance(exclude, list) and all(isinstance(n, str) for n in exclude)
                and (not exclude or all_columns)):
            raise DbtError('Cannot resolve version column inclusion rules.')
        inherited = [(j, row) for j, row in shared if (all_columns or row['name'] in include)
                     and row['name'] not in exclude]
        known = {col.name for col in ev.columns}
        if ev.complete and any(row['name'] in union and row['name'] not in known for _, row in inherited):
            warnings.append(f'{resource.label}: retained shared columns used by another version; review inheritance.')
        _sync(changes, version, (*path, 'versions', i), ev, dialect, inherited=inherited, selectors=True)


def _plan_group(data, resources, dialect, warnings, changes, new_models):
    resource, ev = resources[0]
    if resource.kind == 'source':
        i, group = _entry(data, 'sources', resource.source)
        j, table = _entry(group, 'tables', resource.name)
        if 'overrides' in group:
            raise DbtError('Package source override.')
        _sync(changes, table, ('sources', i, 'tables', j), ev, dialect)
    elif not resource.properties_path:
        if any(item.get('name') == resource.name for item in _entries(data, 'models')):
            raise DbtError(f'Model {resource.name!r} has an unbound properties entry.')
        row = {'name': resource.name}
        if ev.columns:
            row['columns'] = [_row(col, ev.label, dialect) for col in ev.columns]
        new_models.append(row)
    else:
        i, model = _entry(data, 'models', resource.name)
        if resource.version:
            _versioned(changes, model, ('models', i), resources, dialect, warnings)
        else:
            _sync(changes, model, ('models', i), ev, dialect)


def _plan_file(path, before, groups, dialect, warnings):
    text = before.text
    if all(not line or line.startswith('#') for line in map(str.strip, text.splitlines())):
        nl = '\r\n' if '\r\n' in text else '\r' if '\r' in text else '\n'
        text += (nl if text and not text.endswith(('\r', '\n')) else '') + 'version: 2' + nl
    data, _ = _yaml_document(text, path)
    changes = _Changes()
    new_models = []
    for resources in groups.values():
        edits = _Changes()
        try:
            _plan_group(data, resources, dialect, warnings, edits, new_models)
        except DbtError as exc:
            warnings.append(f'{resources[0][0].label}: skipped: {exc}')
            continue
        changes.additions.update(edits.additions)
        changes.replacements.update(edits.replacements)
        changes.removals.extend(edits.removals)
    if new_models:
        changes.extend_list(data, (), 'models', new_models)
    return changes.text(text, data, path)


def plan_project_docs(project: DbtFiles, index: DbtIndex, schema: SchemaContext, dialect: str,
                      read_file: Callable[[str], DbtFile], *,
                      advisory: Mapping[str, tuple[ColumnDef, ...]] | None = None) -> tuple[tuple[DbtDraft, ...], tuple[str, ...]]:
    """Keep artifact hints out of projection analysis and its independent completeness proof."""
    if index.project.root != project.root or index.dialect != dialect:
        raise DbtError('Project or dialect changed before documentation planning.')
    dialect = {'postgresql': 'postgres', 'd1': 'sqlite'}.get(dialect, dialect)
    catalog = _catalog(schema, dialect)
    warnings = list(index.warnings)
    ignored = DbtIgnore(project)
    by_path = defaultdict(lambda: defaultdict(list))
    properties = set(index.properties_paths)
    locals_ = [r for r in index.resources.values() if r.kind in {'model', 'source'} and r.path
               and r.package == index.package]
    counts = Counter((r.kind, r.source, r.name, r.version) for r in locals_)
    for resource in locals_:
        if counts[resource.kind, resource.source, resource.name, resource.version] != 1:
            warnings.append(f'{resource.label}: ambiguous local declarations; skipped.')
            continue
        path = resource.path if resource.kind == 'source' else resource.properties_path
        if not path:
            if any(not warning.startswith('Artifact ignored:') for warning in index.warnings):
                warnings.append(f'{resource.label}: incomplete declaration inventory; no new file proposed.')
                continue
            sibling = Path(resource.path).with_suffix('.yaml').as_posix()
            path = sibling if sibling in properties else Path(resource.path).with_suffix('.yml').as_posix()
            if not properties_name(path):
                path = Path(resource.path).with_suffix('.properties.yml').as_posix()
            if ignored.match_file(path):
                warnings.append(f'{path}: ignored properties destination; skipped.')
                continue
        try:
            if not properties_name(path) or nested_owner(project, path):
                raise DbtError('Not a properties destination owned by this project.')
            ev = _evidence(index, resource, schema, catalog, dialect)
            if advisory and (hints := advisory.get(resource.key)):
                ev = _supplement(ev, hints)
            spellings = [c.name if dialect == 'postgres' else c.name.lower() for c in ev.columns]
            if len(set(spellings)) != len(spellings) or any(not _resource_name(c.name) for c in ev.columns):
                warnings.append(f'{resource.label}: ambiguous or invalid output column names; skipped.')
                continue
            if not ev.complete:
                warnings.append(f'{resource.label}: incomplete column evidence; existing declarations retained.')
            by_path[path][resource.kind, resource.source, resource.name].append((resource, ev))
        except DbtError as exc:
            warnings.append(f'{resource.label}: {exc}')
    drafts = []
    for path, groups in sorted(by_path.items()):
        try:
            project.editable_path(path)
            before = read_file(path)
            if path not in properties and (before.revision or before.text):
                raise DbtError('Existing destination is outside the indexed properties inventory.')
            if path in properties and before.text != index.read(path):
                raise DbtError('Authored properties changed; rebuild the documentation plan.')
            text = _plan_file(path, before, groups, dialect, warnings)
            if text != before.text:
                drafts.append(DbtDraft(path, before, text))
        except (DbtError, YamlFormError, RecursionError, OverflowError) as exc:
            warnings.append(f'{path}: skipped: {exc}')
    return tuple(drafts), tuple(dict.fromkeys(warnings))
