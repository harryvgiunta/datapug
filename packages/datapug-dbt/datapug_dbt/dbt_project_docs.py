"""Plan reviewed YAML documentation from local evidence and optional AI descriptions."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re
from typing import Any

import yaml

from datapug_dbt.dbt_doc_types import (DocumentationColumn, DocumentationRequest, DocumentationResult,
                                   documentation_identifier, documentation_relation, documentation_type)
from datapug_dbt._dbt_doc_manifest import DocColumn, DocCounts, DocManifest, DocProgress, DocTable, FileInventory
from datapug_dbt._dbt_doc_discovery import discover_sources
from datapug_dbt._dbt_properties import nested_owner, properties_name
from datapug_dbt.dbt import DbtError, _literal
from datapug_dbt.dbt_analysis import documentation_projection
from datapug_dbt.dbt_edits import DbtDraft
from datapug_dbt.dbt_files import DbtFile, DbtFiles, _FILE_LIMIT
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_index import DbtIndex, DbtResource, _resource_name, _yaml_document
from datapug.sql import ColumnDef, SchemaContext, _ASCII_FOLD, relation_parts
from datapug_dbt.yaml_form import YamlFormDocument, YamlFormError, YamlPath, _string


Describe = Callable[[DocumentationRequest], DocumentationResult]


@dataclass
class _Evidence:
    columns: tuple[ColumnDef, ...]
    complete: bool
    label: str
    source: bool = False
    visible_types: frozenset[str] = frozenset()


def _evidence(index, resource, schema, dialect):
    if resource.kind == 'source':
        parts = relation_parts(resource.relation, dialect=dialect) if resource.relation else None
        table = schema.visible_table(parts, dialect) if parts else None
        columns = table.columns if table else ()
        complete = table is not None and schema.has_complete_columns(table)
        visible_types = frozenset(c.name for c in columns if c.type) if not complete else frozenset()
        return _Evidence(columns, complete, resource.relation or f'{resource.source}.{resource.name}',
                         source=True, visible_types=visible_types)
    fields, complete = documentation_projection(index, resource, dialect, schema)
    columns = []
    for f in fields:
        col = f.column
        doc = ''
        if operation := getattr(f, 'local_expression', ''):
            doc = f'{operation} in {resource.label}'
            origins = []
            for origin in f.origins:
                source = index.resources.get(origin.key)
                label = (source.relation or source.label) if source else origin.relation
                fact = f'{label}.{origin.column}'
                if _literal(fact):
                    origins.append(fact)
            if origins:
                doc += '; known inputs: ' + ', '.join(dict.fromkeys(origins))
            doc += '.'
        columns.append(ColumnDef(col.name, col.type, doc))
    return _Evidence(tuple(columns), complete, resource.label)


def _supplement(evidence: _Evidence, advisory: tuple[ColumnDef, ...], *, model_comments=True) -> _Evidence:
    hints = {col.name: col for col in advisory}
    columns = []
    for col in evidence.columns:
        hint = hints.pop(col.name, None)
        if hint:
            # A hint can enrich a transformation, but cannot establish that a value changed.
            if evidence.source:
                doc, dtype = col.doc or hint.doc, col.type
            else:
                doc = hint.doc if model_comments and col.doc and _literal(hint.doc) else col.doc
                dtype = col.type or hint.type
            col = ColumnDef(col.name, dtype, doc)
        columns.append(col)
    if not evidence.complete:
        columns.extend(hints.values() if evidence.source else (ColumnDef(c.name, c.type) for c in hints.values()))
    return replace(evidence, columns=tuple(columns))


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
    replacements: dict[YamlPath, str | dict] = field(default_factory=dict)
    removals: list[YamlPath] = field(default_factory=list)

    def append(self, path: YamlPath, value: dict[str, Any] | list[Any]) -> None:
        existing = self.additions.get(path)
        if existing is None:
            self.additions[path] = value
        elif isinstance(existing, list) and isinstance(value, list):
            existing.extend(value)
        elif isinstance(existing, dict) and isinstance(value, dict):
            existing.update(value)
        else:
            raise TypeError(f'Cannot merge {type(value).__name__} into {type(existing).__name__} at {path!r}.')

    def extend_list(self, owner, path, key, items):
        if key in owner:
            self.append((*path, key), items)
        else:
            self.append(path, {key: items})

    def set(self, entry, path, key, value):
        if key not in entry:
            self.append(path, {key: value})
        elif value != entry[key]:
            self.replacements[(*path, key)] = value

    def fill(self, entry, path, key, value):
        if value and (key not in entry or entry[key] is None or isinstance(entry[key], str) and not entry[key].strip()):
            self.set(entry, path, key, value)

    def text(self, before, data, filename, *, doc=None):
        if not (self.additions or self.replacements or self.removals):
            return before
        if doc is None:
            doc = YamlFormDocument(before)
        patches = []
        for path, value in self.replacements.items():
            node = doc._node(path)
            spelling = _string(value) if isinstance(value, str) else json.dumps(value)
            if node.start == node.end:
                spelling = ' ' + spelling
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


def _row(col, evidence, dialect):
    entry = {'name': col.name}
    if evidence.source:
        doc = col.doc.strip() if _literal(col.doc) else ''
        entry['description'] = doc or _fallback(col.name, col.type, evidence.label)
        entry['config'] = {'meta': {}}
    elif col.doc:
        entry['description'] = col.doc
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
        lower = name.translate(_ASCII_FOLD)
        matches = folded.get(lower, ())
        if len(matches) > 1:
            raise DbtError(f'Ambiguous column spelling: {name!r}.')
        if matches:
            # A quoted mixed-case PostgreSQL output is not the unquoted lowercase name.
            if dialect != 'postgres' or matches[0] == lower:
                return matches[0]
    return None


def _column_meta(changes, entry, path):
    # Keep legacy column.meta in place. Writing both spellings is invalid in dbt.
    if 'meta' in entry:
        owner = entry
    elif 'config' not in entry or entry['config'] is None:
        changes.set(entry, path, 'config', {'meta': {}})
        return
    else:
        owner = entry['config']
        path = (*path, 'config')
        if not isinstance(owner, dict):
            raise DbtError('Source column config is not a mapping.')
    if owner.get('meta') is None:
        changes.set(owner, path, 'meta', {})
    elif not isinstance(owner['meta'], dict):
        raise DbtError('Source column meta is not a mapping.')


@dataclass
class _Rollup:
    facts: list[str] = field(default_factory=list)
    total: int = 0

    def add(self, name, detail):
        self.total += 1
        if self.total <= 8:
            # Leave Jinja docs in their authored context; never truncate a template into invalid dbt.
            detail = ' '.join(detail.split()) if _literal(detail) else ''
            if len(detail) > 160:
                detail = detail[:157].rstrip() + '...'
            self.facts.append(f'{name}: {detail}' if detail else name)

    def text(self):
        shown = '; '.join(self.facts)
        return shown if self.total == len(self.facts) else f'{shown}; and {self.total - len(self.facts)} more'


def _sync(changes, owner, path, evidence, dialect, *, inherited=(), selectors=False, add=True, rollup=None, review=None):
    known = {col.name: col for col in evidence.columns}
    folded = defaultdict(list)
    for name in known:
        folded[name.translate(_ASCII_FOLD)].append(name)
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
            if review is not None:
                review.append(DocColumn(entry['name'], 'checked', 'Removal drafted'))
            continue
        col = known.get(name)
        datatype = col.type if col else ''
        doc = col.doc if col else ''
        if evidence.source:
            doc = doc.strip() if _literal(doc) else ''
            if rollup is not None:
                authored = entry.get('description')
                detail = authored if isinstance(authored, str) and authored.strip() else doc
                rollup.add(entry['name'], detail or datatype or entry.get('data_type'))
            dtype = datatype or entry.get('data_type', '')
            doc = doc or _fallback(key, dtype if _literal(dtype) else '', evidence.label, declared=col is None)
            _column_meta(changes, entry, col_path)
        changes.fill(entry, col_path, 'description', doc)
        if review is not None:
            description = entry.get('description')
            if isinstance(description, str) and description.strip():
                review.append(DocColumn(entry['name'], 'checked', 'Authored description'))
            elif doc and (description is None or isinstance(description, str)):
                review.append(DocColumn(entry['name'], 'checked', 'Description drafted'))
            else:
                review.append(DocColumn(entry['name'], 'undocumented', 'No inferred description'))
        if evidence.source and datatype and (evidence.complete or name in evidence.visible_types):
            changes.set(entry, col_path, 'data_type', datatype)
        else:
            changes.fill(entry, col_path, 'data_type', datatype)
        seen.add(name)
    if add:
        new = []
        for name, col in known.items():
            if name not in seen:
                new.append(_row(col, evidence, dialect))
                if review is not None:
                    review.append(_drafted_column(new[-1]))
                if rollup is not None:
                    rollup.add(name, col.doc.strip() or col.type)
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


def _table_summary(rollup, ev):
    if rollup.total:
        coverage = 'Columns' if ev.complete else 'Documented columns (catalog incomplete)'
        return f'{coverage} in {ev.label}: {rollup.text()}'.rstrip('.') + '.'
    return f'{ev.label} has no columns.' if ev.complete else f'No column inventory available for {ev.label}.'


def _drafted_column(row):
    return DocColumn(row['name'], 'checked' if row.get('description') else 'undocumented', 'New column drafted')


def _plan_group(data, resources, dialect, warnings, changes, new_models, review):
    resource, ev = resources[0]
    if resource.kind == 'source':
        i, group = _entry(data, 'sources', resource.source)
        j, table = _entry(group, 'tables', resource.name)
        if 'overrides' in group:
            raise DbtError('Package source override.')
        path = ('sources', i, 'tables', j)
        authored = table.get('description')
        rollup = None if isinstance(authored, str) and authored.strip() else _Rollup()
        _sync(changes, table, path, ev, dialect, rollup=rollup, review=review)
        summary = authored
        if rollup is not None:
            summary = _table_summary(rollup, ev)
            changes.fill(table, path, 'description', summary)
        return i, resource.name, summary
    elif not resource.properties_path:
        if any(item.get('name') == resource.name for item in _entries(data, 'models')):
            raise DbtError(f'Model {resource.name!r} has an unbound properties entry.')
        row = {'name': resource.name}
        if ev.columns:
            row['columns'] = [_row(col, ev, dialect) for col in ev.columns]
            if review is not None:
                review.extend(map(_drafted_column, row['columns']))
        new_models.append(row)
    else:
        i, model = _entry(data, 'models', resource.name)
        if resource.version:
            _versioned(changes, model, ('models', i), resources, dialect, warnings)
        else:
            _sync(changes, model, ('models', i), ev, dialect, review=review)


def _missing(value):
    return value is None or isinstance(value, str) and not value.strip()


def _prior_source_docs(name, column, fact, ev):
    """Recognize only the exact placeholder emitted for this declaration, never a prefix."""
    dtype = column.data_type if _literal(column.data_type) else ''
    key = fact.name if fact else name
    return column.description in (_fallback(key, dtype, ev.label), _fallback(key, dtype, ev.label, declared=True))


def _group_summary(name, facts):
    return f'Documented tables in {name}: {facts.text()}'.rstrip('.') + '.'


def _describe_file(path, text, data, before, reviewed, dialect, describe, manifest, warnings):
    """Request only effective, validated YAML fields. Provider input never includes prose or projections."""
    staged = FileInventory(data)
    changes = _Changes()
    document = None
    written = set()  # Shared columns are staged once, even when multiple model versions inherit them.
    source_summaries = defaultdict(dict)
    for resource, ev in reviewed:
        key = resource.kind, resource.source, resource.name, resource.version
        old_columns, columns = before.effective(resource), staged.effective(resource)
        facts = {c.name: c for c in ev.columns}
        folded = defaultdict(list)
        for name in facts:
            folded[name.translate(_ASCII_FOLD)].append(name)
        prior = before.descriptions.get(key)
        inherited = resource.version and before.descriptions.get((*key[:3], ''))
        needs_table = _missing(prior) and (not resource.version or _missing(inherited))
        targets, metadata = {}, []
        # Earlier offline runs could see either fresh metadata or already documented columns.
        rollups = (_Rollup(), _Rollup()) if ev.source and not needs_table else ()
        for name, column in columns.items():
            entry = _at(data, column.path)
            fact = facts.get(_match(entry, facts, folded, dialect))
            old = old_columns.get(name)
            placeholder = old is not None and (ev.source and _prior_source_docs(name, old, fact, ev)
                          or not ev.source and fact and fact.doc and old.description == fact.doc)
            if rollups:
                hint = (fact.doc or fact.type) if fact else column.data_type
                prior_detail = old.description if old and not _missing(old.description) else ''
                rollups[0].add(name, hint if placeholder else prior_detail or hint)
                rollups[1].add(name, prior_detail or hint)
            needs_column = column.path not in written and (old is None or _missing(old.description) or placeholder)
            if not documentation_identifier(name):
                if needs_column:
                    warnings.append(f'{resource.label}: AI description skipped for a nonstandard column identifier.')
                continue
            metadata.append(DocumentationColumn(name, documentation_type(column.data_type), bool(needs_column)))
            if needs_column:
                targets[name] = column.path
        if any(prior == _table_summary(rollup, ev) for rollup in rollups):
            needs_table = True
        if not needs_table and not targets:
            continue
        request_name = f'{resource.name}_v{resource.version}' if resource.version else resource.name
        if not documentation_identifier(request_name):
            warnings.append(f'{resource.label}: AI descriptions skipped for a nonstandard table identifier.')
            continue
        relation = resource.relation if documentation_relation(resource.relation) else ''
        request = DocumentationRequest(resource.kind, request_name, relation, tuple(metadata), needs_table)
        if document is None:
            document = YamlFormDocument(text)
        if manifest:
            manifest.generating(resource, request.columns)
        result = describe(request)
        if needs_table:
            owner_path = staged.paths[key]
            changes.set(_at(data, owner_path), owner_path, 'description', result.description)
            if ev.source:
                source_summaries[resource.source][resource.name] = result.description
        for name, description in result.columns:
            col_path = targets[name]
            changes.set(_at(data, col_path), col_path, 'description', description)
            written.add(col_path)
        if manifest:
            manifest.prepared(resource, (DocColumn(name, 'checked' if col.documented or col.path in written
                                                   else 'undocumented') for name, col in columns.items()))

    # A generated source-group description should summarize the reviewed tables, not their offline placeholders.
    for i, group in enumerate(data.get('sources', []) or []):
        if not isinstance(group, dict) or not isinstance(group.get('name'), str):
            continue
        name = group['name']
        if name not in source_summaries:
            continue
        old, new = _Rollup(), _Rollup()
        for table in _entries(group, 'tables'):
            t = table.get('name')
            if not isinstance(t, str):
                continue
            key = 'source', name, t, ''
            if key in before.descriptions:
                old.add(t, before.descriptions[key])
            new.add(t, source_summaries[name].get(t, table.get('description')))
        prior = before.groups.get(name)
        if _missing(prior) or prior == _group_summary(name, old):
            changes.set(group, ('sources', i), 'description', _group_summary(name, new))
    return changes.text(text, data, path, doc=document)


def _plan_file(path, before, groups, dialect, warnings, discovered, manifest, describe):
    text = before.text
    if all(not line or line.startswith('#') for line in map(str.strip, text.splitlines())):
        nl = '\r\n' if '\r\n' in text else '\r' if '\r' in text else '\n'
        text += (nl if text and not text.endswith(('\r', '\n')) else '') + 'version: 2' + nl
    data, _ = _yaml_document(text, path)
    original = manifest.version_inventories.pop(path, None) if manifest else None
    if original is None and (manifest or describe):
        original = FileInventory(data)
    reviewed = []
    new_groups, new_tables = {}, defaultdict(list)
    changes = _Changes()
    new_models = []
    source_tables = defaultdict(_Rollup)
    for resources in groups.values():
        edits = _Changes()
        resource, ev = resources[0]
        review = [] if manifest and manifest.progress and not resource.version and describe is None else None
        try:
            if manifest:
                manifest.report(f'Preparing {resource.label}')
            if found := discovered.get(resource.key):
                rollup = _Rollup()
                columns = []
                for col in ev.columns:
                    columns.append(_row(col, ev, dialect))
                    rollup.add(col.name, col.doc.strip() or col.type)
                summary = _table_summary(rollup, ev)
                row = {'name': resource.name, 'description': summary, 'columns': columns}
                if found.new_group:
                    if found.source not in new_groups:
                        new_groups[found.source] = {'name': found.source, 'schema': found.schema,
                            'quoting': {'schema': True, 'identifier': True}, 'tables': []}
                    new_groups[found.source]['tables'].append(row)
                    source_tables[found.source].add(resource.name, summary)
                else:
                    i, _ = _entry(data, 'sources', found.source)
                    new_tables[i].append(row)
                    source_tables[i].add(resource.name, summary)
                if review is not None:
                    manifest.prepared(resource, map(_drafted_column, columns))
                reviewed.append((resource, ev))
                continue
            table = _plan_group(data, resources, dialect, warnings, edits, new_models, review)
            if review is not None:
                manifest.prepared(resource, review)
        except DbtError as exc:
            warnings.append(f'{resources[0][0].label}: skipped: {exc}')
            if manifest:
                manifest.skipped((r for r, _ in resources), str(exc))
            continue
        reviewed.extend(resources)
        changes.additions.update(edits.additions)
        changes.replacements.update(edits.replacements)
        changes.removals.extend(edits.removals)
        if table is not None:
            group, name, summary = table
            source_tables[group].add(name, summary)
    for i, facts in source_tables.items():
        if isinstance(i, str):
            new_groups[i]['description'] = _group_summary(i, facts)
            continue
        group = data['sources'][i]
        summary = _group_summary(group['name'], facts)
        changes.fill(group, ('sources', i), 'description', summary)
    for i, tables in new_tables.items():
        changes.extend_list(data['sources'][i], ('sources', i), 'tables', tables)
    if new_groups:
        changes.extend_list(data, (), 'sources', list(new_groups.values()))
    if new_models:
        changes.extend_list(data, (), 'models', new_models)
    text = changes.text(text, data, path)
    if describe is not None:
        text = _describe_file(path, text, data, original, reviewed, dialect, describe, manifest, warnings)
    if manifest:
        changed = text != before.text
        manifest.finish_file(path, original, FileInventory(data) if changed else original,
                             ((r, ev.complete) for r, ev in reviewed), changed)
    return text


def plan_project_docs(project: DbtFiles, index: DbtIndex, schema: SchemaContext, dialect: str,
                      read_file: Callable[[str], DbtFile], *,
                      advisory: Mapping[str, tuple[ColumnDef, ...]] | None = None,
                      manifest: DocManifest | None = None, discover: bool = False,
                      describe: Describe | None = None,
                      target_schema: str | None = None, target=None) -> tuple[tuple[DbtDraft, ...], tuple[str, ...]]:
    """Keep artifact hints out of projection analysis and its independent completeness proof."""
    if index.project.root != project.root or index.dialect != dialect:
        raise DbtError('Project or dialect changed before documentation planning.')
    dialect = {'postgresql': 'postgres', 'd1': 'sqlite'}.get(dialect, dialect)
    warnings = list(index.warnings)
    ignored = DbtIgnore(project)
    by_path = defaultdict(lambda: defaultdict(list))
    properties = set(index.properties_paths)
    locals_ = [r for r in index.resources.values() if r.kind in {'model', 'source'} and r.path
               and r.package == index.package]
    if manifest:
        manifest.scaffold(locals_, index)
    discovered = {}
    if discover and schema.tables:
        candidates, notes = discover_sources(index, schema, read_file, target_schema=target_schema, target=target)
        warnings.extend(notes)
        added = []
        for f in candidates:
            key = f'discovered:{(f.path, f.source, f.name)!r}'
            discovered[key] = f
            added.append(DbtResource(key, 'source', f.name, path=f.path, package=index.package,
                                     source=f.source, relation=f.table.name))
        locals_.extend(added)
        if manifest and added:
            manifest.scaffold(added, index)

    def skip(resource, warning):
        warnings.append(warning)
        if manifest:
            manifest.skipped((resource,), warning)

    counts = Counter((r.kind, r.source, r.name, r.version) for r in locals_)
    for resource in locals_:
        if counts[resource.kind, resource.source, resource.name, resource.version] != 1:
            skip(resource, f'{resource.label}: ambiguous local declarations; skipped.')
            continue
        path = resource.path if resource.kind == 'source' else resource.properties_path
        if not path:
            if any(not warning.startswith('Artifact ignored:') for warning in index.warnings):
                skip(resource, f'{resource.label}: incomplete declaration inventory; no new file proposed.')
                continue
            sibling = Path(resource.path).with_suffix('.yaml').as_posix()
            path = sibling if sibling in properties else Path(resource.path).with_suffix('.yml').as_posix()
            if not properties_name(path):
                path = Path(resource.path).with_suffix('.properties.yml').as_posix()
            if ignored.match_file(path):
                skip(resource, f'{path}: ignored properties destination; skipped.')
                continue
        try:
            if not properties_name(path) or nested_owner(project, path):
                raise DbtError('Not a properties destination owned by this project.')
            if found := discovered.get(resource.key):
                cols = found.table.columns
                ev = _Evidence(cols, schema.has_complete_columns(found.table), found.table.name, source=True,
                               visible_types=frozenset(c.name for c in cols if c.type))
            else:
                ev = _evidence(index, resource, schema, dialect)
            if advisory and (hints := advisory.get(resource.key)):
                ev = _supplement(ev, hints, model_comments=describe is None)
            spellings = [c.name if dialect == 'postgres' else c.name.translate(_ASCII_FOLD) for c in ev.columns]
            if len(set(spellings)) != len(spellings) or any(
                not _resource_name(c.name) or c.type and not _literal(c.type) for c in ev.columns
            ):
                skip(resource, f'{resource.label}: ambiguous or invalid output columns; skipped.')
                continue
            if not ev.complete:
                warnings.append(f'{resource.label}: incomplete column evidence; existing declarations retained.')
            if manifest:
                manifest.compared(resource, ev.columns, ev.complete)
            by_path[path][resource.kind, resource.source, resource.name].append((resource, ev))
        except DbtError as exc:
            skip(resource, f'{resource.label}: {exc}')
    drafts = []
    for path, groups in sorted(by_path.items()):
        try:
            project.editable_path(path)
            before = read_file(path)
            if path not in properties and (before.revision or before.text):
                raise DbtError('Existing destination is outside the indexed properties inventory.')
            if path in properties and before.text != index.read(path):
                raise DbtError('Authored properties changed; rebuild the documentation plan.')
            text = _plan_file(path, before, groups, dialect, warnings, discovered, manifest, describe)
            if text != before.text:
                drafts.append(DbtDraft(path, before, text))
        except (DbtError, YamlFormError, RecursionError, OverflowError) as exc:
            warnings.append(f'{path}: skipped: {exc}')
            if manifest:
                manifest.skipped((r for rows in groups.values() for r, _ in rows), str(exc))
    return tuple(drafts), tuple(dict.fromkeys(warnings))
