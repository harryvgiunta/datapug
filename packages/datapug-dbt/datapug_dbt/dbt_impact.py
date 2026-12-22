"""Compare a draft with an explicitly chosen local dbt manifest. Never run dbt."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
import json
import ntpath
import re
from threading import Event
from time import monotonic
from typing import Any, TypeGuard

from psycopg import sql as pg

from datapug_dbt.dbt import DbtError, _artifact_directory, _linked, _yaml
from datapug_dbt.dbt_analysis import analyze_native_sql, documentation_projection
from datapug_dbt.dbt_index import DbtIndex, DbtResource
from datapug_dbt.dbt_profiles import DbtTarget, DbtTargetSettings, PostgresRoute, verify_postgres_route
from datapug_dbt.dbt_run import _read_current, _stat_key, _unchanged, invocation_route
from datapug.engine import DataSource, execute_sql
from datapug.sql import SchemaContext, quote_identifier, relation_name, relation_parts

_MANIFEST = re.compile(r'https://schemas\.getdbt\.com/dbt/manifest/v([4-9]|1\d)\.json\Z')
_RESULTS = re.compile(r'https://schemas\.getdbt\.com/dbt/run-results/v(?:[1-9]|1\d)\.json\Z')
_UID = re.compile(r'[\w-]+(?:\.[\w-]+){2,}')
_GROUPS = {'nodes', 'exposures', 'metrics', 'semantic_models', 'saved_queries', 'unit_tests'}
_SINGULAR = {'exposures': 'exposure', 'metrics': 'metric', 'semantic_models': 'semantic_model',
             'saved_queries': 'saved_query', 'unit_tests': 'unit_test'}


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _label(value: object, limit: int = 256) -> TypeGuard[str]:
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()


@dataclass(frozen=True)
class Artifact:
    path: Path
    stamp: tuple

    def check(self) -> None:
        if not _unchanged(self.path, self.stamp[:-1]):
            raise DbtError('A reviewed artifact changed. Load the baseline again.')


def _artifact(path: Path) -> tuple[Artifact, dict]:
    found = _read_current(path, parse=True)
    if not found or not isinstance(found[1], dict):
        raise DbtError(f'Cannot verify {path.name} as a bounded regular local dbt artifact.')
    return Artifact(path, found[0]), found[1]


def _selected(root: Path, value: str) -> Path:
    if (not _label(value, 4096) or value.startswith(('//', '\\\\')) or ntpath.isreserved(value)
            or '..' in Path(value).parts or Path(value).drive and not Path(value).is_absolute()):
        raise DbtError('Choose a local manifest.json file or its directory, without links or traversal.')
    path = root / value
    if any(_linked(part) for part in (*reversed(path.parents), path)):
        raise DbtError('Choose a regular local manifest, not a linked path.')
    if path.is_dir():
        path /= 'manifest.json'
    if path.name != 'manifest.json':
        raise DbtError('Choose manifest.json or its local directory.')
    return path


def _manifest(data: dict, package: str) -> str:
    header = _object(data.get('metadata'))
    version = header.get('dbt_schema_version')
    match = _MANIFEST.fullmatch(version) if isinstance(version, str) else None
    if not match:
        raise DbtError('Unsupported or missing dbt manifest schema (expected v9 through v12).')
    if not package or header.get('project_name') != package or not isinstance(data.get('nodes'), dict):
        raise DbtError('Manifest project identity or nodes do not match the current project.')
    return match[1]


def _uid(item: DbtResource) -> str:
    return f'{item.kind}.{item.package}.{item.name}' + (f'.v{item.version}' if item.version else '')


def _node(data: dict, item: DbtResource) -> dict | None:
    uid = _uid(item)
    node = data['nodes'].get(uid)
    if any(k != uid and _object(v).get('unique_id') == uid for k, v in data['nodes'].items()):
        raise DbtError('Duplicate or inconsistent model identity in manifest.')
    if uid not in data['nodes']:
        return None
    if (not isinstance(node, dict) or node.get('unique_id') != uid or node.get('resource_type') != 'model'
            or node.get('package_name') != item.package or node.get('name') != item.name
            or str(node.get('version') if node.get('version') is not None else '') != item.version
            or _object(node.get('config')).get('enabled') is False):
        raise DbtError('Manifest model identity/version is inconsistent; comparison refused.')
    return node


def _consumers(data: dict, root: str) -> tuple[tuple[str, ...], bool]:
    downstream = defaultdict(list)
    partial = any(k not in data for k in ('exposures', 'metrics'))
    count = edges = 0
    for group in sorted(_GROUPS):
        collection = data.get(group, {})
        if not isinstance(collection, dict):
            partial = True
            continue
        count += len(collection)
        if count > 20_000:
            raise DbtError('Manifest exceeds the impact graph resource bound.')
        for uid, node in collection.items():
            node = _object(node)
            kind, package, name = (node.get(k) for k in ('resource_type', 'package_name', 'name'))
            if not (_label(uid, 512) and _UID.fullmatch(uid) and node.get('unique_id') == uid
                    and _label(package) and _label(name) and uid.split('.')[:2] == [kind, package]
                    and (group == 'nodes' or kind == _SINGULAR[group])):
                partial = True
                continue
            if _object(node.get('config')).get('enabled') is False:
                continue
            parents = _object(node.get('depends_on')).get('nodes')
            if not isinstance(parents, list) or not all(isinstance(p, str) for p in parents):
                partial = True
                continue
            edges += len(parents)
            if edges > 80_000:
                raise DbtError('Manifest exceeds the impact graph dependency bound.')
            for parent in parents:
                downstream[parent].append(uid)
    seen, queue = {root}, deque([root])
    while queue:
        for child in downstream[queue.popleft()]:
            if child not in seen:
                seen.add(child)
                queue.append(child)
    return tuple(sorted(seen - {root})), partial


def _changes(before: dict[str, str], after: dict[str, str], *, complete: bool) -> tuple[str, ...]:
    changes = []
    for name in sorted(before.keys() | after.keys()):
        if name not in after:
            changes.append(('- ' if complete else 'Only identified in baseline: ') + name)
        elif name not in before:
            changes.append(('+ ' if complete else 'Only identified in draft: ') + name)
        elif before[name] != after[name]:
            changes.append(f'{name}: {before[name] or "type unknown"} -> {after[name] or "type unknown"}')
    if not changes:
        changes.append('No differences in identified fields.' if complete else 'No proved field changes; incomplete evidence.')
    return tuple(changes)


def _local_properties(index: DbtIndex, item: DbtResource) -> tuple[dict, dict]:
    if not item.properties_path:
        return {}, {}
    models = _yaml(index.read(item.properties_path), Path(item.properties_path)).get('models')
    if not isinstance(models, list):
        return {}, {}
    match = [m for m in models if isinstance(m, dict) and m.get('name') == item.name]
    if len(match) != 1:
        return {}, {}
    model = match[0]
    versions = model.get('versions', [])
    version = next((v for v in versions if isinstance(v, dict) and str(v.get('v')) == item.version), {}) if isinstance(versions, list) else {}
    return model, version


def _contract(index: DbtIndex, item: DbtResource, node: dict) -> tuple[str, ...]:
    model, version = _local_properties(index, item)
    old = _object(_object(node.get('config')).get('contract')).get('enforced')
    new = _object(_object(version.get('config')).get('contract')).get('enforced')
    if type(new) is not bool:
        new = _object(_object(model.get('config')).get('contract')).get('enforced')
    label = lambda v: ('enforced' if v else 'not enforced') if type(v) is bool else 'unknown'
    lines = [f'Enforcement: baseline {label(old)}; draft properties {label(new)} (effective configuration not rendered).']
    entries = node.get('columns')
    entries_map = _object(entries)
    baseline = {}
    valid = isinstance(entries, dict)
    for name, col in entries_map.items():
        if not (_label(name) and isinstance(col, dict) and col.get('name') == name):
            valid = False
            continue
        dtype = col.get('data_type')
        baseline[name] = dtype if _label(dtype) else ''
    local = {c.name: c.type for c in item.columns}
    lines.extend(_changes(baseline, local, complete=valid and not version.get('columns') and not index.warnings))
    def constraints(items):
        if not isinstance(items, list) or not all(isinstance(k, dict) for k in items):
            return None
        return [{k: val for k, val in row.items() if val is not None and k not in {'warn_unenforced', 'warn_unsupported'}} for row in items]

    local_constraints = (version if 'constraints' in version else model).get('constraints', [])
    if constraints(node.get('constraints', [])) != constraints(local_constraints):
        lines.append('Model constraint declarations differ.')
    cols = model.get('columns', [])
    if not version and isinstance(cols, list):
        for c in cols:
            if isinstance(c, dict) and _label(c.get('name')) and c['name'] in baseline:
                if constraints(entries_map[c['name']].get('constraints', [])) != constraints(c.get('constraints', [])):
                    lines.append(f'{c["name"]}: constraint declarations differ.')
    return tuple(lines)


@dataclass(frozen=True)
class Materialization:
    target: DbtTarget
    relation: tuple[str, str, str]
    manifest: Artifact
    results: Artifact
    invocation: str
    route: PostgresRoute


@dataclass(frozen=True)
class Impact:
    model: str
    baseline: Artifact
    version: str
    outputs: tuple[str, ...]
    contract: tuple[str, ...]
    draft_consumers: tuple[str, ...]
    baseline_consumers: tuple[str, ...]
    notices: tuple[str, ...]
    dev: Materialization | None
    previous: Materialization | None
    unavailable: str
    inputs: tuple[tuple[Path, tuple | None], ...]

    def check(self) -> None:
        self.baseline.check()
        for path, key in self.inputs:
            if (key is None and (path.exists() or _linked(path))) or (key is not None and not _unchanged(path, key)):
                raise DbtError('The model or project properties changed. Review Impact again.')
        for materialization in (self.dev, self.previous):
            if materialization:
                materialization.manifest.check()
                materialization.results.check()
                materialization.target.verify_profile()


def _materialization(profile, target, file: Artifact, data: dict, item: DbtResource) -> Materialization:
    node = _node(data, item)
    if not node:
        raise DbtError('No corresponding materialized model in one of the manifests.')
    results_file, results = _artifact(file.path.with_name('run_results.json'))
    meta, header = _object(data.get('metadata')), _object(results.get('metadata'))
    invocation = meta.get('invocation_id')
    if not (_label(invocation, 64) and re.fullmatch(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}', invocation)
            and header.get('invocation_id') == invocation and _RESULTS.fullmatch(str(header.get('dbt_schema_version', '')))):
        raise DbtError('No matching run-results schema and invocation for a reviewed manifest.')
    args = _object(results.get('args'))
    if not (_label(args.get('target'), 128) and args.get('profile') == profile.name
            and isinstance(args.get('profiles_dir'), str) and Path(args['profiles_dir']) == profile.directory):
        raise DbtError('The run results do not establish the target in this workspace profile.')
    recorded = profile.select(args['target'])
    if target is not None and recorded != target:
        raise DbtError('Development artifacts belong to another target.')
    if recorded.adapter != 'postgres' or meta.get('adapter_type') != 'postgres':
        raise DbtError('Data comparison requires PostgreSQL targets.')
    route = invocation_route(recorded, invocation, file.stamp[-1], results_file.stamp[-1])
    if route is None:
        raise DbtError('No verified routing receipt for this artifact pair in this session. Archived metadata is not authorization to read.')
    db, schema_name, alias = node.get('database'), node.get('schema'), node.get('alias')
    name = node.get('relation_name')
    if (not (_label(db, 63) and _label(schema_name, 63) and _label(alias, 63))
            or not all(len(p.encode('utf-8')) <= 63 for p in (db, schema_name, alias))
            or not _label(name, 512) or relation_parts(name) != (db, schema_name, alias) or db != route.database
            or _object(node.get('config')).get('materialized') not in {'table', 'view', 'incremental', 'materialized_view'}):
        raise DbtError('Manifest does not identify a fully qualified PostgreSQL materialization in its target database.')
    relation = (db, schema_name, alias)
    rows = results.get('results')
    selected = [r for r in rows if isinstance(r, dict) and r.get('unique_id') == _uid(item)] if isinstance(rows, list) else []
    if not (args.get('which') in {'run', 'build'} and len(selected) == 1 and selected[0].get('status') == 'success'
            and selected[0].get('relation_name') == name):
        raise DbtError('A successful run or build of this exact relation is not recorded in both result files.')
    return Materialization(recorded, relation, file, results_file, invocation, route)


def model_impact(index: DbtIndex, path: str, baseline: str, schema: SchemaContext, settings: DbtTargetSettings) -> Impact:
    models = [m for m in index.for_path(path) if m.kind == 'model' and m.path == path and m.package == index.package]
    if len(models) != 1:
        raise DbtError('Open one unambiguous local model draft to compare impact.')
    item = models[0]
    inputs = []
    for name in dict.fromkeys(('dbt_project.yml', path, item.properties_path)):
        if name:
            local_path = index.project.editable_path(name)
            try:
                key = _stat_key(local_path.stat())
            except FileNotFoundError:
                key = None  # An unsaved linked draft may not yet exist on disk.
            inputs.append((local_path, key))
    if sum(_uid(m) == _uid(item) for m in index.resources.values()) != 1:
        raise DbtError('Model identity is ambiguous in the current index.')
    file, data = _artifact(_selected(index.project.root, baseline))
    ver = _manifest(data, index.package)
    if data['metadata'].get('adapter_type') not in (None, index.dialect):
        raise DbtError('Baseline adapter does not match the draft dialect.')
    node = _node(data, item)
    warnings = ['Potential impact only: references outside the index and dynamic macros can be unknown.']
    candidates = index.dependencies(item.key, direction='downstream', transitive=True)
    downstream = tuple(sorted(_uid(m) for m in candidates))
    consumers, incomplete = _consumers(data, _uid(item))
    if incomplete or index.warnings or index.unresolved:
        warnings.append('Consumer coverage is partial; an empty list does not establish zero consumers.')
    if node is None:
        warnings.append('No matching model ID/version in this manifest; no rename or deletion inferred.')
        outputs = contract = ('Unknown: baseline model not present.',)
    else:
        fields, complete = documentation_projection(index, item, index.dialect, schema)
        before = {}
        sql = node.get('compiled_code') if node.get('compiled') is True else None
        baseline_complete = False
        if isinstance(sql, str) and sql:
            analysis = analyze_native_sql(sql, index.dialect, SchemaContext())
            before = {c.column.name: c.column.type for c in analysis.columns}
            baseline_complete = (analysis.complete and len(before) == len(analysis.columns)
                                 and not any(p.severity == 'error' for p in analysis.diagnostics))
        after = {c.column.name: c.column.type for c in fields}
        if len(after) != len(fields) or not baseline_complete or not complete:
            warnings.append('Output shape is incomplete. Declared columns are compared separately, not assumed to be output.')
        outputs = _changes(before, after, complete=baseline_complete and complete and len(after) == len(fields))
        contract = _contract(index, item, node)
    dev = previous = None
    unavailable = []
    try:
        project = index.project
        profile = settings.profile(project.root, project.config)
        if not profile or index.read('dbt_project.yml') != project.read('dbt_project.yml').text:
            raise DbtError('No saved, verifiable workspace dbt profile configuration.')
        try:
            target = profile.select(settings.override)
            dev_path = project._path((_artifact_directory(project.config, target) / 'manifest.json').as_posix())
            current_file, current = _artifact(dev_path)
            _manifest(current, index.package)
            dev = _materialization(profile, target, current_file, current, item)
            current_node = _node(current, item)
            assert current_node is not None
            if current_node.get('raw_code') != index.read(path):
                warnings.append('Draft differs from the recorded development SQL. Data reads compare existing relations, not the draft.')
        except DbtError as exc:
            unavailable.append(f'Development: {exc}')
        try:
            previous = _materialization(profile, None, file, data, item)
        except DbtError as exc:
            unavailable.append(f'Baseline: {exc}')
        if dev and previous and (previous.relation == dev.relation or previous.target == dev.target):
            unavailable.append('No distinct verified development and baseline target materializations.')
    except (DbtError, OSError, UnicodeError) as exc:
        unavailable.append(str(exc) if isinstance(exc, DbtError) else 'Cannot verify the local artifact pair.')
    return Impact(_uid(item), file, ver, outputs, contract, downstream, consumers, tuple(warnings), dev, previous,
                  ' '.join(unavailable), tuple(inputs))


def verify_comparison(impact: Impact, source: DataSource, connection: object) -> None:
    if impact.unavailable or not impact.dev or not impact.previous:
        raise DbtError(impact.unavailable or 'Data comparison has no verified destinations.')
    impact.check()
    for m in (impact.dev, impact.previous):
        if invocation_route(m.target, m.invocation, m.manifest.stamp[-1], m.results.stamp[-1]) != m.route:
            raise DbtError('A routing receipt is no longer current. Review the targets again.')
        verify_postgres_route(m.target, m.route, source, connection, qualified=m is impact.previous)


@dataclass(frozen=True)
class DataChange:
    added: int
    removed: int
    changed: int
    unchanged: int


@dataclass(frozen=True)
class RowDiffSample:
    status: str  # 'changed', 'added', or 'removed'
    key_values: tuple[tuple[str, str], ...]
    changed_columns: tuple[tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class DataDiffSample:
    keys: tuple[str, ...]
    counts: DataChange
    rows: tuple[RowDiffSample, ...]
    truncated: bool = False


_MAX_KEY_COLUMNS = 8
_MAX_SAMPLE_ROWS = 25
_MAX_DIFF_COLS_PER_ROW = 20
_MAX_CELL_PREVIEW = 120


def parse_comparison_keys(key: str) -> tuple[str, ...]:
    """Parse one or more comma-separated exact PostgreSQL key column names (up to 8, <= 63 bytes each)."""
    raw_parts = [part.strip() for part in str(key).split(',')]
    if not raw_parts or any(not part for part in raw_parts) or len(raw_parts) > _MAX_KEY_COLUMNS:
        raise DbtError(
            f'Enter 1 to {_MAX_KEY_COLUMNS} comma-separated PostgreSQL key column names (at most 63 bytes each).'
        )
    seen: set[str] = set()
    keys: list[str] = []
    for col in raw_parts:
        if not (_label(col, 63) and len(col.encode('utf-8')) <= 63):
            raise DbtError('Each PostgreSQL key column name must be a valid identifier (at most 63 bytes).')
        if col in seen:
            raise DbtError(f'Duplicate comparison key column: {col!r}.')
        seen.add(col)
        keys.append(col)
    return tuple(keys)


def _preview_value(value: object) -> str:
    if value is None:
        return 'NULL'
    text = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
    text = text.replace('\r', ' ').replace('\n', ' ')
    return text if len(text) <= _MAX_CELL_PREVIEW else text[:_MAX_CELL_PREVIEW - 1] + '…'


def _json_exact_equal(a: object, b: object) -> bool:
    """Compare decoded JSON values preserving PostgreSQL JSONB boolean-vs-number distinction."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_exact_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_exact_equal(x, y) for x, y in zip(a, b))
    return a == b


def diff_row_payloads(base_row: object, dev_row: object) -> tuple[tuple[str, str, str], ...]:
    """Return bounded (column, before_preview, after_preview) tuples for differing JSONB row fields."""
    base_map = base_row if isinstance(base_row, dict) else {}
    dev_map = dev_row if isinstance(dev_row, dict) else {}
    diffs: list[tuple[str, str, str]] = []
    for col in sorted(base_map.keys() | dev_map.keys()):
        before_val = base_map.get(col)
        after_val = dev_map.get(col)
        if (col in base_map) != (col in dev_map) or not _json_exact_equal(before_val, after_val):
            diffs.append((
                str(col),
                '<missing>' if col not in base_map else _preview_value(before_val),
                '<missing>' if col not in dev_map else _preview_value(after_val),
            ))
            if len(diffs) >= _MAX_DIFF_COLS_PER_ROW:
                break
    return tuple(diffs)


def _check_relation_keys(read, conn: Any, dev: tuple[str, str, str], base: tuple[str, str, str], keys: tuple[str, ...]) -> None:
    def literal(value):
        return pg.Literal(value).as_string(conn)

    key_list = ', '.join(literal(k) for k in keys)
    catalog = read(
        'SELECT n.nspname, c.relname, a.attname, a.atttypid, a.atttypmod, a.attcollation '
        'FROM pg_catalog.pg_class AS c JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace '
        'JOIN pg_catalog.pg_attribute AS a ON a.attrelid=c.oid '
        "WHERE c.relkind IN ('r','p','m','v') AND a.attnum>0 AND NOT a.attisdropped "
        f'AND a.attname IN ({key_list}) AND (n.nspname,c.relname) IN '
        f'(({literal(dev[1])},{literal(dev[2])}),({literal(base[1])},{literal(base[2])}))',
        len(keys) * 2 + 1,
    )
    by_rel: dict[tuple[str, str], dict[str, tuple[object, ...]]] = {}
    for row in catalog:
        by_rel.setdefault((row[0], row[1]), {})[row[2]] = tuple(row[3:])
    dev_cols = by_rel.get((dev[1], dev[2]), {})
    base_cols = by_rel.get((base[1], base[2]), {})
    if any(k not in dev_cols or k not in base_cols or dev_cols[k] != base_cols[k] for k in keys):
        raise DbtError('Both relations must expose the same named key with the same native type and collation.')


def _compare_snapshot(
    impact: Impact,
    source: DataSource,
    connection: object,
    key: str,
    stop: Event,
    *,
    timeout: float,
    sample_limit: int = 0,
) -> tuple[tuple[str, ...], DataChange, tuple[RowDiffSample, ...], bool]:
    keys = parse_comparison_keys(key)
    deadline = monotonic() + min(timeout, 10)

    def check_active() -> None:
        if stop.is_set():
            raise DbtError('Read cancelled; no comparison published.')
        if monotonic() >= deadline:
            raise DbtError('Read timed out; no comparison published.')

    def read(query, limit):
        remaining = deadline - monotonic()
        if stop.is_set() or remaining <= 0:
            raise DbtError('Read cancelled or timed out. No comparison available.')
        return execute_sql(source, query, max_rows=limit, readonly=True, timeout=remaining)['rows']

    with source._lock:
        verify_comparison(impact, source, connection)
        assert impact.dev is not None and impact.previous is not None
        conn: Any = connection
        dev, base = impact.dev.relation, impact.previous.relation
        identity = read('SELECT pg_catalog.current_database(), current_user, pg_catalog.current_schema(), '
                        'pg_catalog.current_schemas(true)', 1)
        if (len(identity) != 1 or identity[0][:3] != [dev[0], conn.info.user, source.default_schema]
                or [s for s in identity[0][3] if not re.fullmatch(r'pg_temp_[0-9]+', s)] != ['pg_catalog', source.default_schema]):
            raise DbtError('The live PostgreSQL database, role or search path changed.')
        # Use exact names and key types, not a cast to text that could merge distinct keys.
        _check_relation_keys(read, conn, dev, base, keys)
        quoted = tuple(quote_identifier(c) for c in keys)
        d_keys = ', '.join(f'd.{c} AS k{i}' for i, c in enumerate(quoted))
        b_keys = ', '.join(f'b.{c} AS k{i}' for i, c in enumerate(quoted))
        k_refs = ', '.join(f'k{i}' for i in range(len(quoted)))
        null_pred = ' OR '.join(f'k{i} IS NULL' for i in range(len(quoted)))
        dev_rel = relation_name(*dev[1:])
        base_rel = relation_name(*base[1:])
        capped = min(max(0, int(sample_limit)), _MAX_SAMPLE_ROWS)
        samples: list[RowDiffSample] = []
        truncated = False
        if capped == 0:
            counts_query = f'''WITH both_rows AS (
                SELECT {d_keys}, pg_catalog.to_jsonb(d.*) AS payload, true AS dev FROM {dev_rel} AS d
                UNION ALL
                SELECT {b_keys}, pg_catalog.to_jsonb(b.*), false FROM {base_rel} AS b
            ), grain AS (
                SELECT {k_refs}, count(*) FILTER (WHERE dev) AS nd, count(*) FILTER (WHERE NOT dev) AS nb,
                       count(DISTINCT payload) AS variants FROM both_rows GROUP BY {k_refs}
            ) SELECT count(*) FILTER (WHERE {null_pred} OR nd>1 OR nb>1),
                     count(*) FILTER (WHERE nb=0), count(*) FILTER (WHERE nd=0),
                     count(*) FILTER (WHERE nb=1 AND nd=1 AND variants>1),
                     count(*) FILTER (WHERE nb=1 AND nd=1 AND variants=1) FROM grain'''
            rows = read(counts_query, 1)
            check_active()
            if rows[0][0]:
                raise DbtError('Comparison key contains nulls or duplicates; change counts withheld.')
            counts = DataChange(*rows[0][1:])
        else:
            # Single read-only SQL statement guarantees one MVCC snapshot for counts AND bounded row diffs,
            # enforces exact PostgreSQL JSONB equality (preserving numeric precision and bool vs int), and
            # truncates previews to _MAX_CELL_PREVIEW + 1 chars / _MAX_DIFF_COLS_PER_ROW columns on the server.
            preview_bound = _MAX_CELL_PREVIEW + 1
            g_keys = ', '.join(f'g.k{i}' for i in range(len(quoted)))
            b_join = ' AND '.join(f'b_row.k{i} = p.k{i}' for i in range(len(quoted)))
            d_join = ' AND '.join(f'd_row.k{i} = p.k{i}' for i in range(len(quoted)))
            key_json_pairs = ', '.join(
                f"{pg.Literal(name).as_string(conn)}, "
                f"CASE WHEN p.k{i} IS NULL THEN NULL ELSE pg_catalog.left(p.k{i}::text, {preview_bound}) END"
                for i, name in enumerate(keys)
            )
            combined_query = f'''WITH both_rows AS (
                SELECT {d_keys}, pg_catalog.to_jsonb(d.*) AS payload, true AS dev FROM {dev_rel} AS d
                UNION ALL
                SELECT {b_keys}, pg_catalog.to_jsonb(b.*), false FROM {base_rel} AS b
            ), grain AS (
                SELECT {k_refs},
                       count(*) FILTER (WHERE dev) AS nd,
                       count(*) FILTER (WHERE NOT dev) AS nb,
                       count(DISTINCT payload) AS variants
                FROM both_rows GROUP BY {k_refs}
            ), stats AS (
                SELECT count(*) FILTER (WHERE {null_pred} OR nd>1 OR nb>1) AS bad_keys,
                       count(*) FILTER (WHERE nb=0) AS added,
                       count(*) FILTER (WHERE nd=0) AS removed,
                       count(*) FILTER (WHERE nb=1 AND nd=1 AND variants>1) AS changed,
                       count(*) FILTER (WHERE nb=1 AND nd=1 AND variants=1) AS unchanged
                FROM grain
            ), picked AS (
                SELECT {g_keys},
                       CASE WHEN g.nb=1 AND g.nd=1 THEN 'changed' WHEN g.nb=0 THEN 'added' ELSE 'removed' END AS status,
                       row_number() OVER (
                           ORDER BY CASE WHEN g.nb=1 AND g.nd=1 THEN 0 WHEN g.nb=0 THEN 1 ELSE 2 END, {g_keys}
                       ) AS ord
                FROM grain AS g CROSS JOIN stats AS st
                WHERE st.bad_keys = 0 AND (g.nb=0 OR g.nd=0 OR g.variants>1)
                ORDER BY ord
                LIMIT {capped + 1}
            ), sampled AS (
                SELECT p.ord,
                       p.status,
                       pg_catalog.jsonb_build_object({key_json_pairs})::text AS key_obj,
                       CASE WHEN p.status = 'changed' THEN (
                           SELECT pg_catalog.jsonb_agg(
                               pg_catalog.jsonb_build_array(d.col_name, d.before_val, d.after_val)
                               ORDER BY d.col_name
                           )::text
                           FROM (
                               SELECT coalesce(b_kv.key, d_kv.key) AS col_name,
                                      CASE
                                          WHEN b_kv.key IS NULL THEN '<missing>'
                                          WHEN b_kv.value = 'null'::jsonb THEN 'NULL'
                                          WHEN pg_catalog.jsonb_typeof(b_kv.value) = 'string'
                                              THEN pg_catalog.left(b_kv.value #>> '{{}}', {preview_bound})
                                          ELSE pg_catalog.left(b_kv.value::text, {preview_bound})
                                      END AS before_val,
                                      CASE
                                          WHEN d_kv.key IS NULL THEN '<missing>'
                                          WHEN d_kv.value = 'null'::jsonb THEN 'NULL'
                                          WHEN pg_catalog.jsonb_typeof(d_kv.value) = 'string'
                                              THEN pg_catalog.left(d_kv.value #>> '{{}}', {preview_bound})
                                          ELSE pg_catalog.left(d_kv.value::text, {preview_bound})
                                      END AS after_val
                               FROM pg_catalog.jsonb_each(b_row.payload) AS b_kv(key, value)
                               FULL OUTER JOIN pg_catalog.jsonb_each(d_row.payload) AS d_kv(key, value)
                                 ON b_kv.key = d_kv.key
                               WHERE b_kv.key IS NULL OR d_kv.key IS NULL OR b_kv.value IS DISTINCT FROM d_kv.value
                               ORDER BY coalesce(b_kv.key, d_kv.key)
                               LIMIT {_MAX_DIFF_COLS_PER_ROW}
                           ) AS d
                       ) ELSE NULL END AS diffs_json
                FROM picked AS p
                LEFT JOIN both_rows AS b_row ON p.status = 'changed' AND NOT b_row.dev AND {b_join}
                LEFT JOIN both_rows AS d_row ON p.status = 'changed' AND d_row.dev AND {d_join}
            )
            SELECT 0 AS row_kind, 0::bigint AS ord,
                   st.bad_keys, st.added, st.removed, st.changed, st.unchanged,
                   NULL::text AS status, NULL::text AS key_obj, NULL::text AS diffs_json
            FROM stats AS st
            UNION ALL
            SELECT 1 AS row_kind, s.ord,
                   NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint,
                   s.status, s.key_obj, s.diffs_json
            FROM sampled AS s
            ORDER BY row_kind, ord'''
            combined_rows = read(combined_query, capped + 2)
            check_active()
            if not combined_rows or combined_rows[0][0] != 0:
                raise DbtError('Could not read comparison snapshot from PostgreSQL.')
            if combined_rows[0][2]:
                raise DbtError('Comparison key contains nulls or duplicates; change counts withheld.')
            counts = DataChange(*combined_rows[0][3:7])
            diff_rows = [r for r in combined_rows[1:] if r[0] == 1]
            if len(diff_rows) > capped:
                truncated = True
                diff_rows = diff_rows[:capped]
            for row in diff_rows:
                status_str, key_raw, diffs_raw = row[7], row[8], row[9]
                key_obj = (
                    json.loads(key_raw, parse_float=Decimal)
                    if isinstance(key_raw, str)
                    else (key_raw if isinstance(key_raw, dict) else {})
                )
                key_vals = tuple((name, _preview_value(key_obj.get(name))) for name in keys)
                changed_cols: tuple[tuple[str, str, str], ...] = ()
                if status_str == 'changed' and diffs_raw is not None:
                    parsed_diffs = (
                        json.loads(diffs_raw, parse_float=Decimal)
                        if isinstance(diffs_raw, str)
                        else diffs_raw
                    )
                    if isinstance(parsed_diffs, list):
                        changed_cols = tuple(
                            (str(item[0]), _preview_value(item[1]), _preview_value(item[2]))
                            for item in parsed_diffs[:_MAX_DIFF_COLS_PER_ROW]
                            if isinstance(item, (list, tuple)) and len(item) == 3
                        )
                samples.append(RowDiffSample(str(status_str), key_vals, changed_cols))

        verify_comparison(impact, source, connection)
        check_active()
        return keys, counts, tuple(samples), truncated


def compare_materializations(impact: Impact, source: DataSource, connection: object, key: str,
                             stop: Event, *, timeout: float) -> DataChange:
    """One PostgreSQL snapshot of both relations. Supports single or composite keys; returns counts only."""
    _, counts, _, _ = _compare_snapshot(impact, source, connection, key, stop, timeout=timeout, sample_limit=0)
    return counts


def sample_materialization_changes(impact: Impact, source: DataSource, connection: object, key: str,
                                   stop: Event, *, timeout: float, limit: int = _MAX_SAMPLE_ROWS) -> DataDiffSample:
    """Explicitly opt-in bounded sample of changed/added/removed keys and differing columns (read-only)."""
    keys, counts, rows, truncated = _compare_snapshot(
        impact, source, connection, key, stop, timeout=timeout, sample_limit=max(1, min(limit, _MAX_SAMPLE_ROWS)),
    )
    return DataDiffSample(keys, counts, rows, truncated)
