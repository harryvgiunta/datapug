"""Shared Graph-to-Action Dispatch for lineage menus, inspector actions, and Phase 4/5 workflows."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

from datapug.completion.catalog import KEYWORDS
from datapug.dbt import DbtError
from datapug.dbt_exposures import dependency_expression
from datapug.dbt_index import DbtResource
from datapug.dbt_lineage import LineageGraph, LineageNode, node_dbt_selector
from datapug.dbt_run import _selector_literal
from datapug.sql import quote_identifier

_CTE_KEYWORDS = frozenset(KEYWORDS)
_SAFE_UNQUOTED_CTE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

if TYPE_CHECKING:
    from .app import DataPugApp
    from .lineage_workspace import LineageWorkspace


def valid_source_selector(resource: DbtResource | None) -> bool:
    if resource is None or resource.kind != 'source' or not resource.source or not resource.name:
        return False
    return all(_selector_literal(part) and ':' not in part and '+' not in part
               for part in (resource.source, resource.name))


@dataclass(frozen=True, slots=True)
class GraphActionTarget:
    """Immutable snapshot of the graph node and workspace context at action time."""

    key: str
    node: LineageNode
    resource: DbtResource | None
    home: str
    context: tuple
    selected_keys: tuple[str, ...] = ()
    column: str = ''
    failed_run: tuple[str, str, bool] | None = None  # (run_id, unique_id, can_investigate_live)
    has_diff: bool = False
    can_edit_exposure: bool = False


@dataclass(frozen=True, slots=True)
class GraphActionItem:
    id: str
    label: str
    enabled: bool = True
    separator_before: bool = False


def build_graph_action_target(ide: DataPugApp, workspace: LineageWorkspace, key: str) -> GraphActionTarget | None:
    graph = workspace.graph
    context = workspace.context()
    if graph is None or context is None or (key not in graph.nodes and key not in graph.test_nodes):
        return None
    node = graph.node(key)
    resource = graph.index.resources.get(key)
    selected_keys = tuple(sorted(k for k in workspace.canvas.multi_selected if k in graph.nodes or k in graph.test_nodes))
    col = workspace.canvas.selected_column if workspace.canvas.focused_key == key else ''
    attached_test_keys = tuple(t.key for t in graph.index.tests.get(key, ()))
    failed_run = ide.runs.find_failed_node(
        key,
        node_path=node.path,
        kind=node.kind,
        name=resource.name if resource is not None else node.display_name,
        attached_test_keys=attached_test_keys,
    )
    exposure = graph.index.exposures.get(key) if node.kind == 'exposure' else None
    can_edit_exposure = bool(exposure is not None and exposure.path)
    return GraphActionTarget(
        key=key,
        node=node,
        resource=resource,
        home=ide._dbt_home,
        context=context,
        selected_keys=selected_keys,
        column=col,
        failed_run=failed_run,
        has_diff=workspace.impact_report is not None,
        can_edit_exposure=can_edit_exposure,
    )


def available_graph_actions(ide: DataPugApp, graph: LineageGraph, target: GraphActionTarget) -> tuple[GraphActionItem, ...]:
    node = target.node
    resource = target.resource
    has_file = bool(node.path)
    is_model = node.kind == 'model' and has_file
    is_sql_model = is_model and node.path.lower().endswith('.sql')
    runnable = node.kind in {'model', 'seed', 'snapshot'} and has_file
    is_source = node.kind == 'source' and resource is not None
    can_source_sel = is_source and valid_source_selector(resource)
    is_test_node = node.kind in {'test', 'unit_test'}
    can_run_test = is_test_node and (
        node_dbt_selector(graph, target.key) is not None
        or (node.kind == 'unit_test' and has_file and node.path.lower().endswith(('.yml', '.yaml')))
    )
    is_exposure = node.kind == 'exposure' and target.key in graph.index.exposures
    has_yaml = bool(
        (resource is not None and resource.properties_path)
        or (has_file and node.path.lower().endswith(('.yml', '.yaml')))
        or is_model
    )
    in_multi = target.key in target.selected_keys
    busy = ide.session.busy
    runs_busy = ide.runs.busy

    items: list[GraphActionItem] = [
        GraphActionItem('edit', 'Edit', enabled=has_file),
        GraphActionItem('show', 'Show', enabled=has_file),
        GraphActionItem('ai-prompt', 'AI: New Prompt', enabled=True),
        *([GraphActionItem('apply-ai-file', 'Apply AI file…', enabled=not busy and not runs_busy)]
          if has_file and (node.path in ide.pending_edits.lineage_paths() or ide.lineage.ai_file_diff(target.key)) else []),
        GraphActionItem('inspect-diff', 'Inspect Diff / Impact', enabled=target.has_diff),
        GraphActionItem('explain-evidence', 'Explain Evidence / Gap', enabled=True),
    ]

    if target.failed_run is not None:
        _, _, live = target.failed_run
        label = 'Investigate Failure Evidence…' if live else 'Jump to Failure in Runs…'
        items.append(GraphActionItem('investigate-failure', label, enabled=True, separator_before=True))

    if is_test_node:
        items.append(GraphActionItem(
            'run-test-node',
            'Run This Unit Test Directly' if node.kind == 'unit_test' else 'Run This Test Directly',
            enabled=can_run_test and not busy and not runs_busy,
            separator_before=True,
        ))
        if has_file and (node.path.lower().endswith('.sql') or node.kind == 'unit_test'):
            items.append(GraphActionItem('delete-test-file', 'Delete Test File…',
                                         enabled=not busy and not runs_busy))

    if is_source:
        items.append(GraphActionItem(
            'source-freshness',
            'Check Source Freshness',
            enabled=can_source_sel and not busy and not runs_busy,
            separator_before=True,
        ))

    if is_exposure:
        items.extend((
            GraphActionItem('edit-exposure', 'Edit / Delete Exposure…',
                            enabled=target.can_edit_exposure and not busy, separator_before=True),
            GraphActionItem('build-exposure-upstream', 'Build Exposure Upstream',
                            enabled=not busy and not runs_busy),
            GraphActionItem('test-exposure-upstream', 'Test Exposure Upstream',
                            enabled=not busy and not runs_busy),
        ))

    # Execution scopes (preserved option IDs for compatibility)
    items.extend((
        GraphActionItem('run', 'Run · model only', enabled=runnable, separator_before=True),
        GraphActionItem('run-up', 'Run · + predecessors', enabled=runnable),
        GraphActionItem('run-down', 'Run · + successors', enabled=runnable or can_source_sel),
        GraphActionItem('run-both', 'Run · + predecessors & successors', enabled=runnable),
        GraphActionItem('test', 'Test · source only' if is_source else 'Test · model only',
                        enabled=runnable or can_source_sel, separator_before=True),
        GraphActionItem('test-up', 'Test · + predecessors', enabled=runnable),
        GraphActionItem('test-down', 'Test · + successors', enabled=runnable or can_source_sel),
        GraphActionItem('test-both', 'Test · + predecessors & successors', enabled=runnable),
        GraphActionItem('build', 'Build · model only', enabled=runnable, separator_before=True),
        GraphActionItem('build-up', 'Build · + predecessors', enabled=runnable),
        GraphActionItem('build-down', 'Build · + successors', enabled=runnable or can_source_sel),
        GraphActionItem('build-both', 'Build · + predecessors & successors', enabled=runnable),
    ))

    # Selection & authoritative dbt ls execution scope
    sel_count = len(target.selected_keys)
    sel_label = 'Remove from Multi-Selection' if in_multi else (
        f'Add to Multi-Selection ({sel_count} selected)' if sel_count else 'Add to Multi-Selection'
    )
    items.extend((
        GraphActionItem('toggle-select', sel_label, enabled=True, separator_before=True),
        GraphActionItem('execution-scope', 'Resolve Execution Scope (dbt ls)…', enabled=not busy),
    ))

    # Authoring, properties, tests & lifecycle actions
    items.extend((
        GraphActionItem('open-yaml', 'Jump to YAML Properties', enabled=has_yaml, separator_before=True),
        GraphActionItem('document-model', 'Document Model (YAML Form)', enabled=has_yaml),
        GraphActionItem('add-column-test', 'Add Column Test…', enabled=is_model and not busy),
        *(
            (GraphActionItem('rename-column', f'Rename Column {target.column!r}…', enabled=not busy),)
            if is_sql_model and target.column
            else ()
        ),
        GraphActionItem('create-data-test', 'Create Singular Data Test…', enabled=is_model and not busy),
        GraphActionItem('create-unit-test', 'Create Unit Test…', enabled=is_sql_model and not busy),
        GraphActionItem('create-downstream-model',
                        f'Create Downstream Model from Selection ({sel_count})…' if sel_count > 1 else 'Create Downstream Model…',
                        enabled=not busy and node.kind in {'model', 'source', 'seed', 'snapshot'}),
        GraphActionItem('create-exposure',
                        f'Create Exposure from Selection ({sel_count})…' if sel_count > 1 else 'Create Exposure…',
                        enabled=not busy and node.kind in {'model', 'source', 'seed', 'snapshot', 'metric'}),
    ))

    if is_model:
        items.extend((
            GraphActionItem('rename-model', 'Rename Model…', enabled=not busy, separator_before=True),
            GraphActionItem('move-model', 'Move Model…', enabled=not busy and not runs_busy),
            GraphActionItem('delete-model', 'Delete Model…', enabled=not busy and not runs_busy),
        ))

    # Open & split preview actions (built relation vs draft model compile+preview)
    open_label = (
        'Open Source YAML' if node.kind == 'source'
        else 'Open Exposure YAML' if node.kind == 'exposure'
        else 'Open YAML' if has_file and node.path.lower().endswith(('.yml', '.yaml'))
        else 'Open SQL'
    )
    items.extend((
        GraphActionItem('open', open_label, enabled=has_file, separator_before=True),
        GraphActionItem('split', 'Open in Split', enabled=has_file),
        GraphActionItem('preview', 'Query Built Relation',
                        enabled=node.kind in {'model', 'source', 'seed', 'snapshot'}),
        GraphActionItem('compile-preview-draft', 'Compile & Preview Current Draft',
                        enabled=is_sql_model and not busy),
        GraphActionItem('copy', "Copy source('…')" if node.kind == 'source' else "Copy ref('…')",
                        enabled=node.kind in {'model', 'source', 'seed', 'snapshot'}),
    ))
    return tuple(items)


def _exposure_deps_for_target(graph: LineageGraph, target: GraphActionTarget) -> tuple[str, ...]:
    keys = target.selected_keys if target.selected_keys else (target.key,)
    deps: list[str] = []
    seen: set[str] = set()
    for k in keys:
        res = graph.index.resources.get(k)
        if res is None:
            continue
        expr = dependency_expression(res, graph.index.package)
        if expr and expr not in seen:
            seen.add(expr)
            deps.append(expr)
    return tuple(deps)


def _format_cte_alias(name: str) -> str:
    if not _SAFE_UNQUOTED_CTE.fullmatch(name) or name.upper() in _CTE_KEYWORDS:
        return quote_identifier(name)
    return name


def _downstream_model_sql(graph: LineageGraph, target: GraphActionTarget) -> str:
    """Build starter SQL referencing the exact selected upstream model/source/seed/snapshot resources."""
    candidate_keys = [k for k in target.selected_keys if k in graph.index.resources]
    keys = tuple(candidate_keys) if candidate_keys else (target.key,)
    ctes: list[tuple[str, str]] = []
    seen_exprs: set[str] = set()
    used_names: set[str] = set()
    for k in keys:
        res = graph.index.resources.get(k)
        if res is None or res.kind not in {'model', 'source', 'seed', 'snapshot'}:
            continue
        expr = dependency_expression(res, graph.index.package)
        if not expr or expr in seen_exprs:
            continue
        seen_exprs.add(expr)
        raw_alias = f"{res.source}_{res.name}" if res.kind == 'source' and res.source else res.name
        alias = ''.join(ch if (ch.isalnum() or ch == '_') else '_' for ch in raw_alias).strip('_') or 'upstream'
        if alias[0].isdigit():
            alias = 'src_' + alias
        base = alias
        n = 2
        while alias.casefold() in used_names:
            alias = f"{base}_{n}"
            n += 1
        used_names.add(alias.casefold())
        ctes.append((_format_cte_alias(alias), expr))
    if not ctes:
        return ""
    blocks = [f"{alias} as (\n    select * from {{{{ {expr} }}}}\n)" for alias, expr in ctes]
    body = "with " + ",\n\n".join(blocks) + f"\n\nselect *\nfrom {ctes[0][0]}\n"
    for alias, _ in ctes[1:]:
        body += f"-- join {alias} on ...\n"
    return body


def dispatch_graph_action(ide: DataPugApp, workspace: LineageWorkspace,
                          target: GraphActionTarget, action_id: str) -> bool:
    """Execute one graph action with full stale-context revocation."""
    if not workspace.current or workspace.context() != target.context or workspace.graph is None:
        return False
    graph = workspace.graph
    key = target.key
    node = target.node

    if action_id == 'edit':
        workspace.edit_node(key)
        return True
    if action_id == 'show':
        workspace.show_node(key)
        return True
    if action_id == 'ai-prompt':
        workspace.ai_prompt(key)
        return True
    if action_id == 'apply-ai-file':
        if not node.path or ide.session.busy or ide.runs.busy:
            return False
        if node.path in ide.pending_edits.lineage_paths():
            workspace.review_pending_file(node.path)
        elif workspace.ai_file_diff(key) is not None:
            workspace.inspect_node_diff(key)
        else:
            return False
        return True
    if action_id == 'inspect-diff':
        workspace.inspect_node_diff(key)
        return True
    if action_id == 'explain-evidence':
        workspace.explain_evidence(key)
        return True
    if action_id == 'investigate-failure':
        if target.failed_run is None:
            ide._set_status(f'No failed run recorded for {node.display_name}.')
            return False
        run_id, node_id, _ = target.failed_run
        ide.action_investigate_node_failure(run_id, node_id)
        return True
    if action_id == 'run-test-node':
        workspace.run_test_node(key)
        return True
    if action_id == 'delete-test-file':
        if node.kind not in {'test', 'unit_test'} or not node.path:
            return False
        ide.action_dbt_delete_test_file(path=node.path)
        return True
    if action_id == 'source-freshness':
        res = target.resource
        if res is None or not valid_source_selector(res):
            return False
        selector = f"source:{res.source}.{res.name}"
        if res.package and res.package != graph.index.package and _selector_literal(res.package):
            selector = f"package:{res.package},{selector}"
        ide.action_dbt_source_freshness(select=selector)
        return True
    if action_id == 'edit-exposure':
        ide.action_dbt_edit_exposure(key)
        return True
    if action_id == 'build-exposure-upstream':
        ide.action_dbt_run_exposure_upstream(key, verb='build')
        return True
    if action_id == 'test-exposure-upstream':
        ide.action_dbt_run_exposure_upstream(key, verb='test')
        return True
    if action_id == 'create-exposure':
        deps = _exposure_deps_for_target(graph, target)
        ide.action_dbt_new_exposure(preselected_deps=deps)
        return True
    if action_id == 'toggle-select':
        workspace.canvas.toggle_multi_select(key)
        return True
    if action_id == 'execution-scope':
        workspace.open_execution_scope()
        return True
    if action_id == 'open-yaml':
        ide._open_dbt_properties(path=node.path or None, resource_key=key, open_yaml_form=False)
        return True
    if action_id == 'document-model':
        ide._open_dbt_properties(path=node.path or None, resource_key=key, open_yaml_form=True)
        return True
    if action_id == 'add-column-test':
        cols = tuple(c.name for c in node.columns)
        ide.action_add_column_test(path=node.path or None, column=target.column, columns=cols)
        return True
    if action_id == 'rename-column':
        if not node.path or not target.column:
            return False
        ide.action_dbt_rename_column(path=node.path, column=target.column)
        return True
    if action_id == 'create-downstream-model':
        starter_sql = _downstream_model_sql(graph, target)
        ide.action_new_dbt_file(model=True, initial_body=starter_sql)
        return True
    if action_id == 'create-data-test':
        ide.action_create_dbt_test(path=node.path or None)
        return True
    if action_id == 'create-unit-test':
        ide.action_create_dbt_unit_test(path=node.path or None)
        return True
    if action_id == 'rename-model':
        ide.action_dbt_rename(path=node.path or None)
        return True
    if action_id == 'move-model':
        ide.action_dbt_move_model(path=node.path or None)
        return True
    if action_id == 'delete-model':
        ide.action_dbt_delete_model(path=node.path or None)
        return True
    if action_id in {'open', 'split'}:
        workspace.open_node(key, split=action_id == 'split')
        return True
    if action_id in {'preview', 'query-built'}:
        workspace.preview(key)
        return True
    if action_id == 'compile-preview-draft':
        ide.action_compile_and_preview_draft(path=node.path or None)
        return True
    if action_id == 'copy':
        try:
            ide.copy_to_clipboard(workspace.reference(key))
        except DbtError as exc:
            ide._set_status(str(exc))
        else:
            ide._set_status('dbt reference copied')
        return True
    for verb in ('run', 'test', 'build'):
        if action_id in {verb, f'{verb}-up', f'{verb}-down', f'{verb}-both'}:
            workspace.run_dbt(
                key,
                verb,
                upstream=action_id in {f'{verb}-up', f'{verb}-both'},
                downstream=action_id in {f'{verb}-down', f'{verb}-both'},
            )
            return True
    return False
