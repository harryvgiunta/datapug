"""Offline resource graphs exercise geometry, routing and bounded layout work."""
from __future__ import annotations

import json
from math import ceil, hypot
from time import perf_counter

import pytest

from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_lineage import LineageGraph
from datapug_dbt.lineage_layout import layout_graph, route_edge
from tests.test_dbt_exchange import project, put
from tests.test_dbt_lineage import diamond, indexed, key


def artifact_graph(tmp_path, names, edges=(), *, kinds=None, layers=None, columns=None):
    """Build actual cached external dbt resources, without thousands of SQL files."""
    kinds, layers, columns = kinds or {}, layers or {}, columns or {}
    root = project(tmp_path)
    keys = {name: f'{kinds.get(name, "model")}.dependency.'
                  f'{"landing." if kinds.get(name) == "source" else ""}{name}' for name in names}
    parents = {name: [] for name in names}
    for source, target in edges:
        parents[target].append(keys[source])
    document = {'metadata': {'project_name': 'demo'}}
    groups = {'source': 'sources', 'exposure': 'exposures', 'metric': 'metrics',
              'semantic_model': 'semantic_models'}
    for name in names:
        kind = kinds.get(name, 'model')
        resource = {'name': name, 'package_name': 'dependency', 'resource_type': kind,
                    'original_file_path': f'models/{name}.sql',
                    'depends_on': {'nodes': parents[name]},
                    'columns': {column: {'name': column, 'data_type': 'integer'}
                                for column in columns.get(name, ())}}
        if kind == 'source':
            resource['source_name'] = 'landing'
        if name in layers:
            resource['meta'] = {'layer': layers[name]}
        document.setdefault(groups.get(kind, 'nodes'), {})[keys[name]] = resource
    put(root, 'target/manifest.json', json.dumps(document))
    graph = LineageGraph(DbtIndex(DbtFiles(root), {}), {})
    assert set(graph.nodes) == set(keys.values())
    return graph, keys


def assert_nonoverlap(layout):
    previous_right = 0.0
    for rank, keys in sorted(layout.ranks.items()):
        cards = sorted((layout.boxes[key] for key in keys), key=lambda box: box.y)
        assert all(box.rank == rank for box in cards)
        assert min(box.x for box in cards) >= previous_right
        previous_right = max(box.x + box.width for box in cards)
        bottom = 0.0
        for box in cards:
            assert box.y >= bottom
            bottom = box.y + box.height
            assert 24 <= box.width <= 44
            assert 0 <= box.x < box.x + box.width <= layout.width
            assert 0 <= box.y < bottom <= layout.height


def curve_points(curve):
    control = ((curve.x0, curve.y0), (curve.x1, curve.y1),
               (curve.x2, curve.y2), (curve.x3, curve.y3))
    length = sum(hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(control, control[1:]))
    steps = max(16, ceil(length * 8))
    for i in range(steps + 1):
        t, u = i / steps, 1 - i / steps
        yield (u ** 3 * curve.x0 + 3 * u * u * t * curve.x1 + 3 * u * t * t * curve.x2 + t ** 3 * curve.x3,
               u ** 3 * curve.y0 + 3 * u * u * t * curve.y1 + 3 * u * t * t * curve.y2 + t ** 3 * curve.y3)


def assert_clear(layout, source, target, source_row=1.5, target_row=1.5):
    route = route_edge(layout, source, target, source_row, target_row)
    a, b = layout.boxes[source], layout.boxes[target]
    assert (route[0].x0, route[0].y0) == (a.x + a.width, a.y + source_row)
    assert (route[-1].x3, route[-1].y3) == (b.x, b.y + target_row)
    for first, second in zip(route, route[1:]):
        assert (first.x3, first.y3) == (second.x0, second.y0)
    for curve in route:
        for x, y in curve_points(curve):
            assert -1e-8 <= x <= layout.width + 1e-8
            assert -1e-8 <= y <= layout.height + 1e-8
            for box in layout.boxes.values():
                assert not (box.x + 1e-8 < x < box.x + box.width - 1e-8
                            and box.y + 1e-8 < y < box.y + box.height - 1e-8), (source, target, box.key, x, y)
    return route


def test_diamond_longest_path_depth_and_focus_independent_determinism(tmp_path):
    index = diamond(tmp_path)
    graph = LineageGraph(index, {}, (key(index, 'd'),))
    visible = graph.select('All')
    layout = layout_graph(graph, visible)
    assert {name: layout.boxes[key(index, name)].rank for name in ('a', 'b', 'c', 'd', 'e', 'other')} == {
        'a': 0, 'b': 1, 'c': 1, 'd': 2, 'e': 3, 'other': 0}
    assert layout == layout_graph(LineageGraph(index, {}, (key(index, 'a'),)), list(reversed(sorted(visible))))
    assert not layout.cyclic
    assert_nonoverlap(layout)
    for source, target in layout.edges:
        assert layout.boxes[source].x < layout.boxes[target].x
        assert_clear(layout, source, target)


def test_semantic_floors_and_dependencies_both_constrain_ranks(tmp_path):
    names = ['raw', 'seed', 'stg_events', 'int_events', 'fct_events', 'dashboard', 'revenue', 'late']
    graph, keys = artifact_graph(tmp_path, names, [('fct_events', 'late')],
                                 kinds={'raw': 'source', 'seed': 'seed', 'dashboard': 'exposure', 'revenue': 'metric'},
                                 layers={'late': 'staging'})
    layout = layout_graph(graph, graph.nodes)
    assert {name: layout.boxes[value].rank for name, value in keys.items()} == {
        'raw': 0, 'seed': 0, 'stg_events': 1, 'int_events': 2, 'fct_events': 3,
        'dashboard': 4, 'revenue': 4, 'late': 4}
    assert_nonoverlap(layout)


def test_barycentric_order_removes_crossed_independent_links(tmp_path):
    graph, keys = artifact_graph(tmp_path, ['a', 'b', 'c', 'd'], [('a', 'd'), ('b', 'c')])
    layout = layout_graph(graph, graph.nodes)
    a, b, c, d = (layout.boxes[keys[name]] for name in ('a', 'b', 'c', 'd'))
    assert (a.y - b.y) * (d.y - c.y) > 0
    for source, target in layout.edges:
        assert len(assert_clear(layout, source, target)) == 1


def test_expansion_keeps_cards_and_skip_routes_clear(tmp_path):
    names = ['a', 'b', 'c', 'd', 'wide_' + 'x' * 70, 'isolated']
    graph, keys = artifact_graph(tmp_path, names,
                                 [('a', 'b'), ('b', 'c'), ('c', 'd'), ('a', 'd'), ('a', names[4])],
                                 columns={'a': ['id', 'very_long_column_name_' * 4],
                                          'b': [f'field_{i}' for i in range(12)], 'd': ['id'], names[4]: ['id']})
    collapsed = layout_graph(graph, graph.nodes)
    expanded = layout_graph(graph, graph.nodes, set(keys.values()))
    assert all(box.height == 3 for box in collapsed.boxes.values())
    for name, resource_key in keys.items():
        assert expanded.boxes[resource_key].height == max(3, len(graph.node(resource_key).columns) + 2)
    assert expanded.boxes[keys[names[4]]].width == 44
    assert_nonoverlap(expanded)
    for source, target in expanded.edges:
        assert_clear(expanded, source, target)
    assert len(assert_clear(expanded, keys['a'], keys['d'], 2.5, 1.5)) > 1
    assert_clear(expanded, keys['b'], keys['c'], 12.5, 1.5)


def test_empty_semantic_ranks_leave_direct_routes_clear(tmp_path):
    graph, keys = artifact_graph(tmp_path, ['raw', 'fct_events'], [('raw', 'fct_events')], kinds={'raw': 'source'})
    layout = layout_graph(graph, graph.nodes)
    assert layout.boxes[keys['fct_events']].rank == 3
    assert len(assert_clear(layout, keys['raw'], keys['fct_events'])) == 1


def test_cycles_self_loops_and_disconnected_components(tmp_path):
    graph, keys = artifact_graph(tmp_path, ['a', 'b', 'c', 'sink', 'loop', 'alone'],
                                 [('a', 'b'), ('b', 'c'), ('c', 'a'), ('c', 'sink'), ('loop', 'loop')],
                                 layers={'b': 'intermediate'}, columns={'c': ['id', 'amount']})
    layout = layout_graph(graph, graph.nodes, [keys['c']])
    assert layout.cyclic == {keys[name] for name in ('a', 'b', 'c', 'loop')}
    assert {layout.boxes[keys[name]].rank for name in ('a', 'b', 'c')} == {2}
    assert layout.boxes[keys['sink']].rank == 3
    assert_nonoverlap(layout)
    for source, target in layout.edges:
        assert_clear(layout, source, target)


def test_explicit_tests_only_attach_to_declaring_owner(tmp_path):
    index = indexed(tmp_path, {'orders': 'select 1 as id', 'customers': 'select 1 as id'}, properties='''models:
  - name: orders
    columns:
      - name: id
        data_tests:
          - relationships:
              arguments:
                to: ref('customers')
                field: id
''')
    graph = LineageGraph(index, {})
    orders, customers = key(index, 'orders'), key(index, 'customers')
    test = next(test for test in index.tests[orders] if test.type == 'relationships')
    assert set(index.upstream[test.key]) == {orders, customers}
    hidden = layout_graph(graph, graph.select('All'))
    assert test.key not in hidden.boxes
    shown = layout_graph(graph, graph.select('All', tests=True))
    assert test.key in shown.boxes
    assert (orders, test.key) in shown.edges
    assert (customers, test.key) not in shown.edges
    assert shown.boxes[orders].rank == shown.boxes[customers].rank == 0
    assert shown.boxes[test.key].rank == 1
    isolated = layout_graph(graph, [test.key])
    assert not isolated.edges
    assert_nonoverlap(shown)


def test_empty_selection_has_no_extent(tmp_path):
    graph = LineageGraph(diamond(tmp_path), {})
    layout = layout_graph(graph, ())
    assert not layout.boxes and not layout.ranks and not layout.edges and not layout.cyclic
    assert layout.width == layout.height == 0


@pytest.mark.parametrize(('count', 'shape'), [(150, 'layered'), (1000, 'chain'), (1000, 'layered'), (1100, 'cycle')])
def test_large_graphs_have_bounded_deterministic_layout_and_routes(tmp_path, count, shape):
    names = [f'n{i:04}' for i in range(count)]
    if shape == 'layered':
        edges = [(names[i], names[j]) for i in range(count)
                 for j in (i + 20, i + 21, i + 40) if j < count]
    else:
        edges = list(zip(names, names[1:]))
        if shape == 'cycle':
            edges.append((names[-1], names[0]))
    graph, keys = artifact_graph(tmp_path, names, edges)
    start = perf_counter()
    layout = layout_graph(graph, graph.nodes)
    repeated = layout_graph(graph, list(reversed(list(graph.nodes))))
    for source, target in layout.edges:
        route = route_edge(layout, source, target)
        assert len(route) <= 9
        assert (route[0].x0, route[-1].x3) == (layout.boxes[source].x + layout.boxes[source].width,
                                             layout.boxes[target].x)
    elapsed = perf_counter() - start
    assert elapsed < 5.0, f'{count}-node {shape} layout/routing took {elapsed:.2f}s'
    assert layout == repeated
    assert set(layout.boxes) == set(keys.values())
    assert len(layout.edges) == len(edges)
    assert_nonoverlap(layout)
    if shape == 'chain':
        assert layout.boxes[keys[names[-1]]].rank == count - 1
    elif shape == 'cycle':
        assert layout.cyclic == frozenset(keys.values())
    else:
        assert all(layout.boxes[source].rank < layout.boxes[target].rank for source, target in layout.edges)
