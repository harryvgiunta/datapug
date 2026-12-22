"""Deterministic terminal-cell layout and card-safe cubic lineage routes."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import chain
from types import MappingProxyType

from rich.cells import cell_len

from datapug_dbt.dbt_lineage import LineageGraph, LineageNode, compact_type, layer_badge


@dataclass(frozen=True, slots=True)
class NodeBox:
    key: str
    x: float
    y: float
    width: float
    height: float
    rank: int


@dataclass(frozen=True, slots=True)
class GraphLayout:
    boxes: Mapping[str, NodeBox]
    ranks: Mapping[int, tuple[str, ...]]
    edges: tuple[tuple[str, str], ...]
    width: float
    height: float
    cyclic: frozenset[str]


@dataclass(frozen=True, slots=True)
class Cubic:
    x0: float
    y0: float
    x1: float
    y1: float
    x2: float
    y2: float
    x3: float
    y3: float


_LAYER_FLOOR = {
    'source': 0, 'raw': 0, 'seed': 0,
    'staging': 1, 'stg': 1,
    'intermediate': 2, 'int': 2,
    'mart': 3, 'marts': 3,
    'exposure': 4, 'metric': 4, 'semantic_model': 4,
}
_MARGIN = 6.0
_COLUMN_GAP = 12.0
_ROW_GAP = 3.0


def _floor(node: LineageNode) -> int:
    return max(_LAYER_FLOOR.get(node.kind, 0), _LAYER_FLOOR.get(node.layer.lower(), 0))


def _components(keys: list[str], down: Mapping[str, list[str]],
                up: Mapping[str, list[str]]) -> tuple[list[list[str]], dict[str, int]]:
    """Iterative Kosaraju: long chains and large cycles never use Python recursion."""
    seen: set[str] = set()
    finished: list[str] = []
    for root in keys:
        if root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(down[root]))]
        while stack:
            key, children = stack[-1]
            child = next(children, None)
            if child is None:
                finished.append(key)
                stack.pop()
            elif child not in seen:
                seen.add(child)
                stack.append((child, iter(down[child])))
    components: list[list[str]] = []
    owner: dict[str, int] = {}
    for root in reversed(finished):
        if root in owner:
            continue
        number = len(components)
        members: list[str] = []
        pending = [root]
        owner[root] = number
        while pending:
            key = pending.pop()
            members.append(key)
            for parent in up[key]:
                if parent not in owner:
                    owner[parent] = number
                    pending.append(parent)
        components.append(sorted(members))
    return components, owner


def _order(ranks: dict[int, list[str]], node_rank: Mapping[str, int],
           up: Mapping[str, list[str]], down: Mapping[str, list[str]]) -> None:
    """Four bounded bidirectional barycentric passes, including skip-rank edges."""
    ordered_ranks = sorted(ranks)
    positions = {key: (i + .5) / len(keys) for keys in ranks.values() for i, key in enumerate(keys)}
    for _ in range(4):
        for forward in (True, False):
            neighbors = up if forward else down
            for rank in ordered_ranks if forward else reversed(ordered_ranks):
                keys = ranks[rank]
                scores: dict[str, float] = {}
                for key in keys:
                    total = 0.0
                    count = 0
                    for neighbor in neighbors[key]:
                        if (node_rank[neighbor] < rank if forward else node_rank[neighbor] > rank):
                            total += positions[neighbor]
                            count += 1
                    scores[key] = total / count if count else positions[key]
                keys.sort(key=lambda key: (scores[key], key))
                for i, key in enumerate(keys):
                    positions[key] = (i + .5) / len(keys)


def _width(node: LineageNode, expanded: bool) -> float:
    width = cell_len(node.display_name) + cell_len(layer_badge(node.layer)) + 7
    if expanded:
        for column in node.columns:
            if width >= 44:
                break
            width = max(width, cell_len(column.name) + cell_len(compact_type(column.type)) + 6)
    return float(max(24, min(44, width)))


def layout_graph(graph: LineageGraph, visible: Collection[str],
                 expanded: Collection[str] = ()) -> GraphLayout:
    """Lay out the induced selection, independent of camera/focus.

    SCC condensation supplies longest-path ranks with semantic layer floors.
    Cards in a rank share its maximum width, so every inter-rank corridor is
    clear even when cards have different labels or expansion heights. Tests are
    leaves attached only through graph.test_edges, never through raw ancestry.
    After O(E_graph) selection filtering, work is O(E log E + V log V) with
    fixed ordering passes; memory is O(V + E). Routes take constant work and
    space, with no per-edge dummy nodes or quadratic graph walks.
    """
    keys = sorted(set(visible))
    nodes = {key: graph.node(key) for key in keys}
    selected = nodes.keys()
    expanded = frozenset(expanded)
    edges = tuple(sorted({(source, target) for source, target in chain(graph.model_edges, graph.test_edges)
                          if source in selected and target in selected}))
    up: dict[str, list[str]] = {key: [] for key in keys}
    down: dict[str, list[str]] = {key: [] for key in keys}
    for source, target in edges:
        down[source].append(target)
        up[target].append(source)
    components, owner = _components(keys, down, up)
    successors: list[set[int]] = [set() for _ in components]
    indegree = [0] * len(components)
    component_rank = [max(_floor(nodes[key]) for key in members) for members in components]
    cyclic = {key for members in components if len(members) > 1 for key in members}
    for source, target in edges:
        a, b = owner[source], owner[target]
        if a != b and b not in successors[a]:
            successors[a].add(b)
            indegree[b] += 1
        elif source == target:
            cyclic.add(source)
    ready: list[tuple[str, int]] = []
    for i, members in enumerate(components):
        if not indegree[i]:
            heappush(ready, (members[0], i))
    while ready:
        _, source = heappop(ready)
        for target in successors[source]:
            component_rank[target] = max(component_rank[target], component_rank[source] + 1)
            indegree[target] -= 1
            if not indegree[target]:
                heappush(ready, (components[target][0], target))
    node_rank = {key: component_rank[owner[key]] for key in keys}
    ranks: dict[int, list[str]] = defaultdict(list)
    for key in keys:
        ranks[node_rank[key]].append(key)
    _order(ranks, node_rank, up, down)
    heights = {key: float(max(3, len(nodes[key].columns) + 2) if key in expanded else 3) for key in keys}
    rank_heights = {rank: sum(heights[key] for key in members) + _ROW_GAP * (len(members) - 1)
                    for rank, members in ranks.items()}
    total_height = max(rank_heights.values(), default=0.0)
    boxes: dict[str, NodeBox] = {}
    x = _MARGIN
    for rank in sorted(ranks):
        members = ranks[rank]
        width = max(_width(nodes[key], key in expanded) for key in members)
        y = _MARGIN + (total_height - rank_heights[rank]) / 2
        for key in members:
            boxes[key] = NodeBox(key, x, y, width, heights[key], rank)
            y += heights[key] + _ROW_GAP
        x += width + _COLUMN_GAP
    return GraphLayout(MappingProxyType(boxes),
                       MappingProxyType({rank: tuple(ranks[rank]) for rank in sorted(ranks)}),
                       edges, x - _COLUMN_GAP + _MARGIN if boxes else 0.0,
                       total_height + 2 * _MARGIN if boxes else 0.0, frozenset(cyclic))


def _straight(a: tuple[float, float], b: tuple[float, float]) -> Cubic:
    dx, dy = b[0] - a[0], b[1] - a[1]
    return Cubic(*a, a[0] + dx / 3, a[1] + dy / 3,
                 a[0] + 2 * dx / 3, a[1] + 2 * dy / 3, *b)


def _rounded(points: tuple[tuple[float, float], ...]) -> tuple[Cubic, ...]:
    """Round orthogonal corridor corners without leaving their clear bounds."""
    curves: list[Cubic] = []
    start = points[0]
    for before, corner, after in zip(points, points[1:], points[2:]):
        incoming = abs(corner[0] - before[0]) + abs(corner[1] - before[1])
        outgoing = abs(after[0] - corner[0]) + abs(after[1] - corner[1])
        radius = min(2.0, incoming / 2, outgoing / 2)
        entry = (corner[0] + (before[0] - corner[0]) * radius / incoming,
                 corner[1] + (before[1] - corner[1]) * radius / incoming)
        exit = (corner[0] + (after[0] - corner[0]) * radius / outgoing,
                corner[1] + (after[1] - corner[1]) * radius / outgoing)
        if start != entry:
            curves.append(_straight(start, entry))
        kappa = 0.5522847498307936
        curves.append(Cubic(*entry,
                            entry[0] + (corner[0] - entry[0]) * kappa,
                            entry[1] + (corner[1] - entry[1]) * kappa,
                            exit[0] + (corner[0] - exit[0]) * kappa,
                            exit[1] + (corner[1] - exit[1]) * kappa, *exit))
        start = exit
    if start != points[-1]:
        curves.append(_straight(start, points[-1]))
    return tuple(curves)


def route_edge(layout: GraphLayout, source: str, target: str,
               source_row: float = 1.5, target_row: float = 1.5) -> tuple[Cubic, ...]:
    """Route exact header/column ports in O(1), without intersecting other cards.

    Adjacent ranks use a single cubic. Skip/back/self edges use the reserved
    outside lane above all cards, with rounded turns in inter-rank corridors.
    Routes may share lanes; no per-edge padding or unbounded lane growth occurs.
    Rows are relative to the top border (column i has center 2.5 + i).
    """
    a, b = layout.boxes[source], layout.boxes[target]
    sx, sy = a.x + a.width, a.y + source_row
    tx, ty = b.x, b.y + target_row
    if tx - sx == _COLUMN_GAP:
        middle = (sx + tx) / 2
        return (Cubic(sx, sy, middle, sy, middle, ty, tx, ty),)
    right, left = sx + _COLUMN_GAP / 2, tx - _COLUMN_GAP / 2
    top = 2.0
    return _rounded(((sx, sy), (right, sy), (right, top),
                     (left, top), (left, ty), (tx, ty)))
