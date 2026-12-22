"""Read advisory documentation metadata from one target-scoped dbt docs invocation."""
from pathlib import Path
import os
import re
from typing import Any, TypeGuard

from datapug_dbt.dbt import DbtError, _ARTIFACT_SCHEMA, _artifact_directory
from datapug_dbt.dbt_index import DbtIndex, DbtResource, _resource_name
from datapug_dbt.dbt_profiles import DbtTarget
from datapug_dbt.dbt_run import _INVOCATION_ID, _RESULT_SCHEMA, _metadata, _read_current, _unchanged
from datapug.sql import ColumnDef, relation_parts


_SCHEMA = re.compile(r'https://schemas\.getdbt\.com/dbt/catalog/v1\.json')
_MAX_RESOURCES = 10_000
_MAX_COLUMNS = 2_000


def _text(value: object, limit: int, *, multiline: bool = False) -> TypeGuard[str]:
    return (isinstance(value, str) and len(value) <= limit
            and not any(token in value for token in ('{{', '{%', '{#'))
            and all(c.isprintable() or multiline and c in '\r\n\t' for c in value))


def _columns(table: dict) -> tuple[ColumnDef, ...]:
    rows = table.get('columns')
    if not isinstance(rows, dict) or len(rows) > _MAX_COLUMNS:
        raise ValueError
    ordered = {}
    for key, row in rows.items():
        if not isinstance(row, dict) or not _resource_name(key) or not key.isprintable() or row.get('name') != key:
            raise ValueError
        ordinal, datatype, comment = row.get('index'), row.get('type'), row.get('comment')
        if (type(ordinal) is not int or ordinal < 0 or ordinal in ordered or not _text(datatype, 256)
                or comment is not None and not _text(comment, 2048, multiline=True)):
            raise ValueError
        ordered[ordinal] = ColumnDef(key, datatype, comment or '')
    return tuple(ordered[i] for i in sorted(ordered))


def _matches(index: DbtIndex, resource: DbtResource, node: dict, table: dict, uid: str, target: DbtTarget) -> bool:
    meta, config = table.get('metadata'), node.get('config')
    original = node.get('original_file_path')
    if (not isinstance(meta, dict) or not isinstance(config, dict) or config.get('enabled', True) is not True
            or config.get('materialized') == 'ephemeral' or not isinstance(original, str)
            or original.replace('\\', '/') != resource.path
            or node.get('unique_id') != uid or table.get('unique_id') != uid
            or node.get('resource_type') != resource.kind or node.get('package_name') != resource.package
            or node.get('name') != resource.name):
        return False
    identity = (meta.get('database'), meta.get('schema'), meta.get('name'))
    name_field = 'identifier' if resource.kind == 'source' else 'alias'
    if (not all(_resource_name(part) for part in identity) or identity[0] != target.database
            or (node.get('database'), node.get('schema'), node.get(name_field)) != identity):
        return False
    # dbt's catalog lookup folds case; verify exact physical identifiers before importing comments.
    if resource.kind == 'source':
        parts = relation_parts(resource.relation, dialect=index.dialect)
        return node.get('source_name') == resource.source and parts in (identity, identity[1:])
    raw = node.get('raw_code')
    version = node.get('version')
    return ((version is None and not resource.version or type(version) in (int, float, str) and str(version) == resource.version)
            and isinstance(raw, str)
            and raw.strip().replace('\r\n', '\n') == index.read(resource.path).strip().replace('\r\n', '\n'))


def advisory_catalog(index: DbtIndex, target: DbtTarget) -> tuple[dict[str, tuple[ColumnDef, ...]], tuple, str]:
    project = index.project
    directory = _artifact_directory(project.config, target)
    files = ('catalog.json', 'manifest.json', 'run_results.json')
    paths = tuple(project._path((directory / name).as_posix()) for name in files)
    if not paths[0].exists():
        return {}, (), ''
    try:
        raw_snapshots = tuple(_read_current(p, parse=True) for p in paths)
        snapshots: list[tuple[tuple[int, int, int, int, int, str], dict[str, Any]]] = []
        for p, item in zip(paths, raw_snapshots, strict=True):
            if item is None or not _unchanged(p, item[0][:-1]):
                raise ValueError
            snapshots.append(item)
        catalog, manifest, results = (item[1] for item in snapshots)
        header = catalog.get('metadata')
        invocation = header.get('invocation_id') if isinstance(header, dict) else None
        if not isinstance(invocation, str) or not _INVOCATION_ID.fullmatch(invocation):
            raise ValueError
        _metadata(catalog, _SCHEMA, invocation)
        meta = _metadata(manifest, _ARTIFACT_SCHEMA, invocation)
        _metadata(results, _RESULT_SCHEMA, invocation)
        args = results.get('args')
        if (catalog.get('errors') not in (None, []) or meta.get('project_name') != index.package
                or meta.get('adapter_type') != target.adapter or target.adapter != index.dialect
                or not isinstance(args, dict) or args.get('which') != 'generate'
                or args.get('target') != target.name or args.get('profile') != target.profile
                or not isinstance(args.get('project_dir'), str)
                or os.path.normcase(str(Path(args['project_dir']))) != os.path.normcase(str(project.root))
                or not isinstance(args.get('profiles_dir'), str)
                or os.path.normcase(str(Path(args['profiles_dir']))) != os.path.normcase(str(target.profiles_dir))
                or not isinstance(args.get('target_path'), str) or project.root / args['target_path'] != project.root / directory):
            raise ValueError
        for group in ('nodes', 'sources'):
            for document in (catalog, manifest):
                if not isinstance(document.get(group), dict) or len(document[group]) > _MAX_RESOURCES:
                    raise ValueError
    except (ValueError, RecursionError, OSError):
        raise DbtError(f'Cannot verify {directory.as_posix()}/catalog.json against the selected project, profile, target and invocation.') from None
    evidence = {}
    for resource in index.resources.values():
        if not resource.path or resource.package != index.package or resource.kind not in {'model', 'source'}:
            continue
        group = 'sources' if resource.source else 'nodes'
        uid = '.'.join(filter(None, (resource.kind, resource.package, resource.source, resource.name)))
        if resource.version:
            uid += '.v' + resource.version
        node, table = manifest[group].get(uid), catalog[group].get(uid)
        if isinstance(node, dict) and isinstance(table, dict) and _matches(index, resource, node, table, uid, target):
            try:
                columns = _columns(table)
            except ValueError:
                continue  # An invalid row makes this relation ambiguous, not the rest of the catalog.
            if columns:
                evidence[resource.key] = columns
    note = (f'{directory.as_posix()}/catalog.json: advisory column metadata for {len(evidence)} local resource(s) '
            f'from target {target.name!r}. Not proof of the current warehouse schema or a test result.')
    return evidence, tuple(item[0] for item in snapshots), note
