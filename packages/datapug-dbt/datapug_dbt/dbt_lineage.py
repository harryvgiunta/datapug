"""Immutable presentation data over cached dbt metadata and immediate value origins.

No discovery, SQL analysis, template rendering or project reads happen here. Model
selection and column tracing deliberately use separate directional graphs.
"""
from __future__ import annotations

import asyncio
from bisect import bisect_right
from collections import defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from itertools import chain, islice
import re
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_analysis import DbtAnalysis, RowInfluence
from datapug_dbt.dbt_index import DbtIndex, DbtResource, DbtTest
from datapug.sql import relation_parts

EvidenceSource = Literal[
    'draft', 'saved_sql', 'yaml', 'manifest', 'catalog',
    'dynamic_jinja', 'analysis_limit', 'unresolved',
]

if TYPE_CHECKING:
    from datapug_dbt.dbt_run import DbtRun, DbtTargetSettings, IndirectSelection

_STRUCTURAL_KINDS = frozenset({
    'model', 'source', 'seed', 'snapshot', 'exposure', 'metric', 'semantic_model', 'analysis',
})
_TEST_KINDS = frozenset({'test', 'unit_test'})
_MAX_MODEL_EDGES = 40_000
_MAX_COLUMN_EDGES = 8192
_MAX_COLUMNS = 512
_MAX_SELECTOR = 1024
_MAX_SELECTOR_EXPR = 4096
_MAX_SELECTOR_TOKENS = 128
_SELECTOR = re.compile(r'(?:(\d*)\+)?([^+\s,]+?)(?:\+(\d*))?\Z')
_KEY_SELECTOR = re.compile(r'(?:(\d*)\+)?(.+?)(?:\+(\d*))?\Z')
_NEWLINE = re.compile(r'\r\n?|\n')
_LAYER_BADGES = {
    'staging': 'STG', 'stg': 'STG', 'intermediate': 'INT', 'int': 'INT',
    'mart': 'MART', 'marts': 'MART', 'source': 'SRC', 'raw': 'SRC',
    'seed': 'SEED', 'snapshot': 'SNAP', 'exposure': 'EXP',
    'metric': 'MET', 'semantic_model': 'MET', 'test': 'TEST', 'unit_test': 'TEST',
    'model': 'SQL', 'analysis': 'SQL',
}


@dataclass(frozen=True, slots=True)
class LineageColumn:
    """Known column metadata; line is one-based, offset is a character offset."""

    name: str
    type: str = ''
    tests: tuple[DbtTest, ...] = ()
    line: int | None = None
    offset: int | None = None


@dataclass(frozen=True, slots=True)
class LineageNode:
    """A resource row is zero-based; physical catalog nodes have no path."""

    key: str
    display_name: str
    kind: str
    layer: str
    schema: str
    database: str
    path: str
    row: int
    columns: tuple[LineageColumn, ...]
    tests: tuple[DbtTest, ...]
    dirty: bool
    relation: str = ''
    package: str = ''

    @property
    def full_name(self) -> str:
        """Qualified display relation, never an internal index identity."""
        return self.relation or '.'.join(part for part in (
            self.database, self.schema or self.package, self.display_name) if part)


@dataclass(frozen=True, slots=True)
class ColumnEdge:
    source_model: str
    source_col: str
    target_model: str
    target_col: str
    transformation: str
    line: int | None
    operation: str = ''


@dataclass(frozen=True, slots=True)
class ColumnTrace:
    columns: frozenset[tuple[str, str]]
    edges: tuple[ColumnEdge, ...]


@dataclass(frozen=True, slots=True)
class NodeEvidence:
    """Per-node provenance and completeness explanation for lineage transparency."""

    key: str
    sources: tuple[EvidenceSource, ...]
    complete: bool
    reasons: tuple[str, ...] = ()
    dynamic_constructs: tuple[str, ...] = ()
    unresolved_refs: tuple[str, ...] = ()
    coverage_note: str = ''


@dataclass(frozen=True, slots=True)
class EdgeEvidence:
    """Per-edge provenance showing where a dependency edge came from."""

    source_key: str
    target_key: str
    source: EvidenceSource
    detail: str
    column_provenance: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LineageSelector:
    """A depth of None means unbounded, zero means no directional expansion."""

    name: str
    upstream: int | None = 0
    downstream: int | None = 0
    all: bool = False


@dataclass(frozen=True, slots=True)
class LineageSelectorExpression:
    """Parsed lineage selector bar expression supporting unions and ``--exclude``."""

    include: tuple[LineageSelector, ...]
    exclude: tuple[LineageSelector, ...] = ()
    include_tokens: tuple[str, ...] = ()
    exclude_tokens: tuple[str, ...] = ()


def parse_selector(selector: str, *, known_keys: Collection[str] = ()) -> LineageSelector:
    """Parse literal dbt identities and directional selection syntax.

    Accepted examples: model, +model, model+, +model+, 2+model+1, All.
    This is intentionally not dbt's wildcard/set-expression selector language.
    Opaque internal keys (including paths and spaces) are accepted only when
    present in known_keys, either exactly or enclosed by depth operators.
    """
    if not isinstance(selector, str) or len(selector) > _MAX_SELECTOR:
        raise ValueError('Selector must be a string of at most 1024 characters.')
    selector = selector.strip()
    if selector in known_keys:
        return LineageSelector(selector)

    def depth(value: str | None) -> int | None:
        return 0 if value is None else int(value) if value else None

    keyed = _KEY_SELECTOR.fullmatch(selector)
    if keyed is not None and keyed[2] in known_keys:
        return LineageSelector(keyed[2], depth(keyed[1]), depth(keyed[3]))
    if selector == 'All':
        return LineageSelector('', all=True)
    match = _SELECTOR.fullmatch(selector)
    if match is None or any(char in selector for char in '*?[](){}:@/\\') or any(ord(c) < 32 for c in selector):
        raise ValueError('Invalid selector; use a literal resource name, +name, name+, 2+name+1, or All.')
    before, name, after = match.groups()
    if name == 'All' or any(not part for part in name.split('.')):
        raise ValueError('Invalid selector; All cannot have depth operators and identities need nonempty parts.')

    return LineageSelector(name, depth(before), depth(after))


def parse_selector_expression(selector: str, *, known_keys: Collection[str] = ()) -> LineageSelectorExpression:
    """Parse a space-separated lineage selector expression with optional ``--exclude`` terms.

    Accepted examples:
      ``All``, ``+orders+``, ``+orders+ --exclude stg_noisy``,
      ``+orders+ --exclude stg_noisy rpt_legacy+``, ``--exclude stg_noisy``,
      ``stg_a stg_b --exclude stg_b``.
    Opaque internal keys (including spaces) are preserved when matched verbatim.
    """
    if not isinstance(selector, str) or len(selector) > _MAX_SELECTOR_EXPR:
        raise ValueError(f'Invalid selector; expression must be at most {_MAX_SELECTOR_EXPR} characters.')
    if any(ord(c) < 32 for c in selector):
        raise ValueError('Invalid selector; control characters are not allowed.')
    raw = selector.strip()
    if not raw:
        raise ValueError('Invalid selector; use a resource name, +name+, --exclude name, or All.')
    if raw in known_keys:
        parsed = LineageSelector(raw)
        return LineageSelectorExpression((parsed,), (), (raw,), ())
    keyed = _KEY_SELECTOR.fullmatch(raw)
    if keyed is not None and keyed[2] in known_keys:
        parsed = parse_selector(raw, known_keys=known_keys)
        return LineageSelectorExpression((parsed,), (), (raw,), ())

    tokens = raw.split()
    if len(tokens) > _MAX_SELECTOR_TOKENS:
        raise ValueError(f'Invalid selector; at most {_MAX_SELECTOR_TOKENS} selector terms are supported.')
    include: list[LineageSelector] = []
    exclude: list[LineageSelector] = []
    include_tokens: list[str] = []
    exclude_tokens: list[str] = []
    mode = 'include'
    expecting_operand = False
    flag_name = ''
    for token in tokens:
        if token == '--exclude':
            if expecting_operand:
                raise ValueError(f'Invalid selector; {flag_name} requires at least one resource.')
            mode = 'exclude'
            expecting_operand = True
            flag_name = token
            continue
        if token in {'--select', '-s'}:
            if expecting_operand:
                raise ValueError(f'Invalid selector; {flag_name} requires at least one resource.')
            mode = 'include'
            expecting_operand = True
            flag_name = token
            continue
        if token.startswith('--'):
            raise ValueError(f'Invalid selector; unknown option {token[:40]!r} (use --exclude).')
        parsed = parse_selector(token, known_keys=known_keys)
        expecting_operand = False
        if mode == 'exclude':
            exclude.append(parsed)
            exclude_tokens.append(token)
        else:
            include.append(parsed)
            include_tokens.append(token)
    if expecting_operand:
        raise ValueError(f'Invalid selector; {flag_name} requires at least one resource.')
    if not include:
        include.append(LineageSelector('', all=True))
    return LineageSelectorExpression(
        tuple(include), tuple(exclude), tuple(include_tokens), tuple(exclude_tokens),
    )


def format_selector_expression(
    include_tokens: Iterable[str],
    exclude_tokens: Iterable[str] = (),
) -> str:
    """Render include and exclude tokens into a canonical lineage selector string."""
    inc = tuple(tok for tok in (t.strip() for t in include_tokens) if tok)
    exc = tuple(dict.fromkeys(tok for tok in (t.strip() for t in exclude_tokens) if tok))
    base = ' '.join(inc) if inc else 'All'
    if not exc:
        return base
    return f'{base} --exclude ' + ' '.join(exc)


def compact_type(type_name: str) -> str:
    """Small display categories only; an unrecognized/absent type stays '?'."""
    base = type_name.strip().lower().split('(', 1)[0].strip()
    if '[' in type_name or ']' in type_name:
        return '?'
    if base in {'date', 'datetime', 'datetime2', 'timestamp', 'timestamptz', 'time', 'timetz',
                'timestamp with time zone', 'timestamp without time zone',
                'time with time zone', 'time without time zone'}:
        return 'date'
    if base in {'int', 'integer', 'smallint', 'bigint', 'tinyint', 'int2', 'int4', 'int8',
                'hugeint', 'ubigint', 'uinteger', 'usmallint', 'utinyint', 'serial', 'bigserial'}:
        return 'int'
    if base in {'str', 'string', 'text', 'varchar', 'nvarchar', 'char', 'bpchar', 'character',
                'character varying', 'uuid'}:
        return 'str'
    if base in {'numeric', 'decimal', 'number', 'float', 'float4', 'float8', 'real', 'double',
                'double precision', 'money'}:
        return 'num'
    if base in {'bool', 'boolean'}:
        return 'bool'
    return '?'


def layer_badge(layer: str) -> str:
    """Stable compact labels for indexed layers and resource categories."""
    return _LAYER_BADGES.get(layer.strip().lower(), 'SQL')


class _LazyNodeEvidence(Mapping[str, NodeEvidence]):
    """Compute unanalyzed SQL dynamic-Jinja provenance only for inspected nodes."""

    def __init__(self, base: Mapping[str, NodeEvidence], pending_sql: Mapping[str, str], index: DbtIndex) -> None:
        self._base = base
        self._pending_sql = pending_sql
        self._index = index
        self._cache: dict[str, NodeEvidence] = {}

    def __getitem__(self, key: str) -> NodeEvidence:
        if key in self._cache:
            return self._cache[key]
        ev = self._base[key]
        path = self._pending_sql.get(key)
        if not path:
            return ev
        try:
            raw_sql = self._index.read(path)
        except (DbtError, OSError):
            raw_sql = ''
        if raw_sql:
            from datapug_dbt.dbt_analysis import _detect_dynamic_jinja_constructs
            dynamic_constructs = _detect_dynamic_jinja_constructs(raw_sql)
            if dynamic_constructs:
                sources_list = list(ev.sources)
                reasons = list(ev.reasons)
                insert_at = sources_list.index('analysis_limit') if 'analysis_limit' in sources_list else len(sources_list)
                if 'dynamic_jinja' not in sources_list:
                    sources_list.insert(insert_at, 'dynamic_jinja')
                msg = 'Unresolved or partial column lineage due to dynamic Jinja: ' + ', '.join(dynamic_constructs)
                if reasons and reasons[-1].startswith('Column lineage not analyzed'):
                    reasons.insert(len(reasons) - 1, msg)
                else:
                    reasons.append(msg)
                ev = NodeEvidence(
                    key=ev.key,
                    sources=tuple(sources_list),
                    complete=ev.complete,
                    reasons=tuple(reasons),
                    dynamic_constructs=dynamic_constructs,
                    unresolved_refs=ev.unresolved_refs,
                    coverage_note=ev.coverage_note,
                )
        self._cache[key] = ev
        return ev

    def __iter__(self) -> Iterator[str]:
        return iter(self._base)

    def __len__(self) -> int:
        return len(self._base)


class LineageGraph:
    """A cached-only, bounded graph; test attachments never become ancestry.

    ``nodes`` and default adjacency contain structural resources only. Optional
    test nodes and owner-to-test edges live in ``test_nodes`` and ``test_edges``;

    ``node(key)`` accesses either. ``select(tests=True)`` adds attached tests only
    after structural traversal. Raw resources remain available through ``index``.
    Every edge is oriented from input to output. Column edges use only supplied
    immediate origins, never speculative transitive or inferred join provenance.
    """

    def __init__(self, index: DbtIndex, analyses: Mapping[str, DbtAnalysis], roots: tuple[str, ...] = (), *,
                 dirty_paths: frozenset[str] = frozenset(), limited: bool = False) -> None:
        self.index = index
        self.analyzed_keys: frozenset[str] = frozenset(analyses)
        self.limited = limited
        resources = {key: resource for key, resource in index.resources.items()
                     if resource.kind in _STRUCTURAL_KINDS}
        fields: dict[str, dict[str, LineageColumn]] = {key: {} for key in resources}
        attached_columns: dict[str, dict[str, tuple[DbtTest, ...]]] = {}
        ambiguous: set[tuple[str, str]] = set()
        incomplete: set[str] = set()
        line_maps: dict[str, tuple[int, ...] | None] = {}

        def source_line(resource: DbtResource, offset: int) -> int | None:
            if not resource.path:
                return None
            if resource.path not in line_maps:
                try:
                    text = index.read(resource.path)
                except DbtError:
                    # Artifact metadata can have no corresponding cached source.
                    line_maps[resource.path] = None
                else:
                    line_maps[resource.path] = tuple(m.end() for m in _NEWLINE.finditer(text))
            ends = line_maps[resource.path]
            return None if ends is None else bisect_right(ends, offset) + 1

        physical_keys: dict[str, str | None] = {}

        def origin_key(key: str, relation: str) -> str | None:
            if key:
                return key if key in resources else None
            if relation not in physical_keys:
                parts = relation_parts(relation, dialect=index.dialect)
                if parts is None or not 1 <= len(parts) <= 3:
                    physical_keys[relation] = None
                else:
                    # Hex-encoded identifier parts preserve quoted case/dots without
                    # collisions, and produce selector-safe presentation-only keys.
                    physical = 'physical.' + '.'.join(part.encode('utf-8').hex() for part in parts)
                    physical_keys[relation] = physical
                    if physical not in resources:
                        resources[physical] = DbtResource(
                            physical, 'source', parts[-1], relation=relation, layer='source',
                            schema=parts[-2] if len(parts) > 1 else '',
                            database=parts[-3] if len(parts) > 2 else '')
                        fields[physical] = {}
                        attached_columns[physical] = {}
            return physical_keys[relation]

        for key, resource in resources.items():
            tests_by_column: dict[str, list[DbtTest]] = defaultdict(list)
            for test in index.tests.get(key, ()):
                if test.column:
                    tests_by_column[test.column].append(test)
            attached_columns[key] = {name: tuple(tests) for name, tests in tests_by_column.items()}
            self.limited |= len(resource.columns) > _MAX_COLUMNS
            for column in islice(resource.columns, _MAX_COLUMNS):
                fields[key][column.name] = LineageColumn(
                    column.name, column.type, attached_columns[key].get(column.name, ()))

        # As in ColumnGraph, duplicate projected names cannot identify endpoints.
        # Keep declarations even when the cached SQL shape is only partly known.
        for key, result in analyses.items():
            if key not in resources:
                continue
            self.limited |= len(result.columns) > _MAX_COLUMNS
            seen: set[str] = set()
            # Truncation must not hide a second occurrence of a displayed name.
            for item in result.columns:
                column = item.column
                if getattr(item, 'partial', False):
                    incomplete.add(key)
                if column.name in seen:
                    ambiguous.add((key, column.name))
                    incomplete.add(key)
                    previous = fields[key].get(column.name)
                    if previous is not None:
                        declared = next((c.type for c in resources[key].columns if c.name == column.name), '')
                        fields[key][column.name] = LineageColumn(column.name, declared, previous.tests)
                    continue
                seen.add(column.name)
                if column.name not in fields[key] and len(fields[key]) == _MAX_COLUMNS:
                    self.limited = True
                    continue
                previous = fields[key].get(column.name)
                offset = item.definition.start if item.definition is not None else None
                fields[key][column.name] = LineageColumn(
                    column.name, column.type or (previous.type if previous else ''),
                    attached_columns[key].get(column.name, ()),
                    source_line(resources[key], offset) if offset is not None else None, offset)

        edges: dict[tuple[str, str, str, str], ColumnEdge] = {}
        for key, result in analyses.items():
            if key not in resources:
                continue
            for item in islice(result.columns, _MAX_COLUMNS):
                name = item.column.name
                if (key, name) in ambiguous or name not in fields[key]:
                    continue
                for origin in item.origins:
                    source = origin_key(origin.key, origin.relation)
                    if source is None or (source, origin.column) in ambiguous:
                        incomplete.add(key)
                        continue
                    identity = source, origin.column, key, name
                    if identity in edges:
                        continue
                    if len(edges) == _MAX_COLUMN_EDGES:
                        self.limited = True
                        break
                    origin_fields = fields[source]
                    if origin.column not in origin_fields:
                        if len(origin_fields) == _MAX_COLUMNS:
                            self.limited = True
                            continue
                        origin_fields[origin.column] = LineageColumn(
                            origin.column, tests=attached_columns[source].get(origin.column, ()))
                    edges[identity] = ColumnEdge(*identity, item.transformation, fields[key][name].line, item.operation)
                if len(edges) == _MAX_COLUMN_EDGES and self.limited:
                    break
            if len(edges) == _MAX_COLUMN_EDGES and self.limited:
                break
        self.column_edges = tuple(edges.values())
        inputs: dict[tuple[str, str], list[int]] = defaultdict(list)
        outputs: dict[tuple[str, str], list[int]] = defaultdict(list)
        for position, edge in enumerate(self.column_edges):
            inputs[edge.target_model, edge.target_col].append(position)
            outputs[edge.source_model, edge.source_col].append(position)
        self._inputs = {key: tuple(values) for key, values in inputs.items()}
        self._outputs = {key: tuple(values) for key, values in outputs.items()}

        def make_node(resource: DbtResource) -> LineageNode:
            return LineageNode(
                resource.key, resource.display_name, resource.kind, resource.layer, resource.schema,
                resource.database, resource.path, resource.row, tuple(fields.get(resource.key, {}).values()),
                index.tests.get(resource.key, ()),
                bool(resource.path and resource.path in dirty_paths
                     or resource.properties_path and resource.properties_path in dirty_paths),
                resource.relation, resource.package)

        self.nodes: Mapping[str, LineageNode] = MappingProxyType({key: make_node(r) for key, r in resources.items()})
        self.test_nodes: Mapping[str, LineageNode] = MappingProxyType({
            key: make_node(resource) for key, resource in index.resources.items() if resource.kind in _TEST_KINDS})
        self._node_keys = self.nodes.keys() | self.test_nodes.keys()
        up: dict[str, list[str]] = {key: [] for key in resources}
        down: dict[str, list[str]] = {key: [] for key in resources}
        model_edges: list[tuple[str, str]] = []
        for target in resources:
            for source in index.upstream.get(target, ()):
                if source not in resources:
                    continue
                if len(model_edges) == _MAX_MODEL_EDGES:
                    self.limited = True
                    break
                up[target].append(source)
                down[source].append(target)
                model_edges.append((source, target))
            if len(model_edges) == _MAX_MODEL_EDGES and self.limited:
                break
        # Native physical ancestry exists only when actual cached value origins
        # establish an input; never infer relation dependencies from SQL strings.
        physical_edges = dict.fromkeys((edge.source_model, edge.target_model) for edge in self.column_edges
                                       if edge.source_model not in index.resources)
        for source, target in physical_edges:
            if len(model_edges) == _MAX_MODEL_EDGES:
                self.limited = True
                break
            up[target].append(source)
            down[source].append(target)
            model_edges.append((source, target))
        self.model_edges = tuple(model_edges)
        self.upstream: Mapping[str, tuple[str, ...]] = MappingProxyType({key: tuple(values) for key, values in up.items()})
        self.downstream: Mapping[str, tuple[str, ...]] = MappingProxyType({key: tuple(values) for key, values in down.items()})
        test_edges: dict[tuple[str, str], None] = {}
        self.roots = tuple(dict.fromkeys(key for key in roots if key in self.nodes))
        for owner in resources:
            for test in index.tests.get(owner, ()):
                if test.key in self.test_nodes:
                    if len(test_edges) == _MAX_MODEL_EDGES:
                        self.limited = True
                        break
                    test_edges[owner, test.key] = None
            if len(test_edges) == _MAX_MODEL_EDGES and self.limited:
                break
        self.test_edges = tuple(test_edges)
        # Distinguish a graph-wide budget from a local SQL gap. An unrelated
        # incomplete projection should not label every value path unresolved.
        self.truncated = self.limited
        owner_tests: dict[str, list[str]] = defaultdict(list)
        for owner, test in self.test_edges:
            owner_tests[owner].append(test)
        self._owner_tests = {key: tuple(values) for key, values in owner_tests.items()}
        aliases: dict[str, set[str]] = defaultdict(set)
        for resource in chain(resources.values(), (index.resources[key] for key in self.test_nodes)):
            name = f'{resource.source}.{resource.name}' if resource.source else resource.name
            qualified = f'{resource.package}.{name}' if resource.package else name
            for alias in (resource.key, resource.display_name, name, qualified):
                aliases[alias].add(resource.key)
            if resource.key in index.resources:
                version = f'.v{resource.version}' if resource.version else ''
                aliases[f'{resource.kind}.{qualified}{version}'].add(resource.key)
                if version:
                    aliases[name + version].add(resource.key)
                    aliases[qualified + version].add(resource.key)
            if resource.key not in index.resources:
                aliases[resource.relation].add(resource.key)
        self._aliases = {alias: frozenset(keys) for alias, keys in aliases.items()}

        # Build per-node & per-edge provenance evidence and separate row/filter influences
        # (never mixing row/filter influences into value-origin column_edges).
        row_inf: dict[str, tuple[RowInfluence, ...]] = {}
        for key, result in analyses.items():
            if key in resources and result.row_influences:
                row_inf[key] = result.row_influences
        self.row_influences: Mapping[str, tuple[RowInfluence, ...]] = MappingProxyType(row_inf)

        node_ev: dict[str, NodeEvidence] = {}
        pending_dynamic_sql: dict[str, str] = {}
        for key, node in chain(self.nodes.items(), self.test_nodes.items()):
            res = index.resources.get(key)
            sources_list: list[EvidenceSource] = []
            reasons: list[str] = []
            dynamic_constructs: tuple[str, ...] = ()
            unresolved_refs: list[str] = []
            coverage_note = ''
            is_complete = True

            if res is None:
                sources_list.append('catalog')
                reasons.append('Inferred from catalog/physical relation referenced in SQL.')
            else:
                if node.path:
                    if node.dirty:
                        sources_list.append('draft')
                        reasons.append(f'Read from current unsaved/modified draft ({node.path}).')
                    elif node.path.lower().endswith('.sql'):
                        sources_list.append('saved_sql')
                        reasons.append(f'Read from saved SQL file ({node.path}).')
                    elif node.path.lower().endswith(('.yml', '.yaml')):
                        sources_list.append('yaml')
                        reasons.append(f'Declared in YAML ({node.path}).')
                else:
                    sources_list.append('manifest')
                    reasons.append('Indexed from dbt manifest/artifact metadata (no local authored file).')
                if res.properties_path:
                    if 'yaml' not in sources_list:
                        sources_list.append('yaml')
                    reasons.append(f'Properties/columns enriched from YAML ({res.properties_path}).')
                if res.artifact_relation and 'manifest' not in sources_list:
                    sources_list.append('manifest')

                for call in index.unresolved.get(key, ()):
                    unresolved_refs.append(f"{call.kind}({', '.join(repr(a) for a in call.args)})" if call.args else f"{call.kind}(...)")
                if unresolved_refs:
                    sources_list.append('unresolved')
                    is_complete = False
                    reasons.append('Unresolved references: ' + ', '.join(unresolved_refs[:8]))

                analysis = analyses.get(key)
                if analysis is not None:
                    coverage_note = analysis.coverage_note
                    dynamic_constructs = analysis.dynamic_jinja_constructs
                    if dynamic_constructs:
                        sources_list.append('dynamic_jinja')
                        is_complete = False
                        reasons.append(
                            'Unresolved or partial column lineage due to dynamic Jinja: '
                            + ', '.join(dynamic_constructs)
                        )
                    if key in incomplete:
                        self.limited = True
                        is_complete = False
                        reasons.append('Some column outputs or origins are ambiguous or unresolved.')
                    if not analysis.complete:
                        self.limited = True
                        is_complete = False
                        if coverage_note:
                            reasons.append(coverage_note)
                        elif not dynamic_constructs:
                            reasons.append('Static SQL analysis is partial (e.g. wildcard/unresolved input schema).')
                elif node.path.lower().endswith('.sql') and node.kind in {'model', 'snapshot', 'analysis'}:
                    pending_dynamic_sql[key] = node.path
                    sources_list.append('analysis_limit')
                    is_complete = False
                    reasons.append('Column lineage not analyzed for this node yet (bounded neighborhood limit; focus node to analyze).')

            node_ev[key] = NodeEvidence(
                key=key,
                sources=tuple(dict.fromkeys(sources_list)) or ('manifest',),
                complete=is_complete,
                reasons=tuple(reasons),
                dynamic_constructs=dynamic_constructs,
                unresolved_refs=tuple(unresolved_refs),
                coverage_note=coverage_note,
            )
        self.node_evidence: Mapping[str, NodeEvidence] = (
            _LazyNodeEvidence(node_ev, pending_dynamic_sql, index) if pending_dynamic_sql else MappingProxyType(node_ev)
        )

        cols_by_edge: dict[tuple[str, str], list[str]] = defaultdict(list)
        for cedge in self.column_edges:
            cols_by_edge[(cedge.source_model, cedge.target_model)].append(
                f'{cedge.source_col} -> {cedge.target_col} ({cedge.transformation or "passthrough"})'
            )
        edge_ev: dict[tuple[str, str], EdgeEvidence] = {}
        for source_key, target_key in self.model_edges:
            t_node = self.nodes.get(target_key)
            t_res = index.resources.get(target_key)
            if source_key not in index.resources:
                src_kind: EvidenceSource = 'catalog'
                detail = 'Physical table origin detected from analyzed SQL.'
            elif t_node is not None and t_node.dirty:
                src_kind = 'draft'
                detail = f'ref()/source() call in current draft ({t_node.path}).'
            elif t_res is not None and t_res.path.lower().endswith(('.yml', '.yaml')):
                src_kind = 'yaml'
                detail = f'YAML depends_on declaration in {t_res.path}.'
            elif t_res is not None and t_res.path:
                src_kind = 'saved_sql'
                detail = f'Static ref()/source() call in saved file ({t_res.path}).'
            else:
                src_kind = 'manifest'
                detail = 'Dependency edge loaded from dbt manifest.json.'
            edge_ev[(source_key, target_key)] = EdgeEvidence(
                source_key=source_key,
                target_key=target_key,
                source=src_kind,
                detail=detail,
                column_provenance=tuple(cols_by_edge.get((source_key, target_key), ())[:32]),
            )
        self.edge_evidence: Mapping[tuple[str, str], EdgeEvidence] = MappingProxyType(edge_ev)

    def explain_node(self, key: str) -> str:
        """Human-readable provenance and gap explanation for one lineage node."""
        node = self.node(key)
        ev = self.node_evidence.get(key)
        lines = [f'{node.display_name} ({node.kind} · {layer_badge(node.layer)})']
        if ev is None:
            lines.append('Provenance: unknown')
            return '\n'.join(lines)
        lines.append('Evidence sources: ' + ', '.join(ev.sources))
        lines.append('Column lineage status: ' + ('Complete' if ev.complete else 'Partial / Unresolved gaps'))
        for reason in ev.reasons:
            lines.append(f'  • {reason}')
        infs = self.row_influences.get(key, ())
        if infs:
            lines.append('Row / Filter / Grain influences (separate from value-origin column edges):')
            for inf in infs:
                flag = ' [FANOUT RISK]' if inf.fanout_risk else ''
                lines.append(f'  • [{inf.kind.upper()}]{flag} {inf.detail}')
        return '\n'.join(lines)

    def explain_edge(self, source_key: str, target_key: str) -> str:
        """Human-readable provenance explanation for one dependency edge."""
        ev = self.edge_evidence.get((source_key, target_key))
        src_name = self.node(source_key).display_name if source_key in self._node_keys else source_key
        dst_name = self.node(target_key).display_name if target_key in self._node_keys else target_key
        if ev is None:
            return f'{src_name} → {dst_name}: no indexed edge evidence.'
        lines = [
            f'{src_name} → {dst_name}',
            f'Source: {ev.source} · {ev.detail}',
        ]
        if ev.column_provenance:
            lines.append(f'Column origins ({len(ev.column_provenance)}):')
            for item in ev.column_provenance[:20]:
                lines.append(f'  • {item}')
        else:
            t_ev = self.node_evidence.get(target_key)
            if t_ev and 'dynamic_jinja' in t_ev.sources:
                lines.append('No static column hops: unresolved due to dynamic Jinja in target model.')
            else:
                lines.append('No indexed column hops recorded for this edge.')
        return '\n'.join(lines)

    def node(self, key: str) -> LineageNode:
        """Look up a structural or explicitly selected test node by exact key."""
        return self.nodes[key] if key in self.nodes else self.test_nodes[key]

    def neighbors(self, key: str, direction: str = 'downstream') -> tuple[str, ...]:
        if direction not in {'upstream', 'downstream'}:
            raise ValueError('Direction must be upstream or downstream.')
        if key not in self.nodes and key not in self.test_nodes:
            raise ValueError('Unknown lineage resource.')
        return (self.upstream if direction == 'upstream' else self.downstream).get(key, ())

    def _resolve(self, name: str, tests: bool = False) -> str:
        if name in self.nodes or tests and name in self.test_nodes:
            return name
        matches = self._aliases.get(name, frozenset())
        if not tests:
            matches = matches.intersection(self.nodes)
        if not matches:
            raise ValueError(f'No resource matches selector {name[:120]!r}; tests are hidden unless enabled.')
        if len(matches) != 1:
            raise ValueError(f'Ambiguous resource selector {name[:120]!r}; use a full resource key.')
        return next(iter(matches))

    def _resolve_exclude(self, name: str, tests: bool = False) -> str | None:
        """Resolve an exclude target; when tests are hidden, a unique test match is a no-op."""
        if name in self.nodes:
            return name
        if name in self.test_nodes:
            return name if tests else None
        all_matches = self._aliases.get(name, frozenset())
        if tests:
            if not all_matches:
                raise ValueError(f'No resource matches selector {name[:120]!r}; tests are hidden unless enabled.')
            if len(all_matches) != 1:
                raise ValueError(f'Ambiguous resource selector {name[:120]!r}; use a full resource key.')
            return next(iter(all_matches))
        structural = all_matches.intersection(self.nodes)
        if len(structural) == 1:
            return next(iter(structural))
        if len(structural) > 1:
            raise ValueError(f'Ambiguous resource selector {name[:120]!r}; use a full resource key.')
        test_matches = all_matches.intersection(self.test_nodes)
        if len(test_matches) == 1:
            return None
        if len(test_matches) > 1:
            raise ValueError(f'Ambiguous resource selector {name[:120]!r}; use a full resource key.')
        raise ValueError(f'No resource matches selector {name[:120]!r}; tests are hidden unless enabled.')

    def selector_token(self, key: str) -> str | None:
        """Return the shortest readable, unambiguous, whitespace-free selector token for one node."""
        if key not in self._node_keys:
            return None
        node = self.node(key)
        resource = self.index.resources.get(key)
        candidates: list[str] = []
        if resource is not None:
            base = f'{resource.source}.{resource.name}' if resource.source else resource.name
            version = f'.v{resource.version}' if resource.version else ''
            qualified = f'{resource.package}.{base}' if resource.package else base
            if version:
                candidates.extend((base + version, qualified + version, f'{resource.kind}.{qualified}{version}'))
            else:
                candidates.append(base)
                if node.display_name != base:
                    candidates.append(node.display_name)
                candidates.extend((qualified, f'{resource.kind}.{qualified}'))
            # Allow clean manifest unique_ids, never opaque local kind:path:row:(...) keys.
            if ':' not in key:
                candidates.append(key)
        else:
            if node.relation:
                candidates.append(node.relation)
            candidates.extend((node.display_name, key))

        in_tests = key in self.test_nodes

        def accepts(token: str, *, include_tests: bool) -> bool:
            if not token or token in {'All', '--exclude', '--select', '-s'} or token.startswith('--'):
                return False
            if any(ch.isspace() for ch in token):
                return False
            try:
                parsed = parse_selector(token, known_keys=self._node_keys)
            except ValueError:
                return False
            if parsed.all or parsed.upstream != 0 or parsed.downstream != 0:
                return False
            try:
                return self._resolve(parsed.name, tests=include_tests) == key
            except ValueError:
                return False

        for token in dict.fromkeys(candidates):
            if accepts(token, include_tests=True):
                return token
        if not in_tests:
            for token in dict.fromkeys(candidates):
                if accepts(token, include_tests=False):
                    return token
        return None

    def _expand_structural(self, parsed: LineageSelector, key: str) -> set[str]:
        selected = {key}
        for adjacency, depth in ((self.upstream, parsed.upstream), (self.downstream, parsed.downstream)):
            visited = {key}
            pending = deque([(key, 0)])
            while pending:
                current, distance = pending.popleft()
                if depth is not None and distance >= depth:
                    continue
                for neighbor in adjacency.get(current, ()):
                    if neighbor not in visited:
                        visited.add(neighbor)
                        selected.add(neighbor)
                        pending.append((neighbor, distance + 1))
        return selected

    def select(self, selector: str, *, tests: bool = False, sources: bool = True,
               exposures: bool = True) -> frozenset[str]:
        expr = parse_selector_expression(selector, known_keys=self._node_keys)
        selected: set[str] = set()
        include_all = False
        for parsed in expr.include:
            if parsed.all:
                include_all = True
                selected.update(self.nodes)
            else:
                key = self._resolve(parsed.name, tests)
                selected.update(self._expand_structural(parsed, key))

        excluded: set[str] = set()
        exclude_all = False
        for parsed in expr.exclude:
            if parsed.all:
                exclude_all = True
                excluded.update(self.nodes)
                if tests:
                    excluded.update(self.test_nodes)
            else:
                key = self._resolve_exclude(parsed.name, tests)
                if key is not None:
                    excluded.update(self._expand_structural(parsed, key))

        selected.difference_update(excluded)
        selected = {key for key in selected
                    if (sources or self.node(key).kind != 'source')
                    and (exposures or self.node(key).kind != 'exposure')}
        if tests and not exclude_all:
            selected_tests = {test for owner in tuple(selected) for test in self._owner_tests.get(owner, ())}
            if include_all:
                owned_tests = {test for _, test in self.test_edges}
                selected_tests.update(self.test_nodes.keys() - owned_tests)
            selected_tests.difference_update(excluded)
            selected.update(selected_tests)
        return frozenset(selected)

    def trace(self, model: str, column: str) -> ColumnTrace:
        """Union upstream origins and downstream impact, each from the focus.

        Never turn an upstream walk around at an ancestor, or a downstream walk
        around at a join: either would pull in unrelated siblings/other inputs.
        """
        key = self._resolve(model)
        if not any(field.name == column for field in self.nodes[key].columns):
            raise ValueError(f'Unknown lineage column {column[:120]!r}.')
        start = key, column
        columns = {start}
        positions: set[int] = set()
        for adjacency, upstream in ((self._inputs, True), (self._outputs, False)):
            visited = {start}
            pending = deque([start])
            while pending:
                current = pending.popleft()
                for position in adjacency.get(current, ()):
                    positions.add(position)
                    edge = self.column_edges[position]
                    neighbor = ((edge.source_model, edge.source_col) if upstream
                                else (edge.target_model, edge.target_col))
                    columns.add(neighbor)
                    if neighbor not in visited:
                        visited.add(neighbor)
                        pending.append(neighbor)
        return ColumnTrace(frozenset(columns), tuple(self.column_edges[position] for position in sorted(positions)))


def _depth_covers(existing: int | None, wanted: int | None) -> bool:
    if existing is None:
        return True
    if wanted is None:
        return False
    return existing >= wanted


def _normalize_include_tokens(graph: LineageGraph, expr: LineageSelectorExpression) -> list[str]:
    tokens: list[str] = []
    for tok in expr.include_tokens:
        if any(ch.isspace() for ch in tok):
            parsed = parse_selector(tok, known_keys=graph._node_keys)
            replacement = graph.selector_token(parsed.name)
            if not replacement:
                raise ValueError('Cannot append exclusions to an opaque selector key.')
            up = '' if parsed.upstream == 0 else ('+' if parsed.upstream is None else f'{parsed.upstream}+')
            down = '' if parsed.downstream == 0 else ('+' if parsed.downstream is None else f'+{parsed.downstream}')
            tokens.append(f'{up}{replacement}{down}')
        else:
            tokens.append(tok)
    return tokens


def _resolve_exclude_key(graph: LineageGraph, parsed: LineageSelector) -> str | None:
    if parsed.all:
        return None
    try:
        return graph._resolve_exclude(parsed.name, tests=True)
    except ValueError:
        return None


def selector_excludes_node(graph: LineageGraph, current_selector: str, key: str) -> bool:
    """Return True if ``current_selector`` explicitly names ``key`` in ``--exclude``."""
    if key not in graph._node_keys:
        return False
    try:
        expr = parse_selector_expression(current_selector, known_keys=graph._node_keys)
    except ValueError:
        return False
    return any(_resolve_exclude_key(graph, parsed) == key for parsed in expr.exclude)


def selector_with_exclusions(
    graph: LineageGraph,
    current_selector: str,
    exclusions: Iterable[tuple[str, bool, bool]],
) -> str:
    """Append ``(key, upstream, downstream)`` exclusions to a lineage selector string."""
    expr = parse_selector_expression(current_selector, known_keys=graph._node_keys)
    inc = _normalize_include_tokens(graph, expr)
    entries: list[tuple[str, LineageSelector, str | None]] = [
        (tok, parsed, _resolve_exclude_key(graph, parsed))
        for tok, parsed in zip(expr.exclude_tokens, expr.exclude)
    ]
    for key, upstream, downstream in exclusions:
        token = graph.selector_token(key)
        if not token:
            name = graph.node(key).display_name if key in graph._node_keys else key
            raise ValueError(f'Cannot exclude {name!r}: no literal selector.')
        want_up: int | None = None if upstream else 0
        want_down: int | None = None if downstream else 0
        if any(
            resolved == key
            and _depth_covers(parsed.upstream, want_up)
            and _depth_covers(parsed.downstream, want_down)
            for _, parsed, resolved in entries
        ):
            continue
        if want_up is None and want_down == 0 and any(
            resolved == key and parsed.upstream == 0 and parsed.downstream is None
            for _, parsed, resolved in entries
        ):
            want_down = None
        elif want_down is None and want_up == 0 and any(
            resolved == key and parsed.upstream is None and parsed.downstream == 0
            for _, parsed, resolved in entries
        ):
            want_up = None
        entries = [
            entry for entry in entries
            if not (
                entry[2] == key
                and _depth_covers(want_up, entry[1].upstream)
                and _depth_covers(want_down, entry[1].downstream)
            )
        ]
        formatted = f'{"+" if want_up is None else ""}{token}{"+" if want_down is None else ""}'
        entries.append((formatted, LineageSelector(token, want_up, want_down), key))
    return format_selector_expression(inc, (tok for tok, _, _ in entries))


def selector_without_exclusion(graph: LineageGraph, current_selector: str, key: str) -> str:
    """Remove exclude tokens targeting ``key`` from a lineage selector string."""
    expr = parse_selector_expression(current_selector, known_keys=graph._node_keys)
    inc = _normalize_include_tokens(graph, expr)
    kept = [
        tok for tok, parsed in zip(expr.exclude_tokens, expr.exclude)
        if _resolve_exclude_key(graph, parsed) != key
    ]
    return format_selector_expression(inc, kept)


def selector_without_exclusions(graph: LineageGraph, current_selector: str) -> str:
    """Keep the include portion of a lineage selector and drop all ``--exclude`` terms."""
    expr = parse_selector_expression(current_selector, known_keys=graph._node_keys)
    inc = _normalize_include_tokens(graph, expr)
    return format_selector_expression(inc)


@dataclass(frozen=True, slots=True)
class GraphSelectionSpec:
    """User-authored execution scope intent over the lineage graph.

    This intent is NEVER evaluated by an approximate local selector engine; on
    explicit user action it is compiled to dbt CLI arguments and resolved via
    authoritative ``dbt ls`` (``DbtRun.list_nodes``).
    """

    selected_keys: tuple[str, ...] = ()
    named_selector: str = ''
    include_changed: bool = False
    include_failed: bool = False
    exclude_selectors: tuple[str, ...] = ()
    upstream: bool = False
    downstream: bool = False
    indirect_selection: str | None = None


@dataclass(frozen=True, slots=True)
class GraphSelectionScope:
    """Authoritative execution scope resolved from ``dbt ls``."""

    verb: str
    cli_select: str
    cli_exclude: str
    named_selector: str
    indirect_selection: str | None
    selected_unique_ids: tuple[str, ...]
    excluded_unique_ids: tuple[str, ...]
    indirect_test_ids: tuple[str, ...]
    selected_keys: frozenset[str]
    excluded_keys: frozenset[str]
    indirect_test_keys: frozenset[str]
    total_selected: int
    warnings: tuple[str, ...] = ()


def node_dbt_selector(graph: LineageGraph, key: str) -> str | None:
    """Build an exact, literal dbt CLI selector token for one graph node."""
    from datapug_dbt.dbt_run import _selector_literal

    if key not in graph.nodes and key not in graph.test_nodes:
        return None
    node = graph.node(key)
    resource = graph.index.resources.get(key)
    if node.kind in {'model', 'seed', 'snapshot'}:
        if node.path and _selector_literal(node.path):
            return f'path:{node.path}'
        if resource is not None and _selector_literal(resource.name):
            return resource.name
        return None
    if node.kind == 'source' and resource is not None and resource.source and resource.name:
        if all(_selector_literal(p) and ':' not in p and '+' not in p for p in (resource.source, resource.name)):
            return f'source:{resource.source}.{resource.name}'
        return None
    if node.kind == 'exposure' and resource is not None and _selector_literal(resource.name):
        return f'exposure:{resource.name}'
    if node.kind == 'test':
        if node.path and node.path.lower().endswith('.sql') and _selector_literal(node.path):
            return f'path:{node.path}'
        if resource is not None and _selector_literal(resource.name) and ' ' not in resource.name:
            return resource.name
        # Locally indexed YAML generic test: intersect owner selector and test_name:<type>.
        owner_keys = graph.index.upstream.get(key, ())
        test_obj = next((t for owner in owner_keys for t in graph.index.tests.get(owner, ()) if t.key == key), None)
        if test_obj is not None and owner_keys:
            owner_sel = node_dbt_selector(graph, owner_keys[0])
            tname = test_obj.type.rsplit('.', 1)[-1]
            if owner_sel and _selector_literal(tname):
                return f'{owner_sel},test_name:{tname}'
        return None
    if node.kind == 'unit_test' and resource is not None:
        parts = ['test_type:unit']
        if node.path and _selector_literal(node.path):
            parts.append(f'path:{node.path}')
        if _selector_literal(resource.name):
            parts.append(resource.name)
            return ','.join(parts)
        return None
    return None


def build_selection_expressions(
    graph: LineageGraph,
    spec: GraphSelectionSpec,
    *,
    changed_keys: Collection[str] = (),
    failed_keys: Collection[str] = (),
) -> tuple[str, str, tuple[str, ...]]:
    """Translate ``GraphSelectionSpec`` into ``(select_expr, exclude_expr, warnings)``."""
    warnings: list[str] = []
    named = spec.named_selector.strip()

    exclude_tokens: list[str] = []
    seen_exclude: set[str] = set()
    for raw in spec.exclude_selectors:
        item = raw.strip()
        if not item:
            continue
        if item in graph.nodes or item in graph.test_nodes:
            token = node_dbt_selector(graph, item)
            if not token:
                warnings.append(f'Could not build literal exclude token for {item}.')
                continue
        else:
            token = item
        for part in token.split():
            if part not in seen_exclude:
                seen_exclude.add(part)
                exclude_tokens.append(part)
    exclude_expr = ' '.join(exclude_tokens)

    if named:
        if spec.selected_keys or spec.include_changed or spec.include_failed:
            warnings.append(
                f'Named selector {named!r} takes precedence over manual/filter node picks (dbt CLI cannot combine --selector with --select).'
            )
        return '', exclude_expr, tuple(warnings)

    keys: list[str] = []
    seen_keys: set[str] = set()

    def add_key(k: str) -> None:
        if k not in seen_keys and (k in graph.nodes or k in graph.test_nodes):
            seen_keys.add(k)
            keys.append(k)

    for k in spec.selected_keys:
        add_key(k)
    if spec.include_changed:
        for k in sorted(changed_keys):
            add_key(k)
    if spec.include_failed:
        for k in sorted(failed_keys):
            add_key(k)

    select_tokens: list[str] = []
    seen_select: set[str] = set()
    for k in keys:
        base = node_dbt_selector(graph, k)
        if not base:
            warnings.append(f'Skipped unselectable resource {graph.node(k).display_name}.')
            continue
        node = graph.node(k)
        prefix = '+' if (spec.upstream and node.kind != 'source') else ''
        suffix = '+' if spec.downstream else ''
        token = f'{prefix}{base}{suffix}'
        if token not in seen_select:
            seen_select.add(token)
            select_tokens.append(token)
    return ' '.join(select_tokens), exclude_expr, tuple(warnings)


def match_unique_ids_to_graph_keys(graph: LineageGraph, unique_ids: Iterable[str]) -> frozenset[str]:
    """Map dbt CLI ``unique_id`` strings back to cached graph node/test keys."""
    matched: set[str] = set()
    all_keys = graph._node_keys
    # Index local test names once rather than scanning every test per listed ID.
    local_tests: dict[str, list[str]] = defaultdict(list)
    column_tests: dict[str, list[str]] = defaultdict(list)
    column_lengths: set[int] = set()
    for owner_key, owner_tests in graph.index.tests.items():
        owner = graph.index.resources.get(owner_key)
        owner_name = owner.name.casefold() if owner else ''
        for t in owner_tests:
            tname = t.type.rsplit('.', 1)[-1].casefold()
            if t.key not in all_keys:
                continue
            name = f'{tname}_{owner_name}'
            if t.column:
                name += '_' + t.column.casefold()
                column_tests[name].append(t.key)
                column_lengths.add(len(name))
            else:
                local_tests[name].append(t.key)
    unit_tests: dict[str, list[str]] = defaultdict(list)
    for key, node in graph.test_nodes.items():
        if node.kind == 'unit_test':
            unit_tests[graph.index.resources[key].name].append(key)

    for uid in unique_ids:
        if uid in all_keys:
            matched.add(uid)
            continue
        aliases = graph._aliases.get(uid)
        if aliases:
            matched.update(aliases)
            continue
        parts = uid.split('.')
        if len(parts) < 3:
            continue
        kind, package = parts[0], parts[1]
        rest = parts[2:]
        if kind == 'test':
            # Strip trailing 10-hex hash on manifest generic tests.
            raw_name = '.'.join(rest[:-1]) if (len(rest) >= 2 and len(rest[-1]) == 10
                                               and all(c in '0123456789abcdef' for c in rest[-1])) else '.'.join(rest)
            for candidate in (f'test.{package}.{raw_name}', raw_name):
                if candidate in all_keys:
                    matched.add(candidate)
                elif cand_aliases := graph._aliases.get(candidate):
                    matched.update(cand_aliases)
            # Also match local YAML generic tests whose dbt name is <test_type>_<owner>_<col> (or <test_type>_<owner>).
            folded = raw_name.casefold()
            matched.update(local_tests.get(folded, ()))
            for length in column_lengths:
                if length <= len(folded):
                    matched.update(column_tests.get(folded[:length], ()))
        elif kind == 'unit_test' and len(rest) >= 2:
            matched.update(unit_tests.get(rest[-1], ()))
        else:
            # Try kind.package.name (with optional version) or bare name.
            name = '.'.join(rest)
            for candidate in (f'{kind}.{package}.{name}', f'{package}.{name}', name):
                if candidate in all_keys:
                    matched.add(candidate)
                    break
                if cand_aliases := graph._aliases.get(candidate):
                    if len(cand_aliases) == 1:
                        matched.update(cand_aliases)
                        break
    return frozenset(matched)


async def resolve_execution_scope_via_dbt_ls(
    home: str,
    settings: DbtTargetSettings,
    spec: GraphSelectionSpec,
    graph: LineageGraph,
    *,
    verb: Literal['run', 'test', 'build', 'seed', 'snapshot'] = 'build',
    runtime_path: str = '',
    vars_override: str = '',
    changed_keys: Collection[str] = (),
    failed_keys: Collection[str] = (),
    bind_login: Callable[[DbtRun], DbtRun] | None = None,
) -> tuple[GraphSelectionScope, DbtRun]:
    """Resolve execution scope authoritatively via ``dbt ls`` on explicit user action.

    Computes:
      - Selected unique IDs (from the exact reviewed ``DbtRun.list_nodes()``)
      - Excluded unique IDs (diff against ``dbt ls`` without ``--exclude``)
      - Indirectly selected tests (diff against ``dbt ls --indirect-selection empty``)
    """
    from datapug_dbt.dbt_run import prepare_dbt_run

    select_expr, exclude_expr, warnings = build_selection_expressions(
        graph, spec, changed_keys=changed_keys, failed_keys=failed_keys,
    )
    named = spec.named_selector.strip()
    # An empty Changed/Failed filter or stale graph pick must never turn into
    # an unqualified seed/snapshot command (which dbt interprets as all).
    if not named and not select_expr:
        raise DbtError('Select at least one graph node, filter (changed/failed), or named selector before resolving scope.')

    indirect: IndirectSelection | None = (
        spec.indirect_selection  # type: ignore[assignment]
        if spec.indirect_selection in {'eager', 'cautious', 'buildable', 'empty'} and verb in {'test', 'build'}
        else None
    )

    def prepare() -> DbtRun:
        return prepare_dbt_run(
            home, '', '', settings, verb,
            runtime_path=runtime_path,
            named_selector=named,
            select=select_expr,
            exclude=exclude_expr,
            vars_override=vars_override,
            indirect_selection=indirect,
        ).with_review_inputs()

    # Keep one review snapshot across all comparisons and the eventual launch.
    run = await asyncio.to_thread(prepare)
    if bind_login:
        run = bind_login(run)
    selected_ids, total_selected = await run.list_nodes(complete=True)

    excluded_ids: tuple[str, ...] = ()
    if exclude_expr:
        base_ids, _ = await replace(run, exclude=()).list_nodes(complete=True)
        selected_set = set(selected_ids)
        excluded_ids = tuple(uid for uid in base_ids if uid not in selected_set)

    indirect_test_ids: tuple[str, ...] = ()
    if verb in {'test', 'build'} and indirect != 'empty' and selected_ids:
        direct_ids, _ = await replace(run, indirect_selection='empty').list_nodes(complete=True)
        direct_set = set(direct_ids)
        indirect_test_ids = tuple(
            uid for uid in selected_ids
            if uid not in direct_set and uid.startswith(('test.', 'unit_test.'))
        )

    scope = GraphSelectionScope(
        verb=verb,
        cli_select=select_expr,
        cli_exclude=exclude_expr,
        named_selector=named,
        indirect_selection=indirect,
        selected_unique_ids=selected_ids,
        excluded_unique_ids=excluded_ids,
        indirect_test_ids=indirect_test_ids,
        selected_keys=match_unique_ids_to_graph_keys(graph, selected_ids),
        excluded_keys=match_unique_ids_to_graph_keys(graph, excluded_ids),
        indirect_test_keys=match_unique_ids_to_graph_keys(graph, indirect_test_ids),
        total_selected=total_selected,
        warnings=warnings,
    )
    return scope, run
