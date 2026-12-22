"""Shared Graph-to-Action Dispatch for lineage menus, inspector actions, and Phase 4/5 workflows."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import TYPE_CHECKING

from datapug.completion.catalog import KEYWORDS
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_exposures import dependency_expression
from datapug_dbt.dbt_index import DbtResource
from datapug_dbt.dbt_lineage import LineageGraph, LineageNode, node_dbt_selector
from datapug_dbt.dbt_run import _selector_literal
from datapug.sql import quote_identifier

_CTE_KEYWORDS = frozenset(KEYWORDS)
_SAFE_UNQUOTED_CTE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_RELATION_KINDS = frozenset({'model', 'source', 'seed', 'snapshot'})
# Navigation uses the captured graph or opens a file with its explicit home.
# Other commands may resolve paths, selectors or settings in the configured project.
_GRAPH_LOCAL = frozenset({
    'show', 'edit', 'open', 'split', 'copy', 'toggle-select', 'explain-evidence',
    'inspect-diff', 'inspect-overview',
    'exclude-selector', 'exclude-selector-up', 'exclude-selector-down',
    'exclude-selector-both', 'exclude-selector-selection', 'unexclude-selector',
})

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp
    from .dbt import ColumnTestChoice
    from .lineage_workspace import LineageWorkspace


def graph_project_error(ide: DataPugApp, home: str) -> str:
    if not home or home != ide.session.dbt_project_dir:
        return 'Open the configured dbt project first.'
    return ''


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
    hidden_selected: int = 0
    excluded_in_selector: bool = False

    @property
    def creation_keys(self) -> tuple[str, ...]:
        """An unrelated selection belongs to the canvas, not to this node's Create menu."""
        return self.selected_keys if self.key in self.selected_keys else (self.key,)


@dataclass(frozen=True, slots=True)
class GraphActionItem:
    """A dispatchable command or a navigation-only group of commands."""

    id: str
    label: str
    disabled_reason: str = ''
    children: tuple[GraphActionItem, ...] = ()

    @property
    def enabled(self) -> bool:
        return not self.disabled_reason


def build_graph_action_target(ide: DataPugApp, workspace: LineageWorkspace, key: str) -> GraphActionTarget | None:
    graph = workspace.graph
    context = workspace.context()
    if graph is None or context is None or (key not in graph.nodes and key not in graph.test_nodes):
        return None
    node = graph.node(key)
    resource = graph.index.resources.get(key)
    canvas = workspace.canvas
    selected_keys = tuple(sorted(k for k in canvas.multi_selected if k in graph.nodes or k in graph.test_nodes))
    col = canvas.selected_column if canvas.focused_key == key else ''
    attached_test_keys = tuple(t.key for t in graph.index.tests.get(key, ()))
    failed_run = None if graph_project_error(ide, ide._dbt_home) else ide.runs.find_failed_node(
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
        hidden_selected=sum(k not in canvas.visible_keys for k in selected_keys),
        column=col,
        failed_run=failed_run,
        has_diff=workspace.impact_report is not None,
        can_edit_exposure=can_edit_exposure,
        excluded_in_selector=canvas.is_excluded_in_selector(key),
    )


def available_graph_actions(ide: DataPugApp, graph: LineageGraph, target: GraphActionTarget) -> tuple[GraphActionItem, ...]:
    node = target.node
    resource = target.resource
    has_file = bool(node.path)
    is_model = node.kind == 'model' and has_file
    is_sql_model = is_model and node.path.lower().endswith('.sql')
    is_relation = node.kind in _RELATION_KINDS
    is_source = node.kind == 'source'
    is_exposure = node.kind == 'exposure' and target.key in graph.index.exposures
    is_yaml = node.path.lower().endswith(('.yml', '.yaml'))
    has_yaml = bool(
        (resource is not None and resource.properties_path)
        or is_yaml
        or is_model
    )
    busy = ide.session.busy
    run_busy = busy or ('dbt run in progress' if ide.runs.busy else '')
    items: list[GraphActionItem] = []
    if has_file:
        items.extend((GraphActionItem('show', 'Show'), GraphActionItem('edit', 'Edit')))
    items.append(GraphActionItem('ai-prompt', 'AI: New Prompt'))
    if is_relation:
        items.append(GraphActionItem('preview', 'Query Built Relation'))
    if is_sql_model:
        items.append(GraphActionItem('compile-preview-draft', 'Compile & Preview Current Draft', busy))
    if target.failed_run is not None:
        _, _, live = target.failed_run
        label = 'Investigate Failure Evidence…' if live else 'Jump to Failure in Runs…'
        items.append(GraphActionItem('investigate-failure', label))

    # Custom scope opens the same verb/selection dialog from each execution menu.
    scope = GraphActionItem('execution-scope', 'Custom Execution Scope (dbt ls)…', busy)
    manage: list[GraphActionItem] = []
    if is_relation:
        if is_source:
            blocked = run_busy if valid_source_selector(resource) else 'invalid source selector'
        else:
            blocked = run_busy if has_file else 'no authored file'
        for verb in ('run', 'test', 'build'):
            commands = []
            if not is_source or verb == 'test':
                commands.append(GraphActionItem(verb, f'This {node.kind} only', blocked))
            if not is_source:
                commands.append(GraphActionItem(f'{verb}-up', 'Include predecessors', blocked))
            commands.append(GraphActionItem(f'{verb}-down', 'Include successors', blocked))
            if not is_source:
                commands.append(GraphActionItem(f'{verb}-both', 'Include predecessors & successors', blocked))
            commands.append(scope)
            items.append(GraphActionItem(f'group-{verb}', verb.title(), children=tuple(commands)))
        if is_source and resource is not None:
            items.append(GraphActionItem('source-freshness', 'Check Source Freshness', blocked))
    else:
        if node.kind in {'test', 'unit_test'}:
            can_run = node_dbt_selector(graph, target.key) is not None or (node.kind == 'unit_test' and is_yaml)
            label = 'Run This Unit Test Directly' if node.kind == 'unit_test' else 'Run This Test Directly'
            items.append(GraphActionItem('run-test-node', label, run_busy if can_run else 'no test selector'))
            if has_file and (node.path.lower().endswith('.sql') or node.kind == 'unit_test'):
                manage.append(GraphActionItem('delete-test-file', 'Delete Test File…', run_busy))
        elif is_exposure:
            items.extend((
                GraphActionItem('build-exposure-upstream', 'Build Exposure Upstream', run_busy),
                GraphActionItem('test-exposure-upstream', 'Test Exposure Upstream', run_busy),
            ))
            manage.append(GraphActionItem('edit-exposure', 'Edit / Delete Exposure…',
                                          busy if target.can_edit_exposure else 'no exposure file'))
        items.append(scope)

    kind_name = node.kind.replace('_', ' ')
    kind_label = kind_name.title()
    exclude_token = graph.selector_token(target.key)
    if exclude_token is None:
        items.append(GraphActionItem('exclude-selector', f'Exclude {kind_label} from Selector', 'no literal selector'))
    else:
        has_up = bool(graph.upstream.get(target.key))
        has_down = bool(graph.downstream.get(target.key))
        selectable_creation = tuple(k for k in target.creation_keys if graph.selector_token(k) is not None)
        exclude_commands: list[GraphActionItem] = []
        if target.excluded_in_selector:
            exclude_commands.append(GraphActionItem('unexclude-selector', 'Remove from Exclusions'))
        exclude_commands.append(GraphActionItem('exclude-selector', f'This {kind_name} only'))
        if has_up:
            exclude_commands.append(GraphActionItem('exclude-selector-up', 'Exclude with predecessors (+)'))
        if has_down:
            exclude_commands.append(GraphActionItem('exclude-selector-down', 'Exclude with successors (+)'))
        if has_up and has_down:
            exclude_commands.append(GraphActionItem('exclude-selector-both', 'Exclude predecessors & successors'))
        if len(selectable_creation) > 1:
            exclude_commands.append(
                GraphActionItem('exclude-selector-selection', f'Exclude Selection ({len(selectable_creation)} selected)')
            )
        if len(exclude_commands) == 1:
            items.append(GraphActionItem('exclude-selector', f'Exclude {kind_label} from Selector'))
        else:
            items.append(GraphActionItem('group-exclude', 'Exclude from Selector', children=tuple(exclude_commands)))

    count = len(target.selected_keys)
    selection = 'Remove from Multi-Selection' if target.key in target.selected_keys else (
        f'Add to Multi-Selection ({count} selected)' if count else 'Add to Multi-Selection'
    )
    items.append(GraphActionItem('toggle-select', selection))

    files: list[GraphActionItem] = []
    if has_file:
        label = ('Open Source YAML' if is_source else 'Open Exposure YAML' if is_exposure
                 else 'Open YAML' if is_yaml else 'Open SQL' if node.path.lower().endswith('.sql') else 'Open File')
        files.extend((GraphActionItem('open', label), GraphActionItem('split', 'Open in Split')))
    if is_relation:
        files.append(GraphActionItem('copy', "Copy source('…')" if is_source else "Copy ref('…')",
                                     '' if resource is not None else 'no dbt declaration'))
    if files:
        items.append(GraphActionItem('group-open', 'Open & Copy' if is_relation else 'Open', children=tuple(files)))

    inspect = [
        GraphActionItem('inspect-diff', 'Inspect Diff / Impact', '' if target.has_diff else 'no active diff'),
        GraphActionItem('inspect-overview', 'Project Diff Overview', '' if target.has_diff else 'no active diff'),
        GraphActionItem('explain-evidence', 'Explain Evidence / Gap'),
    ]
    if has_yaml:
        inspect.append(GraphActionItem('open-yaml', 'Jump to YAML Properties'))
        inspect.append(GraphActionItem('document-model', 'Document Model (YAML Form)' if is_model else 'Open YAML Form'))
    items.append(GraphActionItem('group-inspect', 'Docs & Evidence' if has_yaml else 'Diff & Evidence',
                                 children=tuple(inspect)))

    create: list[GraphActionItem] = []
    if is_model:
        create.extend((
            GraphActionItem('add-column-test', 'Add Column Test…', busy),
            GraphActionItem('create-data-test', 'Create Singular Data Test…', busy),
        ))
        if is_sql_model:
            create.append(GraphActionItem('create-unit-test', 'Create Unit Test…', busy))
            if target.column:
                manage.append(GraphActionItem('rename-column', f'Rename Column {target.column!r}…', busy))
        manage.extend((
            GraphActionItem('rename-model', 'Rename Model…', busy),
            GraphActionItem('move-model', 'Move Model…', run_busy),
            GraphActionItem('delete-model', 'Delete Model…', run_busy),
        ))
    suffix = ''
    if len(target.creation_keys) > 1:
        hidden = f', {target.hidden_selected} hidden' if target.hidden_selected else ''
        suffix = f' from Selection ({count} selected{hidden})'
    elif count and target.key not in target.selected_keys:
        suffix = ' from This Node Only'
    if is_relation:
        create.append(GraphActionItem('create-downstream-model', f'Create Downstream Model{suffix}…', busy))
    if is_relation or node.kind == 'metric':
        create.append(GraphActionItem('create-exposure', f'Create Exposure{suffix}…', busy))
    if create:
        items.append(GraphActionItem('group-create', 'Create', children=tuple(create)))
    if manage:
        items.append(GraphActionItem('group-manage', 'Manage', children=tuple(manage)))
    reason = graph_project_error(ide, target.home)
    if reason:
        def restrict(item: GraphActionItem) -> GraphActionItem:
            if item.children:
                return replace(item, children=tuple(map(restrict, item.children)))
            return item if item.id in _GRAPH_LOCAL else replace(item, disabled_reason=reason)

        return tuple(map(restrict, items))
    return tuple(items)


def _exposure_deps_for_target(graph: LineageGraph, target: GraphActionTarget) -> tuple[str, ...]:
    deps: list[str] = []
    seen: set[str] = set()
    for k in target.creation_keys:
        res = graph.index.resources.get(k)
        if res is None or (res.kind not in _RELATION_KINDS and res.kind != 'metric'):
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
    ctes: list[tuple[str, str]] = []
    seen_exprs: set[str] = set()
    used_names: set[str] = set()
    for k in target.creation_keys:
        res = graph.index.resources.get(k)
        if res is None or res.kind not in _RELATION_KINDS:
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
                          target: GraphActionTarget, action_id: str, *, choice: ColumnTestChoice | None = None) -> bool:
    """Execute one graph action with full stale-context revocation."""
    if (not workspace.current or workspace.context() != target.context or workspace.graph is None
            or target.home != ide._dbt_home):
        return False
    if action_id not in _GRAPH_LOCAL and (reason := graph_project_error(ide, target.home)):
        ide._set_status(reason)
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
    if action_id in {'inspect-diff', 'inspect-overview'}:
        workspace.inspect_node_diff(key if action_id == 'inspect-diff' else '')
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
    if action_id in {'exclude-selector', 'exclude-selector-up', 'exclude-selector-down', 'exclude-selector-both'}:
        ok = workspace.canvas.exclude_from_selector(
            key,
            upstream=action_id in {'exclude-selector-up', 'exclude-selector-both'},
            downstream=action_id in {'exclude-selector-down', 'exclude-selector-both'},
        )
        if ok:
            workspace.canvas.focus_view()
            ide._set_status(f'Selector: {workspace.canvas.selector}')
        return ok
    if action_id == 'exclude-selector-selection':
        picks = tuple(
            (k, False, False) for k in target.creation_keys
            if k in graph._node_keys and graph.selector_token(k) is not None
        )
        if not picks:
            return False
        ok = workspace.canvas.exclude_nodes_from_selector(picks)
        if ok:
            workspace.canvas.focus_view()
            ide._set_status(f'Selector: {workspace.canvas.selector}')
        return ok
    if action_id == 'unexclude-selector':
        ok = workspace.canvas.remove_from_selector_exclusions(key)
        if ok:
            workspace.canvas.focus_view()
            ide._set_status(f'Selector: {workspace.canvas.selector}')
        return ok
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
        ide.action_add_column_test(path=node.path or None, column=target.column, columns=cols, choice=choice)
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
