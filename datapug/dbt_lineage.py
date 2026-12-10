"""Immutable presentation data over cached dbt metadata and immediate value origins.

No discovery, SQL analysis, template rendering or project reads happen here. Model
selection and column tracing deliberately use separate directional graphs.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict, deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from itertools import chain, islice
import re
from types import MappingProxyType

from datapug.dbt import DbtError
from datapug.dbt_analysis import DbtAnalysis
from datapug.dbt_index import DbtIndex, DbtResource, DbtTest
from datapug.sql import relation_parts

_STRUCTURAL_KINDS = frozenset({
    'model', 'source', 'seed', 'snapshot', 'exposure', 'metric', 'semantic_model', 'analysis',
})
_TEST_KINDS = frozenset({'test', 'unit_test'})
_MAX_MODEL_EDGES = 40_000
_MAX_COLUMN_EDGES = 8192
_MAX_COLUMNS = 512
_MAX_SELECTOR = 1024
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


@dataclass(frozen=True, slots=True)
class ColumnTrace:
    columns: frozenset[tuple[str, str]]
    edges: tuple[ColumnEdge, ...]


@dataclass(frozen=True, slots=True)
class LineageSelector:
    """A depth of None means unbounded, zero means no directional expansion."""

    name: str
    upstream: int | None = 0
    downstream: int | None = 0
    all: bool = False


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
            self.limited |= not result.complete or len(result.columns) > _MAX_COLUMNS
            seen: set[str] = set()
            # Truncation must not hide a second occurrence of a displayed name.
            for item in result.columns:
                column = item.column
                self.limited |= getattr(item, 'partial', False)
                if column.name in seen:
                    ambiguous.add((key, column.name))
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
                    edges[identity] = ColumnEdge(*identity, item.transformation, fields[key][name].line)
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

    def select(self, selector: str, *, tests: bool = False, sources: bool = True,
               exposures: bool = True) -> frozenset[str]:
        parsed = parse_selector(selector, known_keys=self._node_keys)
        if parsed.all:
            selected = set(self.nodes)
        else:
            key = self._resolve(parsed.name, tests)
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
        selected = {key for key in selected
                    if (sources or self.node(key).kind != 'source')
                    and (exposures or self.node(key).kind != 'exposure')}
        if tests:
            if parsed.all:
                selected.update(self.test_nodes)
            else:
                selected.update(test for owner in tuple(selected) for test in self._owner_tests.get(owner, ()))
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
