"""Offline presentation rules. Neither a graph lens nor a status filter is a dbt selection."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from datapug.dbt_lineage import ColumnTrace, LineageGraph, node_dbt_selector
from datapug.lineage_diff import LineageImpactReport, NodeDiffStatus

from .model_badges import WorkspaceModelBadges

FILTERS = {
    'failed': ('Failed', 'Failed runs and tests'),
    'stale': ('Stale', 'Passes on an older revision or overdue source data'),
    'modified': ('Modified', 'Draft, Git, comparison or AI changes'),
    'impacted': ('Impacted', 'Downstream of a change'),
    'ai': ('AI pending', 'Pending AI edits and files awaiting AI review'),
}


@dataclass(frozen=True, slots=True)
class TraceReview:
    """Model picks supported by the pinned value path, independent of the viewport."""

    origin: tuple[str, str]
    models: frozenset[str]
    consumers: int
    partial: bool

    @classmethod
    def from_trace(cls, graph: LineageGraph, origin: tuple[str, str], trace: ColumnTrace) -> TraceReview:
        # A trace also includes *inputs*. Walk forward from this exact port,
        # not from every model on the trace (or every column on a join).
        outputs: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        for edge in trace.edges:
            outputs[edge.source_model, edge.source_col].append((edge.target_model, edge.target_col))
        pending = [origin]
        seen = {origin}
        while pending:
            for target in outputs.get(pending.pop(), ()):
                if target not in seen:
                    seen.add(target)
                    pending.append(target)
        reached = {key for key, _ in seen}
        models = {key for key in reached if graph.nodes[key].kind == 'model'}
        selectable = frozenset(key for key in models if node_dbt_selector(graph, key))
        # An unresolved child can be missing from the value edges entirely.
        boundary = {key for key, _ in trace.columns}
        for key in reached:
            boundary.update(graph.downstream.get(key, ()))
        partial = (graph.limited or selectable != models or any(
            not graph.node_evidence[key].complete or
            (graph.nodes[key].kind == 'model' and key not in graph.analyzed_keys)
            for key in boundary
        ))
        return cls(origin, selectable, len(models) - int(origin[0] in models), partial)

    @property
    def evidence(self) -> str:
        count = f'{self.consumers} known consumer' + ('' if self.consumers == 1 else 's')
        return count + (' · partial evidence / unresolved branches possible' if self.partial else '')


def matching_nodes(graph: LineageGraph, candidates: frozenset[str], filters: set[str],
                   badges: WorkspaceModelBadges, report: LineageImpactReport | None,
                   has_review: Callable[[str, str], bool]) -> frozenset[str]:
    """Union active chips within the selector. Never infer a direct change from downstream impact."""
    if not filters:
        return candidates
    matches = set()
    changed = {'added', 'modified', 'renamed'}
    for key in candidates:
        node = graph.node(key)
        badge = badges.for_node(key, node_path=node.path, kind=node.kind, name=node.display_name)
        impact = report.impact_for(key) if report else None
        direct = impact is not None and impact.status in (NodeDiffStatus.ADDED, NodeDiffStatus.MODIFIED)
        if (
            'failed' in filters and (badge.failed or badge.run_status == 'fail'
                                     or any(test.status == 'fail' for test in node.tests))
            or 'stale' in filters and (badge.run_status == 'stale_pass' or badge.run_stale
                                       or badge.freshness_status in ('warn', 'error'))
            or 'modified' in filters and (node.dirty or direct or badge.git_status in changed
                                          or badge.branch_status in changed)
            or 'impacted' in filters and ((impact and impact.status == NodeDiffStatus.DOWNSTREAM_IMPACTED)
                                          or badge.git_status == 'impacted' or badge.branch_status == 'impacted')
            or 'ai' in filters and (badge.ai_pending or has_review(key, node.path))
        ):
            matches.add(key)
    return frozenset(matches)


@dataclass
class Neighborhood:
    """Explore only explicitly expanded parent/child sets, even on cyclic graphs."""

    root: str
    branches: set[tuple[str, str]] = field(default_factory=set)

    def visible(self, graph: LineageGraph, *, sources: bool, exposures: bool, tests: bool) -> frozenset[str]:
        # Recompute reachability from the root on collapse: a shared child can still
        # be reachable through another branch. Never use test edges for ancestry.
        seen = {self.root}
        stack = [self.root]
        while stack:
            key = stack.pop()
            for direction in ('upstream', 'downstream'):
                if (key, direction) not in self.branches:
                    continue
                for other in graph.neighbors(key, direction):
                    if other in seen:
                        continue
                    kind = graph.node(other).kind
                    if (kind == 'source' and not sources) or (kind == 'exposure' and not exposures):
                        continue
                    seen.add(other)
                    stack.append(other)
        self.branches = {branch for branch in self.branches if branch[0] in seen}
        if tests:
            seen.update(test for owner, test in graph.test_edges if owner in seen)
        return frozenset(seen)
