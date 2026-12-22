"""Documentation review events and semantic comparisons of the YAML actually staged."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace

from datapug_dbt.dbt_index import DbtIndex, DbtResource, _yaml_document
from datapug.sql import _ASCII_FOLD


@dataclass(frozen=True, slots=True)
class DocColumn:
    name: str
    status: str
    detail: str = ''


@dataclass(frozen=True, slots=True)
class DocTable:
    key: str
    kind: str
    label: str
    status: str
    columns: tuple[DocColumn, ...] = ()
    detail: str = ''


@dataclass(frozen=True, slots=True)
class DocProgress:
    stage: str
    tables: tuple[DocTable, ...] = ()


@dataclass(frozen=True, slots=True)
class DocCounts:
    tables_added: int = 0
    columns_added: int = 0
    columns_removed: int = 0
    column_descriptions_added: int = 0
    table_descriptions_added: int = 0
    data_types_changed: int = 0
    source_descriptions_added: int = 0
    metadata_changed: int = 0
    column_descriptions_updated: int = 0
    table_descriptions_updated: int = 0
    source_descriptions_updated: int = 0


def _documented(value):
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True, slots=True)
class _Column:
    description: object
    data_type: object
    has_meta: bool
    path: tuple

    @property
    def documented(self):
        return _documented(self.description)


def _positions(owner, field):
    rows = owner.get(field)
    if isinstance(rows, list):
        yield from ((i, row) for i, row in enumerate(rows) if isinstance(row, dict))


def _named(owner, field):
    return ((i, row) for i, row in _positions(owner, field) if isinstance(row.get('name'), str))


class FileInventory:
    """Capture authored declarations separately from each version's effective column view."""

    def __init__(self, data):
        self.columns = {}
        self.descriptions = {}
        self.paths = {}
        self.groups = {}
        self.rules = {}
        for i, group in _named(data, 'sources'):
            g = group['name']
            self.groups[g] = group.get('description')
            for j, table in _named(group, 'tables'):
                self._owner(('source', g, table['name'], ''), table, ('sources', i, 'tables', j))
        for i, model in _named(data, 'models'):
            key = ('model', '', model['name'])
            self._owner((*key, ''), model, ('models', i))
            for j, version in _positions(model, 'versions'):
                v = str(version.get('v'))
                self._owner((*key, v), version, ('models', i, 'versions', j))
                rule = next((r for _, r in _positions(version, 'columns') if 'name' not in r), {})
                self.rules[(*key, v)] = rule

    def _owner(self, key, owner, path):
        self.paths[key] = path
        self.descriptions[key] = owner.get('description')
        columns = self.columns[key] = {}
        for i, col in _named(owner, 'columns'):
            config = col.get('config')
            columns[col['name']] = _Column(col.get('description'), col.get('data_type'),
                                           isinstance(col.get('meta'), dict) or
                                           isinstance(config, dict) and isinstance(config.get('meta'), dict),
                                           (*path, 'columns', i))

    def effective(self, resource):
        key = resource.kind, resource.source, resource.name, resource.version
        own = self.columns.get(key, {})
        if not resource.version:
            return own
        base = self.columns.get((*key[:3], ''), {})
        rule = self.rules.get(key, {})
        include, exclude = rule.get('include', '*'), rule.get('exclude', [])
        shared = {n: c for n, c in base.items() if (include in ('*', 'all') or isinstance(include, list) and n in include)
                  and isinstance(exclude, list) and n not in exclude}
        shared.update(own)
        return shared

    def count_changes(self, before, totals):
        totals['source']['source_descriptions_added'] += sum(
            _documented(doc) and not _documented(before.groups.get(name)) for name, doc in self.groups.items())
        totals['source']['source_descriptions_updated'] += sum(
            _documented(doc) and _documented(before.groups.get(name)) and doc != before.groups[name]
            for name, doc in self.groups.items())
        for key, cols in self.columns.items():
            counts = totals[key[0]]
            old = before.columns.get(key, {})
            counts['tables_added'] += key not in before.columns and not key[3]
            doc, prior = self.descriptions[key], before.descriptions.get(key)
            counts['table_descriptions_added'] += _documented(doc) and not _documented(prior)
            counts['table_descriptions_updated'] += _documented(doc) and _documented(prior) and prior != doc
            counts['columns_added'] += len(cols.keys() - old.keys())
            counts['columns_removed'] += len(old.keys() - cols.keys())
            for name, col in cols.items():
                prev = old.get(name)
                counts['column_descriptions_added'] += col.documented and (prev is None or not prev.documented)
                counts['column_descriptions_updated'] += bool(prev and prev.documented and col.documented
                                                              and col.description != prev.description)
                counts['data_types_changed'] += col.data_type != (prev.data_type if prev else None)
                counts['metadata_changed'] += col.has_meta and (prev is None or not prev.has_meta)


class DocManifest:
    def __init__(self, progress: Callable[[DocProgress], None] | None = None):
        self.progress = progress
        self.tables: dict[str, DocTable] = {}
        self.version_inventories: dict[str, FileInventory] = {}
        self._totals = {kind: Counter() for kind in ('source', 'model')}

    @property
    def summary(self):
        return {kind: DocCounts(**counts) for kind, counts in self._totals.items()}

    def report(self, stage: str, tables: Iterable[DocTable] = ()):
        batch = tuple(tables)
        self.tables.update((table.key, table) for table in batch)
        if self.progress:
            self.progress(DocProgress(stage, batch))

    def scaffold(self, resources: Iterable[DbtResource], index: DbtIndex):
        def table(r):
            if r.version:
                path = r.properties_path
                if path not in self.version_inventories:
                    self.version_inventories[path] = FileInventory(_yaml_document(index.read(path), path)[0])
                cols = ((name, c.documented) for name, c in self.version_inventories[path].effective(r).items())
            else:
                cols = ((c.name, _documented(c.doc)) for c in r.columns)
            return DocTable(r.key, r.kind, r.label, 'pending', tuple(
                DocColumn(name, 'checked' if documented else 'pending',
                          'Authored description' if documented else 'Missing description') for name, documented in cols))
        self.report('Comparing source and model columns', map(table, resources))

    def compared(self, resource, columns, complete):
        table = self.tables[resource.key]
        current = {c.name for c in columns}
        authored = {c.name for c in table.columns}
        # The index gives us names, not quote flags. Resolve case-only differences when editing the YAML.
        folded_current = {n.translate(_ASCII_FOLD) for n in current - authored}
        folded_authored = {n.translate(_ASCII_FOLD) for n in authored - current}
        children = []
        for c in table.columns:
            if c.name not in current and c.name.translate(_ASCII_FOLD) in folded_current:
                c = DocColumn(c.name, 'pending', 'Checking identifier spelling')
            elif c.name not in current and complete:
                c = DocColumn(c.name, 'pending', 'Check removal')
            children.append(c)
        children.extend(DocColumn(c.name, 'pending', 'New column') for c in columns
                        if c.name not in authored and c.name.translate(_ASCII_FOLD) not in folded_authored)
        self.report(f'Compared {resource.label}', (replace(table, columns=tuple(children), detail='Preparing YAML'),))

    def generating(self, resource, columns):
        table = self.tables[resource.key]
        children = tuple(DocColumn(c.name, 'pending' if c.needs_description else 'checked',
                                   'Awaiting AI description' if c.needs_description else 'Retained description')
                         for c in columns)
        self.report(f'Requesting AI descriptions for {resource.label}',
                    (replace(table, detail='Awaiting AI descriptions', columns=children),))

    def prepared(self, resource, columns):
        table = replace(self.tables[resource.key], columns=tuple(columns), detail='Validating YAML')
        self.report(f'Prepared {resource.label}', (table,))

    def skipped(self, resources, reason):
        def skip(r):
            table = self.tables[r.key]
            return replace(table, status='skipped', detail=reason, columns=tuple(
                replace(c, status='skipped', detail='Not staged') for c in table.columns))
        self.report('Skipped documentation changes', map(skip, resources))

    def finish_file(self, path, before, after, reviewed, changed):
        if changed:
            after.count_changes(before, self._totals)
        def result(resource, complete):
            old, new = before.effective(resource), after.effective(resource)
            columns = []
            for name, col in new.items():
                prev = old.get(name)
                details = []
                if prev is None:
                    details.append('Column added')
                if col.documented and (prev is None or not prev.documented):
                    details.append('Description added')
                elif prev and col.documented and col.description != prev.description:
                    details.append('Description updated')
                if prev and col.data_type != prev.data_type:
                    details.append('Type updated')
                if prev and col.has_meta and not prev.has_meta:
                    details.append('Metadata added')
                if not col.documented:
                    details.append('No authored or inferred description')
                columns.append(DocColumn(name, 'checked' if col.documented else 'undocumented',
                                         '; '.join(details) or 'Documented'))
            columns.extend(DocColumn(n, 'checked', 'Column removed') for n in old if n not in new)
            table = self.tables[resource.key]
            return replace(table, status='checked', columns=tuple(columns),
                           detail=path if complete else f'{path} (partial inventory)')
        self.report(f'Reviewed {path}', (result(r, complete) for r, complete in reviewed))
