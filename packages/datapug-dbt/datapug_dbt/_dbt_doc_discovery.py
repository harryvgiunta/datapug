"""Find undeclared live relations whose physical and authored ownership are unambiguous."""
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, TemplateSyntaxError, nodes

from datapug_dbt._dbt_properties import properties_name
from datapug_dbt.dbt import DbtError, _artifact_directory, _load_manifest
from datapug_dbt.dbt_files import DbtFile
from datapug_dbt.dbt_ignore import DbtIgnore
from datapug_dbt.dbt_index import DbtIndex, DbtResource, _resource_name, _tags, _yaml_document
from datapug_dbt.dbt_profiles import DbtTarget
from datapug_dbt.dbt_source_edits import _document, _enabled, _entries, _validate
from datapug.sql import SchemaContext, TableDef, _ASCII_FOLD, relation_parts


@dataclass(frozen=True, slots=True)
class DiscoveredSource:
    path: str
    source: str
    schema: str
    name: str
    table: TableDef
    new_group: bool


_UNKNOWN = object()
_KEYS = {'alias', 'schema', 'target_schema', 'target_database', 'database', 'materialized'}


def _identifier(value: object, quoted: bool, dialect: str) -> str | None:
    if not _resource_name(value) or not value.strip() or not value.isprintable():
        return None
    if not quoted:
        parts = relation_parts(value, dialect=dialect)
        if not parts or len(parts) != 1:
            return None
        value = parts[0]
    return value if dialect == 'postgres' else value.translate(_ASCII_FOLD)


def _quoting(*owners):
    policy = {}
    for owner in owners:
        value = owner.get('quoting', {})
        if not isinstance(value, dict) or any(type(v) is not bool for v in value.values()):
            raise DbtError('Relation quoting is not a literal mapping.')
        policy.update(value)
    return policy


def _settings(owner):
    if not isinstance(owner, dict):
        raise DbtError('Model configuration is not a literal mapping.')
    return {k.removeprefix('+'): v for k, v in owner.items() if isinstance(k, str) and k.removeprefix('+') in _KEYS}


_JINJA = Environment()


def _config_expression(text):
    """Read literal identity kwargs; a dynamic alias should not also erase a known schema."""
    try:
        template = _JINJA.parse('{{ ' + text + ' }}')
    except (TemplateSyntaxError, RecursionError):
        return None
    output = template.body[0]
    if not isinstance(output, nodes.Output) or len(output.nodes) != 1:
        return None
    call = output.nodes[0]
    if (not isinstance(call, nodes.Call) or not isinstance(call.node, nodes.Name) or call.node.name != 'config'
            or call.dyn_args or call.dyn_kwargs or len(call.args) > 1):
        return None
    fields = {}
    if call.args:
        mapping = call.args[0]
        if not isinstance(mapping, nodes.Dict):
            return None
        for pair in mapping.items:
            if not isinstance(pair.key, nodes.Const) or not isinstance(pair.key.value, str):
                return None
            fields[pair.key.value] = pair.value
    fields.update((kw.key, kw.value) for kw in call.kwargs)
    return {k: v.value if isinstance(v, nodes.Const) else _UNKNOWN for k, v in fields.items() if k in _KEYS}


def _inline_settings(index: DbtIndex, path: str):
    unknown = dict.fromkeys(_KEYS, _UNKNOWN)
    if path.lower().endswith('.py'):
        return unknown  # Python model bodies are executable, not indexed SQL.
    text = index.read(path)
    if 'config' not in text:
        return {}
    result = {}
    depth = 0
    for tag in _tags(text, strict=True):
        words = tag.tokens
        if not words:
            continue
        first = words[0]
        if tag.kind == '%' and first.text.startswith('end'):
            depth = max(0, depth - 1)
        if any(w.text == 'config' and not (i + 2 < len(words) and words[i + 1].text == '.'
                                           and words[i + 2].text in {'get', 'require', 'meta_get', 'meta_require'})
               for i, w in enumerate(words)):
            start = words[1].start if len(words) > 1 and first.text == 'do' else tag.body_start
            settings = _config_expression(text[start:tag.body_end])
            if settings is None:
                return unknown
            result.update(dict.fromkeys(settings, _UNKNOWN) if depth else settings)
        if tag.kind == '%' and first.text in {'if', 'for', 'macro', 'call', 'block', 'filter', 'with'}:
            depth += 1
    return result


def _model_identity(index: DbtIndex, resource: DbtResource, roots, props, target_schema, database, custom):
    kind = resource.kind
    group = kind + 's'
    tree = index.project.config.get(group, {})
    path = Path(resource.path)
    root = max((r for r in roots if path.is_relative_to(r)), key=lambda p: len(p.parts), default=None)
    cfg = _settings(tree)
    if root is not None:
        fqn = (index.package, *path.relative_to(root).parent.parts, resource.name)
        if resource.version:
            fqn += ('v' + resource.version,)
        for part in fqn:
            if part not in tree:
                break
            tree = tree[part]
            cfg.update(_settings(tree))
    cfg.update(props.get((resource.properties_path or resource.path, group, resource.name, ''), {}))
    if resource.version:
        cfg.update(props.get((resource.properties_path, group, resource.name, resource.version), {}))
    if kind == 'model' or kind == 'snapshot' and path.suffix.lower() == '.sql':
        cfg.update(_inline_settings(index, resource.path))
    if cfg.get('materialized') == 'ephemeral' and 'materialized' not in custom:
        return None
    policy = _quoting(index.project.config)
    ident = lambda v, key: _identifier(v, policy.get(key, True), index.dialect)
    database_setting = cfg.get('target_database', cfg.get('database')) if kind == 'snapshot' else cfg.get('database')
    db = ident(database_setting, 'database')
    if database and db and database != db and 'database' not in custom:
        return None
    alias = cfg.get('alias') or (resource.name + '_v' + resource.version.replace('.', '_') if resource.version else resource.name)
    name = None if 'alias' in custom else ident(alias.strip() if isinstance(alias, str) else alias, 'identifier')
    ns = target_schema
    if kind == 'snapshot' and cfg.get('target_schema'):
        ns = cfg['target_schema']
    elif cfg.get('schema'):
        suffix = cfg['schema']
        ns = (f'{target_schema}_{suffix.strip()}' if target_schema and _resource_name(suffix) and index.dialect == 'postgres' else None)
    return (None if 'schema' in custom else ident(ns, 'schema'), name)


def _artifact_exclusions(index, target, database, excluded):
    if target is None:
        return
    directory = _artifact_directory(index.project.config, target)
    if not index.project._path((directory / 'manifest.json').as_posix()).exists():
        return
    manifest = _load_manifest(directory, index.project._path, index.package, target)
    entries = manifest.get('nodes', {})
    if not isinstance(entries, dict):
        raise DbtError('Manifest node inventory is invalid.')
    for node in entries.values():
        if not isinstance(node, dict) or node.get('resource_type') not in {'model', 'seed', 'snapshot'}:
            continue
        relation = node.get('relation_name')
        parts = relation_parts(relation, dialect=index.dialect) if isinstance(relation, str) else None
        if parts and len(parts) in (2, 3):
            db = parts[0] if len(parts) == 3 else node.get('database')
            if not database or not db or database == db:
                excluded.add((_identifier(parts[-2], True, index.dialect), _identifier(parts[-1], True, index.dialect)))


def _model_properties(data, path, props):
    for kind in ('models', 'seeds', 'snapshots'):
        for item in _entries(data, kind, path):
            name = item.get('name')
            if not _enabled(item, path):
                raise DbtError(f'{path}: disabled {kind} may have existing outputs outside the active dbt index.')
            if _resource_name(name):
                props[path, kind, name, ''] = _settings(item.get('config', {}))
                for spec in _entries(item, 'versions', path):
                    if not _enabled(spec, path):
                        raise DbtError(f'{path}: a disabled model version may still have a physical output.')
                    props[path, kind, name, str(spec.get('v'))] = _settings(spec.get('config', {}))


def _resource_outputs(index, props, target_schema, database) -> Iterator[tuple[DbtResource, tuple[str | None, str | None]]]:
    project, dialect = index.project, index.dialect
    key = lambda v: _identifier(v, True, dialect)
    custom = {part for part in ('alias', 'schema', 'database') for m in index.macros
              if m.name.split('__')[-1] == f'generate_{part}_name' and m.package not in {'dbt', 'dbt_postgres', 'dbt_sqlite'}}
    # Helper macros may configure their calling model; retain only the known axes.
    for path in {m.path for m in index.macros if m.path}:
        custom.update(_inline_settings(index, path))
    if 'target_schema' in custom:
        custom.add('schema')
    if 'target_database' in custom:
        custom.add('database')
    resource_roots = {}
    for r in index.resources.values():
        if r.kind not in {'source', 'model', 'seed', 'snapshot'}:
            continue
        if r.relation:
            parts = relation_parts(r.relation, dialect=dialect)
            if parts and len(parts) in {2, 3} and (len(parts) == 2 or not database or parts[0] == database):
                yield r, (key(parts[-2]), key(parts[-1]))
        if r.kind == 'source' or not r.path:
            continue
        if r.kind not in resource_roots:
            folders = project.directories(r.kind + '-paths', r.kind + 's')
            resource_roots[r.kind] = tuple(f.relative_to(project.root) for f in folders)
        identity = _model_identity(index, r, resource_roots[r.kind], props, target_schema, database, custom)
        if identity is not None:
            yield r, identity


def model_output_patterns(index: DbtIndex, target: DbtTarget | None) -> set[tuple[str | None, str | None]]:
    """Possible physical outputs, for vetoing AI source registration even without an exact model binding."""
    props = {}
    for path in index.properties_paths:
        text = index.read(path)
        if any(line.strip() and not line.lstrip().startswith('#') for line in text.splitlines()):
            _model_properties(_document(text, path)[0], path, props)
    database = target.database if target else None
    outputs = {identity for r, identity in _resource_outputs(index, props, target.schema if target else None, database)
               if r.kind != 'source'}
    _artifact_exclusions(index, target, database, outputs)
    return outputs


def discover_sources(index: DbtIndex, schema: SchemaContext, read_file: Callable[[str], DbtFile], *,
                     target_schema: str | None = None, target: DbtTarget | None = None
                     ) -> tuple[tuple[DiscoveredSource, ...], tuple[str, ...]]:
    """Only a live table can be proposed; unknown model identity components veto matching candidates."""
    if not schema.tables:
        return (), ()
    if any(not warning.startswith('Artifact ignored:') for warning in index.warnings):
        return (), ('New source discovery skipped: the project index has unresolved warnings.',)
    try:
        return _discover(index, schema, read_file, target_schema or schema.default_schema, target)
    except (DbtError, OSError, RecursionError) as exc:
        return (), (f'New source discovery skipped: {exc}',)


def _discover(index, schema, read_file, target_schema, target):
    project, dialect = index.project, index.dialect
    roots = project.directories('model-paths', 'models')
    group_names, routes, blocked = Counter(), defaultdict(list), set()
    excluded, props = set(), {}
    database = schema.pg_visibility.database if schema.pg_visibility else None
    key = lambda v: _identifier(v, True, dialect)
    for path in index.properties_paths:
        text = index.read(path)
        if not any(line.strip() and not line.lstrip().startswith('#') for line in text.splitlines()):
            continue
        data, _ = _yaml_document(text, path)
        _model_properties(data, path, props)
        for group in _entries(data, 'sources', path):
            name = group.get('name')
            if not _resource_name(name):
                raise DbtError(f'{path}: source name is not literal.')
            policy = _quoting(project.config, group)
            ns = _identifier(group.get('schema', name), policy.get('schema', True), dialect)
            db = _identifier(group.get('database'), policy.get('database', True), dialect)
            group_names[name] += 1
            if group.get('database') is not None and database and db and db != database:
                continue
            if ns is None:
                raise DbtError(f'{path}: source {name!r} has an unresolved physical schema.')
            enabled = (_enabled(group, path) and 'overrides' not in group and properties_name(path)
                       and any((project.root / path).is_relative_to(root) for root in roots)
                       and (group.get('database') is None or db and db == database))
            routes[ns].append((path, name, policy.get('identifier', True), enabled))
            for item in _entries(group, 'tables', path):
                table_policy = _quoting(project.config, group, item)
                table_schema = _identifier(group.get('schema', name), table_policy.get('schema', True), dialect)
                physical = item.get('identifier', item.get('name'))
                excluded.add((table_schema, _identifier(physical, table_policy.get('identifier', True), dialect)))
                logical = item.get('name')
                if not _resource_name(logical):
                    raise DbtError(f'{path}: source table name is not literal.')
                blocked.add((name, logical))
    excluded.update(identity for _, identity in _resource_outputs(index, props, target_schema, database))
    _artifact_exclusions(index, target, database, excluded)

    default = ''
    if not group_names and key(target_schema) and roots:
        default = (roots[0] / 'sources.yml').relative_to(project.root).as_posix()
        default = _validate(project, default, roots, DbtIgnore(project))
        if default not in index.properties_paths and read_file(default).text:
            raise DbtError(f'{default}: destination is not in the project inventory.')
        routes[key(target_schema)].append((default, target_schema, True, True))
    results, warnings = [], set()
    for table in schema.tables:
        parts = relation_parts(table.name, dialect=dialect)
        if parts and len(parts) == 1 and dialect != 'postgres' and schema.default_schema:
            parts = (schema.default_schema, *parts)
        if not parts or len(parts) != 2:
            continue
        ns, name = map(key, parts)
        if (not ns or not name or ns not in routes or ns.startswith('pg_') or ns == 'information_schema'
                or dialect == 'sqlite' and name.startswith('sqlite_')):
            continue
        if (ns, name) in excluded:
            continue
        if (any(p in excluded for p in ((ns, None), (None, name), (None, None)))
                or schema.visible_table(parts, dialect) is not table):
            warnings.add('Skipped live tables with ambiguous physical ownership or catalog identity.')
            continue
        matches = routes[ns]
        path, group, quoted, enabled = matches[0]
        if (len(matches) != 1 or not enabled or group_names[group] > 1 or (group, parts[1]) in blocked
                or _identifier(parts[1], quoted, dialect) != name or not index.missing_source(group, parts[1])):
            warnings.add(f'Skipped new sources in {parts[0]!r} without a unique writable source binding.')
            continue
        results.append(DiscoveredSource(path, group, parts[0], parts[1], table, bool(default)))
    return tuple(sorted(results, key=lambda r: (r.path, r.source, r.name))), tuple(sorted(warnings))
