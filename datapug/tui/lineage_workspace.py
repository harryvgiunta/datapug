"""Ephemeral lineage editor tab and explicit, source-guarded IDE actions."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles
from datapug.dbt_generic_tests import discover_generic_tests
from datapug.dbt_index import DbtResource
from datapug.dbt_lineage import (
    ColumnTrace, GraphSelectionScope, GraphSelectionSpec, LineageGraph,
    layer_badge, node_dbt_selector, resolve_execution_scope_via_dbt_ls,
)
from datapug.dbt_run import (
    DbtRun, _check_execution_project, _selector_literal, dbt_named_selectors, prepare_dbt_run,
)
from datapug.diff_state import DiffMode, file_diff_to_inline_changes
from datapug.line_patch import LinePatch
from datapug.lineage_diff import LineageImpactReport, NodeDiffStatus, NodeImpact
from datapug.lineage_positions import LineagePositions
from datapug.shadow_git import FileDiff
from datapug.sql import quote_identifier, relation_parts
from datapug.yaml_review import EntryKey
from .ai import ComposerArea
from .dbt import ColumnTestChoice, column_test_names
from .diff_view import LineageDiffPopup
from .editing import DraftTextArea
from .lineage_canvas import LineageCanvas
from .lineage_dispatch import (
    GraphActionItem, available_graph_actions, build_graph_action_target,
    dispatch_graph_action, graph_project_error,
)
from .lineage_explore import port_label
from .lineage_inspector import DbtLineage
from .model_badges import WorkspaceModelBadges
from .pending_edits import ApplyFileButton
from .query_editor import QueryTextArea
from .query_toolbar import QueryActions

if TYPE_CHECKING:
    from .app import DataPugApp
    from .dbt_authoring import _Site


def _valid_source_selector(resource: DbtResource | None) -> bool:
    if resource is None or resource.kind != 'source' or not resource.source or not resource.name:
        return False
    return all(_selector_literal(part) and ':' not in part and '+' not in part
               for part in (resource.source, resource.name))


class FloatingHeader(Horizontal):
    """Draggable title bar for floating overlays inside #dbt-compile-split."""

    def __init__(self, target_selector: str, *children: Widget, **kwargs) -> None:
        super().__init__(*children, **kwargs)
        self._target_selector = target_selector
        self._drag: tuple[int, int, int, int] | None = None

    def _target(self) -> Widget | None:
        if self.parent is None:
            return None
        try:
            return self.app.query_one(self._target_selector, Widget)
        except Exception:
            return None

    def _cancel_drag(self) -> None:
        if self._drag is not None:
            self._drag = None
            self.release_mouse()

    def on_mount(self) -> None:
        for button in self.query(Button):
            button.active_effect_duration = 0

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button != 1:
            return
        widget = self.screen.get_widget_at(*event.screen_offset)[0]
        if isinstance(widget, Button):
            return
        target = self._target()
        if target is None or target.styles.position != 'absolute':
            return
        offset = target.styles.offset
        start_x = int(offset.x.value) if offset else 0
        start_y = int(offset.y.value) if offset else 0
        self._drag = (event.screen_x, event.screen_y, start_x, start_y)
        self.capture_mouse()
        event.stop()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._drag is None:
            return
        target = self._target()
        if target is None or not isinstance(target.parent, Widget) or target.styles.position != 'absolute':
            self._cancel_drag()
            return
        origin_x, origin_y, start_x, start_y = self._drag
        bounds = target.parent.content_size
        width = target.outer_size.width or int(target.styles.width.value if target.styles.width else 0)
        height = target.outer_size.height or int(target.styles.height.value if target.styles.height else 0)
        new_x = max(0, min(start_x + event.screen_x - origin_x, max(0, bounds.width - width)))
        new_y = max(0, min(start_y + event.screen_y - origin_y, max(0, bounds.height - height)))
        target.styles.offset = (new_x, new_y)
        setattr(target, '_floating_positioned', True)
        event.stop()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._drag is not None and event.button == 1:
            self._cancel_drag()
            event.stop()

    def on_mouse_release(self) -> None:
        self._cancel_drag()

    def on_hide(self) -> None:
        self._cancel_drag()

    def on_unmount(self) -> None:
        self._cancel_drag()


class LineageEditorWindow(Vertical):
    """Scope Escape to the floating editor without changing ordinary SQL editing."""

    BINDINGS = [Binding('escape', 'close', 'Close in-graph editor', id='lineage_editor_close')]

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == 'close':
            lineage = cast("DataPugApp", self.app).lineage
            return lineage.visible and lineage.graph_edit
        return super().check_action(action, parameters)

    def action_close(self) -> None:
        cast("DataPugApp", self.app).lineage.close_graph_editor()


class LineageCodePopup(Vertical):
    """Read-only syntax-highlighted code viewer spawned inside the Lineage graph."""

    BINDINGS = [Binding('escape', 'close', 'Close code preview', id='lineage_show_close')]

    def __init__(self, *, id: str = 'lineage-code-popup') -> None:
        super().__init__(id=id)
        self.node_key = ''
        self.path = ''
        self.code_text = ''
        self.display = False
        self.viewer = QueryTextArea('', read_only=True, show_line_numbers=True, id='lineage-show-code')
        self.apply_button = ApplyFileButton('Apply', id='lineage-show-apply', variant='success', compact=True)

    def compose(self) -> ComposeResult:
        with FloatingHeader('#lineage-code-popup', id='lineage-show-header', classes='lineage-floating-header'):
            yield Static('', id='lineage-show-title', classes='lineage-floating-title', markup=False)
            yield Static('Read-only', id='lineage-show-badge', classes='lineage-floating-badge', markup=False)
            yield self.apply_button
            yield Button('Edit', id='lineage-show-edit', compact=True, tooltip='Open in full in-graph query editor')
            yield Button('Show diffs', id='lineage-show-diffs', compact=True,
                         tooltip='Inspect code changes, columns, and downstream impact')
            yield Button('Copy', id='lineage-show-copy', compact=True, tooltip='Copy code to clipboard')
            yield Button(Content('[x]'), id='lineage-show-close', classes='pane-close', compact=True,
                         tooltip='Close code preview (Esc)')
        yield self.viewer

    def show_code(self, key: str, title: str, path: str, text: str, *, dialect: str, row: int = 0) -> None:
        self.node_key = key
        self.path = path
        self.code_text = text
        suffix = Path(path).suffix.lower()
        viewer = self.viewer
        viewer.dialect = dialect
        viewer.file_format = 'sql' if suffix == '.sql' else 'yaml' if suffix in {'.yml', '.yaml'} else 'text'
        viewer.load_text(text)
        viewer.move_cursor((min(max(0, row), max(0, viewer.document.line_count - 1)), 0))
        heading = self.query_one('#lineage-show-title', Static)
        label = f'{title} · {path}' if title else path
        heading.update(label)
        heading.tooltip = Content(label)
        self.query_one('#lineage-show-edit').display = bool(key)
        self.query_one('#lineage-show-diffs').display = bool(key)
        self.display = True

    def show_review(self, review: LinePatch | FileDiff | None) -> None:
        """Bind Apply to the exact proposal or on-disk diff shown, never to the focused card."""
        patch = review if isinstance(review, LinePatch) else None
        if patch is not None and patch.before != self.code_text:
            # A single hunk was applied. The remaining edits have a new authored baseline.
            self.code_text = patch.before
            self.viewer.load_text(patch.before)
        self.viewer.set_pending_patch(patch)
        self.apply_button.patch = review
        self.apply_button.label = 'Apply File' if self.viewer.file_format == 'yaml' else 'Apply'
        self.apply_button.display = review is not None
        self.apply_button.tooltip = ('Write the proposed edits to this file only' if patch else
                                     'Accept the AI edits in this file only and unlock it for editing')
        self.query_one('#lineage-show-badge').display = review is None
        self.query_one('#lineage-show-copy').tooltip = 'Copy proposed file' if patch else 'Copy code to clipboard'

    def close_popup(self) -> None:
        self.display = False
        self.node_key = ''
        self.path = ''
        self.apply_button.patch = None
        self.viewer.set_pending_patch(None)
        self.code_text = ''

    def action_close(self) -> None:
        cast("DataPugApp", self.app).lineage.close_show()


class LineageActions(ModalScreen[str | None]):
    BINDINGS = [
        Binding('escape,left', 'cancel', 'Back / Close', priority=True),
        Binding('right', 'open_group', 'Open submenu', priority=True),
    ]
    DEFAULT_CSS = """
    LineageActions { align: center middle; background: transparent; }
    LineageActions.anchored { align: left top; }
    LineageActions OptionList { width: 44; max-width: 100%; height: auto; max-height: 90%;
                               border: round $primary; background: $surface; }
    LineageActions.anchored OptionList { position: absolute; max-height: 100%; }
    """

    def __init__(self, graph: LineageGraph, key: str, *, items: tuple[GraphActionItem, ...],
                 anchor: tuple[int, int] | None = None, column: str = '') -> None:
        super().__init__(classes='anchored' if anchor is not None else None)
        self._graph = graph
        self._column = column
        self.column_tests: dict[str, ColumnTestChoice] = {}
        self._node = graph.node(key)
        self._items = items
        self._groups = {item.id: item for item in items if item.children}
        self._group: GraphActionItem | None = None
        self._anchor = anchor
        self._root_height = 0

    def compose(self) -> ComposeResult:
        yield OptionList(id='lineage-column-actions' if self._column else 'lineage-node-actions', markup=False)

    def on_mount(self) -> None:
        self._show_page(None)
        if self._column and self._items[0].enabled:
            self.run_worker(self._load_column_tests())

    async def _load_column_tests(self) -> None:
        ide = cast('DataPugApp', self.app)
        home = ide._dbt_home
        if ide.lineage.graph is not self._graph or not ide.lineage.current or graph_project_error(ide, home):
            self.dismiss(None)
            return
        tests = await asyncio.to_thread(discover_generic_tests, home, ide._dbt_project_drafts(home))
        if not self.is_mounted or ide.screen is not self:
            return
        if ide.lineage.graph is not self._graph or not ide.lineage.current or home != ide._dbt_home:
            self.dismiss(None)
            return
        self.column_tests = {f'test:{name}': ColumnTestChoice(name, tests, self._graph.index)
                             for name in column_test_names(tests)}
        children = tuple(GraphActionItem(key, f'{choice.name}…' if choice.needs_input else f'Add {choice.name}')
                         for key, choice in self.column_tests.items())
        group = replace(self._items[0], children=children)
        self._groups[group.id] = group
        if self._group is not None:
            self._show_page(group)

    def _show_page(self, group: GraphActionItem | None) -> None:
        menu = self.query_one(OptionList)
        previous = self._group
        self._group = group
        choices = [Option('‹ Back', id='back')] if group else []
        for item in group.children if group else self._items:
            label = f'{item.label}  ›' if item.children else item.label
            if not item.enabled:
                label += f' — {item.disabled_reason}'
            choices.append(Option(label, id=item.id, disabled=not item.enabled))
        menu.set_options(choices)
        name = self._node.display_name
        if self._column:
            name += f'.{self._column}'
        menu.border_title = Content(f'{group.label} · {name}' if group else name)
        if self._column:
            subtitle = 'Add writes YAML · … details' if group else 'Esc Close'
        else:
            subtitle = 'Esc / ← Back' if group else layer_badge(self._node.layer)
        menu.border_subtitle = Content(subtitle)
        self._place_menu()
        if previous is not None and group is None:
            menu.highlighted = menu.get_option_index(previous.id)
        else:
            menu.action_first()
            # Manage may contain only Delete. Never preselect a destructive action.
            if group and group.id != 'group-manage':
                menu.action_cursor_down()
        menu.focus()
        self.call_after_refresh(menu.scroll_to_highlight)

    def _place_menu(self) -> None:
        if self._anchor is None:
            return
        menu = self.query_one(OptionList)
        ax, ay = self._anchor
        size = self.app.size
        width = min(32 if self._column and not self._group else 44, size.width)
        gutter = menu.styles.gutter
        wanted = menu.get_content_height(size, size, max(1, width - gutter.width)) + gutter.height
        min_top = 6 if size.height >= 24 else 0
        height = min(wanted, 14 if self._column else 24, size.height - min_top)
        # Keep the submenu at its parent's origin even when opening above the card.
        if self._group is None:
            self._root_height = height
        footprint = max(self._root_height, height)
        x = max(0, min(ax, size.width - width))
        y = ay + 1 if ay + 1 + footprint <= size.height else ay - footprint
        y = max(min_top, min(y, size.height - height))
        menu.styles.width = width
        menu.styles.height = height
        menu.styles.offset = (x, y)

    def on_resize(self) -> None:
        self._place_menu()
        self.call_after_refresh(self.query_one(OptionList).scroll_to_highlight)

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:
            self.dismiss(None)

    @on(OptionList.OptionSelected)
    def _choose(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_id == 'back':
            self.action_cancel()
        elif event.option_id in self._groups:
            self._show_page(self._groups[event.option_id])
        else:
            self.dismiss(event.option_id)

    def action_open_group(self) -> None:
        option = self.query_one(OptionList).highlighted_option
        if option and not option.disabled and option.id in self._groups:
            self._show_page(self._groups[option.id])

    def action_cancel(self) -> None:
        if self._group is not None:
            self._show_page(None)
        else:
            self.dismiss(None)


class LineageAIPromptScreen(ModalScreen[str | None]):
    """Small prompt box that loads the selected graph node into AI context and sends on Enter."""

    BINDINGS = [Binding('escape', 'cancel', 'Cancel')]
    DEFAULT_CSS = """
    LineageAIPromptScreen { align: center middle; background: $background 55%; }
    #lineage-ai-card {
        width: 72; max-width: 92%; height: auto; padding: 1 2;
        border: round $primary; background: $surface;
    }
    #lineage-ai-title { height: 1; text-style: bold; }
    #lineage-ai-context { height: 1; color: $text-muted; margin-bottom: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    #lineage-ai-prompt-input { height: 5; border: round $primary 60%; background: $background; }
    #lineage-ai-hint { height: 1; color: $text-muted; margin-top: 1; }
    #lineage-ai-hint.error { color: $text-error; }
    #lineage-ai-buttons { height: auto; align-horizontal: right; margin-top: 1; }
    #lineage-ai-buttons Button { margin-left: 1; }
    """

    def __init__(self, graph: LineageGraph, key: str) -> None:
        super().__init__()
        self.graph, self.key = graph, key

    def compose(self) -> ComposeResult:
        node = self.graph.node(self.key)
        context = node.path or node.full_name
        with Vertical(id='lineage-ai-card'):
            yield Static(f'AI: New Prompt · {node.display_name}', id='lineage-ai-title', markup=False)
            yield Static(f'Context: {context}', id='lineage-ai-context', markup=False)
            composer = ComposerArea(
                placeholder=f'Ask AI about {node.display_name}…',
                soft_wrap=True, highlight_cursor_line=False, id='lineage-ai-prompt-input',
            )
            composer.border_title = 'Prompt'
            composer.border_subtitle = 'Enter: send · Shift+Enter: newline'
            yield composer
            yield Static('Enter opens the AI assistant with this node in context · Esc cancels',
                         id='lineage-ai-hint', markup=False)
            with Horizontal(id='lineage-ai-buttons'):
                yield Button('Cancel', id='lineage-ai-cancel')
                yield Button('Send', id='lineage-ai-send', variant='primary')

    def on_mount(self) -> None:
        self.query_one('#lineage-ai-prompt-input', ComposerArea).focus()

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:
            self.dismiss(None)

    def _submit(self) -> None:
        text = self.query_one('#lineage-ai-prompt-input', ComposerArea).text.strip()
        if not text:
            hint = self.query_one('#lineage-ai-hint', Static)
            hint.update('Enter a prompt first, or press Esc to cancel.')
            hint.add_class('error')
            return
        self.dismiss(text)

    @on(ComposerArea.Submitted)
    def _composer_submitted(self, event: ComposerArea.Submitted) -> None:
        event.stop()
        self._submit()

    @on(Button.Pressed, '#lineage-ai-send')
    def _send_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self._submit()

    @on(Button.Pressed, '#lineage-ai-cancel')
    def action_cancel(self) -> None:
        self.dismiss(None)


class _TracePicks(QueryActions):
    LIST_ID = 'lineage-trace-picks'
    MENU_TITLE = 'Review · existing picks'


class GraphExecutionScopeScreen(ModalScreen[tuple[str, GraphSelectionScope | None, DbtRun | None] | None]):
    """Configure coherent graph selection and resolve authoritative execution scope via ``dbt ls``."""

    BINDINGS = [Binding('escape', 'cancel', 'Cancel')]
    DEFAULT_CSS = """
    GraphExecutionScopeScreen { align: center middle; background: $background 55%; }
    #scope-card {
        width: 92; max-width: 94%; height: auto; max-height: 92%; padding: 1 2;
        border: round $primary; background: $surface;
    }
    #scope-title { height: 1; text-style: bold; }
    #scope-summary { height: auto; color: $text-muted; margin-bottom: 1; }
    #scope-row-top, #scope-row-flags { height: auto; margin-bottom: 1; }
    #scope-row-top Select { width: 1fr; margin-right: 1; }
    #scope-row-flags Checkbox { width: auto; margin-right: 1; }
    #scope-preview { height: 12; margin: 1 0; }
    #scope-message { height: auto; color: $text-muted; margin-bottom: 1; }
    #scope-buttons { height: auto; align-horizontal: right; }
    #scope-buttons Button { margin-left: 1; }
    GraphExecutionScopeScreen.narrow #scope-row-top,
    GraphExecutionScopeScreen.narrow #scope-row-flags,
    GraphExecutionScopeScreen.narrow #scope-buttons { layout: vertical; }
    GraphExecutionScopeScreen.narrow #scope-buttons Button { width: 100%; min-width: 0; margin: 0; }
    GraphExecutionScopeScreen.narrow #scope-card { padding: 0 1; }
    GraphExecutionScopeScreen.narrow #scope-title { height: auto; }
    """

    def __init__(
        self,
        ide: DataPugApp,
        graph: LineageGraph,
        home: str,
        context: tuple,
        *,
        selected_keys: tuple[str, ...],
        focused_key: str,
        changed_keys: frozenset[str],
        failed_keys: frozenset[str],
        review_note: str = '',
        has_overlay: bool = False,
    ) -> None:
        super().__init__()
        self.ide = ide
        self.graph = graph
        self.home = home
        self._lineage_context = context
        self.selected_keys = selected_keys
        self.focused_key = focused_key
        self.changed_keys = changed_keys
        self.failed_keys = failed_keys
        self.review_note = review_note
        self._runtime = ide.session.dbt_runtime_path
        self._selection_revision = ide.lineage.canvas.selection_revision
        self._hidden = len(set(selected_keys) - ide.lineage.canvas.visible_keys)
        self._review = ide.lineage.canvas.review if review_note else None
        self._has_overlay = has_overlay
        self._resolved: tuple[GraphSelectionSpec, GraphSelectionScope, DbtRun] | None = None
        self._input_revision = 0
        self._resolving = False

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 96, 'narrow')

    def compose(self) -> ComposeResult:
        with VerticalScroll(id='scope-card'):
            yield Static('Graph Execution Scope · Authoritative dbt ls Resolution', id='scope-title', markup=False)
            if self.selected_keys:
                names = ', '.join(self.graph.node(k).display_name for k in self.selected_keys[:8])
                if len(self.selected_keys) > 8:
                    names += f' (+{len(self.selected_keys) - 8} more)'
                sel_text = f'Selected ({len(self.selected_keys)} · {self._hidden} hidden): {names}'
            elif self.focused_key and (self.focused_key in self.graph.nodes or self.focused_key in self.graph.test_nodes):
                sel_text = f'Focused node: {self.graph.node(self.focused_key).display_name} · no manual picks'
            else:
                sel_text = 'No nodes multi-selected; choose Changed/Failed filters or a named selector below.'
            if self.review_note:
                sel_text = self.review_note + '\n' + sel_text
            yield Static(sel_text, id='scope-summary', markup=False)
            with Horizontal(id='scope-row-top'):
                yield Select(
                    [('build', 'build'), ('run', 'run'), ('test', 'test'), ('seed', 'seed'), ('snapshot', 'snapshot')],
                    value='build', allow_blank=False, id='scope-verb',
                )
                sel_opts: list[tuple[str, str]] = [('Named selector: (none)', '')]
                sel_opts.append(('Load selectors.yml…', ':load'))
                yield Select(sel_opts, value='', allow_blank=False, id='scope-named-selector')
                yield Select(
                    [
                        ('Indirect tests: default', ''),
                        ('eager', 'eager'),
                        ('cautious', 'cautious'),
                        ('buildable', 'buildable'),
                        ('empty (no indirect tests)', 'empty'),
                    ],
                    value='', allow_blank=False, id='scope-indirect',
                )
            with Horizontal(id='scope-row-flags'):
                yield Checkbox(f'Changed ({len(self.changed_keys)})', value=False, id='scope-changed')
                yield Checkbox(f'Failed ({len(self.failed_keys)})', value=False, id='scope-failed')
                yield Checkbox('+ Upstream', value=False, id='scope-up')
                yield Checkbox('Downstream +', value=False, id='scope-down')
            yield Input(placeholder='Exclude (--exclude): space-separated model names, path:..., or tag:...', id='scope-exclude')
            yield DraftTextArea(
                'Resolve via dbt ls uses saved project files, not unsaved drafts. It does not build models.\n'
                'For a wider model review, enable Downstream +. A named selector overrides picks.\n',
                read_only=True, soft_wrap=True, id='scope-preview',
            )
            yield Static('No dbt command has been run yet.', id='scope-message', markup=False)
            with Horizontal(id='scope-buttons'):
                yield Button('Resolve via dbt ls', id='scope-resolve', variant='primary', compact=True)
                yield Button('Highlight on Graph', id='scope-highlight', disabled=True, compact=True)
                yield Button('Run Selection', id='scope-run', variant='success', disabled=True, compact=True)
                if self._has_overlay:
                    yield Button('Clear Overlay', id='scope-clear', compact=True)
                yield Button('Close', id='scope-close', compact=True)

    def _build_spec(self) -> tuple[Literal['run', 'test', 'build', 'seed', 'snapshot'], GraphSelectionSpec]:
        verb = cast(Literal['run', 'test', 'build', 'seed', 'snapshot'],
                    str(self.query_one('#scope-verb', Select).value or 'build'))
        named = str(self.query_one('#scope-named-selector', Select).value or '')
        indirect_raw = str(self.query_one('#scope-indirect', Select).value or '')
        inc_changed = self.query_one('#scope-changed', Checkbox).value
        inc_failed = self.query_one('#scope-failed', Checkbox).value
        up = self.query_one('#scope-up', Checkbox).value
        down = self.query_one('#scope-down', Checkbox).value
        exclude_raw = self.query_one('#scope-exclude', Input).value.strip()
        excludes = tuple(exclude_raw.split()) if exclude_raw else ()
        keys = self.selected_keys
        if not keys and not inc_changed and not inc_failed and not named and self.focused_key:
            keys = (self.focused_key,)
        spec = GraphSelectionSpec(
            selected_keys=keys,
            named_selector=named,
            include_changed=inc_changed,
            include_failed=inc_failed,
            exclude_selectors=excludes,
            upstream=up,
            downstream=down,
            indirect_selection=indirect_raw or None,
        )
        return verb, spec

    def inputs_current(self, spec: GraphSelectionSpec) -> bool:
        workspace = self.ide.lineage
        if (not workspace.visible or workspace.graph is not self.graph or not workspace.current
                or workspace.context() != self._lineage_context or graph_project_error(self.ide, self.home)
                or self.ide.session.dbt_runtime_path != self._runtime):
            return False
        canvas = workspace.canvas
        if (canvas.graph is not self.graph or canvas.selection_revision != self._selection_revision
                or (self._review is not None and self._review is not canvas.review)
                or canvas.multi_selected != set(self.selected_keys)
                or (not self.selected_keys and self.focused_key != canvas.focused_key)):
            return False
        if spec.include_changed or spec.include_failed:
            changed, failed = workspace._changed_and_failed_keys()
            if (spec.include_changed and changed != self.changed_keys) or (spec.include_failed and failed != self.failed_keys):
                return False
        return True

    def _invalidate_resolved(self) -> None:
        self._resolved = None
        if self.is_mounted:
            self.query_one('#scope-highlight', Button).disabled = True
            self.query_one('#scope-run', Button).disabled = True

    @on(Select.Changed)
    @on(Checkbox.Changed)
    @on(Input.Changed, '#scope-exclude')
    def _inputs_changed(self) -> None:
        self._input_revision += 1
        if self._resolved or self._resolving:
            self.query_one('#scope-preview', DraftTextArea).load_text('')
            self.query_one('#scope-message', Static).update('Scope changed. Resolve again before running.')
        self._invalidate_resolved()
        selector = self.query_one('#scope-named-selector', Select)
        if selector.value == ':load':
            selector.value = ''
            if not self.inputs_current(self._build_spec()[1]):
                self.query_one('#scope-message', Static).update('Graph changed. Reopen Scope.')
                return
            try:
                names = dbt_named_selectors(DbtFiles(self.home))
            except (DbtError, OSError) as error:
                self.query_one('#scope-message', Static).update(str(error))
                return
            options = [('Named selector: (none)', '')]
            options.extend((f'selector: {name}', name) for name in names)
            selector.set_options(options)
            self.query_one('#scope-message', Static).update('Choose a named selector.' if names else 'No named selectors found.')

    @on(Button.Pressed, '#scope-resolve')
    @on(Input.Submitted, '#scope-exclude')
    def _resolve_pressed(self) -> None:
        if self._resolving:
            return
        self._invalidate_resolved()
        self.query_one('#scope-preview', DraftTextArea).load_text('')
        self._resolving = True
        self.query_one('#scope-resolve', Button).disabled = True
        self.query_one('#scope-message', Static).update('Running authoritative dbt ls to resolve execution scope…')
        self.run_worker(self._run_resolve(self._input_revision), group='lineage-scope-ls',
                        exclusive=True, exit_on_error=False)

    async def _run_resolve(self, revision: int) -> None:
        try:
            if revision != self._input_revision:
                return
            verb, spec = self._build_spec()
            if not self.inputs_current(spec) or spec.named_selector == ':load':
                raise DbtError('The workspace, graph or picks changed. Reopen Graph Execution Scope.')
            if self._has_overlay:
                self.ide.lineage.canvas.set_execution_scope(None)
                self.query_one('#scope-clear').display = False
                self._has_overlay = False
            settings = self.ide.session.dbt_target_settings(self.home)
            runtime = self.ide.session.dbt_runtime_path
            scope, run = await resolve_execution_scope_via_dbt_ls(
                self.home, settings, spec, self.graph,
                verb=verb, runtime_path=runtime, bind_login=self.ide.session.with_dbt_password,
                changed_keys=self.changed_keys, failed_keys=self.failed_keys,
            )
            if not self.inputs_current(spec):
                raise DbtError('Graph or picks changed during dbt ls. Reopen Scope and resolve again.')
            if revision != self._input_revision or (verb, spec) != self._build_spec():
                raise DbtError('Scope changed during dbt ls. Resolve again before running.')
            self._resolved = (spec, scope, run)
            indirect_ids = set(scope.indirect_test_ids)
            direct_ids = [uid for uid in scope.selected_unique_ids if uid not in indirect_ids]
            target = run.target.destination if run.target else 'Not resolved'
            lines = [f'Target: {target}', f'Command: {run.selection_command()}']
            if scope.warnings:
                lines.append('')
                lines.append('Notes:')
                lines.extend(f'  ! {w}' for w in scope.warnings)
            lines.append('')
            lines.append(f'Selected ({len(direct_ids)} direct / {scope.total_selected} total):')
            lines.extend(f'  + {uid}' for uid in direct_ids[:80])
            if len(direct_ids) > 80:
                lines.append(f'  … (+{len(direct_ids) - 80} more)')
            if scope.indirect_test_ids:
                lines.append('')
                lines.append(f'Indirectly Selected Tests ({len(scope.indirect_test_ids)}):')
                lines.extend(f'  ~ {uid}' for uid in scope.indirect_test_ids[:80])
                if len(scope.indirect_test_ids) > 80:
                    lines.append(f'  … (+{len(scope.indirect_test_ids) - 80} more)')
            if scope.excluded_unique_ids:
                lines.append('')
                lines.append(f'Excluded by --exclude ({len(scope.excluded_unique_ids)}):')
                lines.extend(f'  - {uid}' for uid in scope.excluded_unique_ids[:80])
                if len(scope.excluded_unique_ids) > 80:
                    lines.append(f'  … (+{len(scope.excluded_unique_ids) - 80} more)')
            self.query_one('#scope-preview', DraftTextArea).load_text('\n'.join(lines) + '\n')
            self.query_one('#scope-message', Static).update(
                f'Resolved via dbt ls: {scope.total_selected} selected'
                + (f', {len(scope.excluded_unique_ids)} excluded' if scope.excluded_unique_ids else '')
                + (f', {len(scope.indirect_test_ids)} indirect tests' if scope.indirect_test_ids else '')
                + '.'
            )
            self.query_one('#scope-highlight', Button).disabled = False
            self.query_one('#scope-run', Button).disabled = scope.total_selected == 0
        except (DbtError, OSError) as exc:
            self._resolved = None
            if self.is_mounted:
                self.query_one('#scope-message', Static).update(str(exc))
        finally:
            self._resolving = False
            if self.is_mounted:
                self.query_one('#scope-resolve', Button).disabled = False

    async def _finish_scope(self, action: str) -> None:
        if self._resolved is None:
            return
        spec, scope, run = self._resolved
        # Input messages may still be queued when the button is pressed.
        if self._build_spec() != (scope.verb, spec):
            self._inputs_changed()
            return
        if not self.inputs_current(spec):
            self._inputs_changed()
            self.query_one('#scope-message', Static).update('Graph or picks changed. Reopen Scope and resolve again.')
            return
        # Disk edits outside the app need not have caused a graph publication.
        try:
            await asyncio.to_thread(_check_execution_project, run)
        except (DbtError, OSError) as error:
            self._inputs_changed()
            self.query_one('#scope-message', Static).update(f'{error} Resolve again.')
            return
        if not self.inputs_current(spec) or self._build_spec() != (scope.verb, spec):
            self._inputs_changed()
            return
        self.dismiss((action, scope, run))

    @on(Button.Pressed, '#scope-highlight')
    async def _highlight(self) -> None:
        await self._finish_scope('highlight')

    @on(Button.Pressed, '#scope-run')
    async def _run(self) -> None:
        await self._finish_scope('run')

    @on(Button.Pressed, '#scope-clear')
    def _clear(self) -> None:
        self.dismiss(('clear', None, None))

    @on(Button.Pressed, '#scope-close')
    def action_cancel(self) -> None:
        if not self._resolving:
            self.dismiss(None)


class LineageEvidenceScreen(ModalScreen[None]):
    """Per-node and per-edge provenance inspector ('Explain this dependency / gap')."""

    BINDINGS = [Binding('escape', 'cancel', 'Close')]
    DEFAULT_CSS = """
    LineageEvidenceScreen { align: center middle; background: $background 55%; }
    #evidence-card {
        width: 90; max-width: 94%; height: auto; max-height: 88%; padding: 1 2;
        border: round $primary; background: $surface;
    }
    #evidence-title { height: 1; text-style: bold; margin-bottom: 1; }
    #evidence-body { height: 18; margin-bottom: 1; }
    #evidence-buttons { height: auto; align-horizontal: right; }
    """

    def __init__(self, graph: LineageGraph, key: str) -> None:
        super().__init__()
        self.graph, self.key = graph, key

    def compose(self) -> ComposeResult:
        node = self.graph.node(self.key)
        sections = [self.graph.explain_node(self.key)]
        incoming = self.graph.upstream.get(self.key, ())
        if incoming:
            sections.append('')
            sections.append(f'Incoming Dependencies ({len(incoming)}):')
            for src in incoming[:24]:
                sections.append(self.graph.explain_edge(src, self.key))
        outgoing = self.graph.downstream.get(self.key, ())
        if outgoing:
            sections.append('')
            sections.append(f'Outgoing Dependents ({len(outgoing)}):')
            for dst in outgoing[:24]:
                sections.append(self.graph.explain_edge(self.key, dst))
        with Vertical(id='evidence-card'):
            yield Static(f'Lineage Evidence & Gaps · {node.display_name}', id='evidence-title', markup=False)
            yield DraftTextArea('\n'.join(sections) + '\n', read_only=True, soft_wrap=True, id='evidence-body')
            with Horizontal(id='evidence-buttons'):
                yield Button('Close', id='evidence-close', variant='primary', compact=True)

    def on_mount(self) -> None:
        self.query_one('#evidence-body', DraftTextArea).focus()

    @on(Button.Pressed, '#evidence-close')
    def action_cancel(self) -> None:
        self.dismiss(None)


class LineageWorkspace:
    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self.graph: LineageGraph | None = None
        self.trace: ColumnTrace | None = None
        self.selected: tuple[str, str] | None = None
        self._pending_trace: tuple[_Site, str] | None = None
        self.root = ''
        self.requested_focus = ''
        self.is_open = self.visible = self.split = self.graph_edit = False
        self.graph_edit_key = ''
        self.graph_show_key = ''
        self.impact_report: LineageImpactReport | None = None
        self._context: tuple | None = None

    @property
    def editor_visible(self) -> bool:
        return self.split or self.graph_edit

    def context(self) -> tuple | None:
        ide = self.ide
        if not ide.session.dbt_enabled or ide.function_mode or ide._workspace_key != ide.session.source_key():
            return None
        home = ide._dbt_home
        return (ide._workspace_key, id(ide.session.source), home, ide.session.dbt_target_settings(home),
                ide.session.dialect, ide.session.dbt_project_dir)

    def project_action_allowed(self) -> bool:
        if reason := graph_project_error(self.ide, self.ide._dbt_home):
            self.ide._set_status(reason)
            return False
        return self._context == self.context() and self._context is not None

    @property
    def current(self) -> bool:
        authoring = self.ide.dbt_authoring
        if (self.graph is None or self._context is None or self._context != self.context()
                or self.graph is not authoring._feedback.graph):
            return False
        published, current = authoring._published, authoring._site()
        # A focus-only neighborhood request does not invalidate cached navigation.
        # Document, source, metadata and settings changes still revoke every action.
        return (published is not None and current is not None and
                (current == published or replace(current, graph_focus=published.graph_focus) == published))

    def _base_screen(self):
        stack = self.ide.screen_stack
        return stack[0] if stack else self.ide.screen

    @property
    def canvas(self) -> LineageCanvas:
        return self._base_screen().query_one(LineageCanvas)

    @property
    def code_popup(self) -> LineageCodePopup:
        return self._base_screen().query_one(LineageCodePopup)

    @property
    def diff_popup(self) -> LineageDiffPopup:
        return self._base_screen().query_one(LineageDiffPopup)

    def set_impact_report(self, report: LineageImpactReport | None) -> None:
        self.impact_report = report
        if not self.ide.is_mounted or not self.ide._workspace_ready or self.ide._closing:
            return
        try:
            self.canvas.set_impact_report(report)
            self.sync_pending_files()
            if report is None and self.diff_popup.display:
                self.diff_popup.close_popup()
        except Exception:
            pass

    def set_model_badges(self, badges: WorkspaceModelBadges) -> None:
        if not self.ide.is_mounted or not self.ide._workspace_ready or self.ide._closing:
            return
        try:
            self.canvas.set_model_badges(badges)
        except Exception:
            pass

    def reset(self) -> None:
        self.graph = None
        self.trace = None
        self.selected = None
        self.root = ''
        self.deactivate(close=True)
        self.impact_report = None
        self.canvas.set_impact_report(None)
        self.canvas.clear()
        if self.ide.is_mounted:
            self.code_popup.close_popup()
            self.diff_popup.close_popup()
            self._clear_floating_styles(self.ide.query_one('#editor-window'))

    @staticmethod
    def _clear_floating_styles(widget: Widget) -> None:
        widget.styles.width = None
        widget.styles.height = None
        widget.styles.offset = (0, 0)
        setattr(widget, '_floating_positioned', False)

    def _place_floating(self, widget: Widget, *, width_ratio: float = 0.72, height_ratio: float = 0.78,
                        reset: bool = False) -> None:
        container = self.ide.query_one('#dbt-compile-split')
        avail_w = container.content_size.width or container.size.width or max(40, self.ide.size.width - 36)
        avail_h = container.content_size.height or container.size.height or max(14, self.ide.size.height - 8)
        width = max(24, min(avail_w - 2 if avail_w > 26 else avail_w, max(48, round(avail_w * width_ratio)), 112))
        height = max(10, min(avail_h - 2 if avail_h > 12 else avail_h, max(12, round(avail_h * height_ratio))))
        widget.styles.width = width
        widget.styles.height = height
        if reset or not getattr(widget, '_floating_positioned', False):
            x = max(0, (avail_w - width) // 2)
            # Keep the Lineage toolbar visible above the floating window when room allows.
            y = min(max(0, avail_h - height), max(4, (avail_h - height) // 2))
            widget.styles.offset = (x, y)
            setattr(widget, '_floating_positioned', True)
        else:
            offset = widget.styles.offset
            cur_x = int(offset.x.value) if offset else 0
            cur_y = int(offset.y.value) if offset else 0
            widget.styles.offset = (max(0, min(cur_x, max(0, avail_w - width))),
                                    max(0, min(cur_y, max(0, avail_h - height))))

    def reposition_overlays(self) -> None:
        if not self.ide.is_mounted or not self.visible or self.ide.function_mode:
            return
        if self.graph_edit:
            self._place_floating(self.ide.query_one('#editor-window'), reset=False)
        if self.code_popup.display:
            self._place_floating(self.code_popup, width_ratio=0.66, height_ratio=0.72, reset=False)
        if self.diff_popup.display:
            self._place_floating(self.diff_popup, width_ratio=0.76, height_ratio=0.80, reset=False)

    def sync(self) -> None:
        context = self.context()
        if context != self._context:
            self._context = context
            self.reset()
        in_graph_edit = self.visible and self.graph_edit and not self.ide.function_mode
        self.canvas.display = self.visible and not self.ide.function_mode
        self.sync_pending_files()
        split = self.ide.query_one('#dbt-compile-split')
        split.set_class(self.visible and not self.editor_visible, 'lineage-full')
        window = self.ide.query_one('#editor-window')
        was_floating = window.has_class('in-graph')
        window.set_class(in_graph_edit, 'in-graph')
        self.ide.query_one('#lineage-editor-header').display = in_graph_edit
        if in_graph_edit:
            self._place_floating(window, reset=not was_floating)
        elif was_floating:
            self._clear_floating_styles(window)
        if not self.visible or self.ide.function_mode:
            if self.code_popup.display:
                self.code_popup.close_popup()
                self.graph_show_key = ''
            if self.diff_popup.display:
                self.diff_popup.close_popup()
        tab = self.ide.query_one('#lineage-tab')
        tab.display = self.is_open and not self.ide.function_mode
        tab.set_class(self.visible, 'active-lineage-tab')
        self.ide.query_one('#active-page-tab').set_class(self.visible and not self.split, 'inactive-document-tab')

    def dirty_paths(self, home: str) -> frozenset[str]:
        """Reuse the existing Git snapshot and draft baselines; no file or Git I/O."""
        ide = self.ide
        dirty = {link['path'] for _, link, draft in ide._dbt_page_drafts(home) if draft.dirty}
        badge = ide.git_badge
        status = badge._snapshot[0] if badge._target == (home, ide._workspace_key) else None
        if status is not None:
            project = Path(home)
            for change in status.changes:
                path = Path(status.root) / change.path
                if path.is_relative_to(project):
                    dirty.add(path.relative_to(project).as_posix())
        return frozenset(dirty)

    def _display_graph(self, graph: LineageGraph, focus: str) -> None:
        canvas = self.canvas
        if canvas.position_store is None:
            canvas.load_positions(LineagePositions(self.ide.session.storage_path.parent,
                                                   self.ide._workspace_key, self.ide._dbt_home))
        canvas.set_graph(graph, focus=focus)
        canvas.set_model_badges(self.ide.model_badges)
        if self.selected and (not canvas.review or canvas.review.origin != self.selected):
            canvas.show_trace(*self.selected, notify=False)

    def publish(self, site: _Site, graph: LineageGraph | None) -> None:
        self.sync()
        self.graph = graph
        if graph is None:
            self.selected = None
            self.trace = None
            self.canvas.clear()
            if self._pending_trace:
                self._pending_trace = None
                self.ide._set_status('Cannot trace this column · project index unavailable.')
            return
        if self.root not in graph.nodes:
            self.root = next(iter(graph.roots), '')
        if self.selected:
            key, column = self.selected
            if key in graph.nodes and any(c.name == column for c in graph.nodes[key].columns):
                self.trace = graph.trace(key, column)
            else:
                self.selected = None
                self.trace = None
        if self.is_open:
            focus = self.canvas.focused_key or self.requested_focus or self.root
            self._display_graph(graph, focus)
            self._finish_column_trace(site)
            self.ide.diff_controller.request_lineage_impact(immediate=True)

    def open_column_trace(self, column: str) -> None:
        """Open Lineage for a SQL output name (without quotes), or '' if uncertain."""
        self.open_graph(trace_column=column)

    def _finish_column_trace(self, site: _Site) -> None:
        pending, self._pending_trace = self._pending_trace, None
        if not pending or not self.visible or not self.graph:
            return
        requested, column = pending
        # Never replay a delayed SQL command on a different page or draft. A
        # refresh of badges, cached schema snapshot, or the bounded neighborhood doesn't change the SQL.
        if (replace(requested, dirty_paths=site.dirty_paths, graph_focus=site.graph_focus,
                    schema_id=site.schema_id) != site or not self.current):
            self.ide._set_status('Draft changed · choose the output column again.')
            return
        graph = self.graph
        roots = [k for k in graph.roots if graph.node(k).kind == 'model' and graph.node(k).path == site.path]
        if not site.linked or site.native or len(roots) != 1:
            self.ide._set_status('Trace requires one indexed dbt model · open its authored SQL.')
            return
        key = roots[0]
        self.root = key
        # Graph ports may come from declarations or downstream references.
        # Require a unique projected output as well, not just a matching port.
        matches = [field.column.name for field in self.ide.dbt_authoring._feedback.analysis.columns
                   if column and field.column.name.casefold() == column.casefold()]
        if len(matches) != 1 or not any(c.name == matches[0] for c in graph.node(key).columns):
            self.canvas.focus_node(key, notify=False)
            self.ide._set_status('No unique indexed output here · choose a column in Lineage to trace.')
            return
        self.canvas.show_trace(key, matches[0], notify=False)
        self.selected = key, matches[0]
        self.trace = self.canvas.trace
        self.ide.query_one(DbtLineage).highlight_trace()
        self.ide.call_after_refresh(self.canvas.view.center_node, key)

    def open_graph(self, key: str = '', *, trace_column: str | None = None) -> None:
        ide = self.ide
        if ide._closing or ide._modal_open() or self.context() is None or not ide._finish_yaml_edit():
            return
        self.sync()
        self._pending_trace = None
        if trace_column is not None:
            # The active file, not the last graph cursor, seeds this analysis.
            self.requested_focus = ''
            self.selected = self.trace = None
            self.ide.query_one(DbtLineage).highlight_trace()
            if self.canvas.trace:
                self.canvas.clear_trace(notify=False, center=False)
        elif key:
            self.root = key
            self.requested_focus = key
        elif not self.root and self.graph and self.graph.roots:
            self.root = self.requested_focus = self.graph.roots[0]
        self.is_open = self.visible = True
        self.split = self.graph_edit = False
        self.graph_edit_key = ''
        self.code_popup.close_popup()
        self.diff_popup.close_popup()
        self.graph_show_key = ''
        ide.palette.close()
        ide.workspace_layout.show_editor()
        ide._sync_layout()
        if self.graph:
            self._display_graph(self.graph, key or self.canvas.focused_key or self.root)
        ide.call_after_refresh(self._focus_graph, self._context)
        ide.dbt_authoring.request()
        if trace_column is not None and (site := ide.dbt_authoring._requested) is not None:
            self._pending_trace = site, trace_column
            if self.current:
                self._finish_column_trace(site)
            elif site == ide.dbt_authoring._published and self.graph is None:
                self._pending_trace = None
                ide._set_status('Cannot trace this column · project index unavailable.')
        ide.diff_controller.request_lineage_impact(immediate=True)

    def _focus_graph(self, context: tuple | None) -> None:
        # Check the current tab, not is_on_screen (the previous frame during a layout pass).
        ide = self.ide
        if (self.visible and not self.editor_visible and not ide._closing and not ide._modal_open()
                and context == self._context == self.context() and not self.code_popup.display
                and not self.diff_popup.display):
            ide.screen.set_focus(self.canvas.view)

    def deactivate(self, *, close: bool = False) -> None:
        """Leave the graph for a document. The next frame sync removes its overlays."""
        self._pending_trace = None
        self.visible = self.split = self.graph_edit = False
        self.graph_edit_key = self.graph_show_key = ''
        if close:
            self.is_open = False
            self.requested_focus = ''

    def show_sql(self) -> None:
        if self.visible:
            self.deactivate()
            self.ide._sync_layout()

    def close(self) -> None:
        self.deactivate(close=True)
        self.ide._sync_layout()
        self.ide._focus_editor()

    def close_graph_editor(self) -> None:
        if not self.graph_edit:
            return
        if not self.ide._finish_yaml_edit():
            return
        self.ide.palette.close()
        from .editor_tools import FindBar
        self.ide.query_one(FindBar).close(restore_focus=False)
        self.graph_edit = False
        self.graph_edit_key = ''
        self.ide._sync_layout()
        self.canvas.focus_view()

    def popout_graph_editor(self) -> None:
        if not self.graph_edit:
            return
        self.show_sql()
        self.ide._focus_editor()

    def close_show(self) -> None:
        if self.code_popup.display:
            self.code_popup.close_popup()
            self.graph_show_key = ''
            if self.visible:
                self.canvas.focus_view()

    def close_diff_popup(self) -> None:
        if self.diff_popup.display:
            self.diff_popup.close_popup()
            if self.visible:
                if self.code_popup.display:
                    self.code_popup.viewer.focus()
                else:
                    self.canvas.focus_view()

    def sync_pending_files(self) -> None:
        if not self.visible:
            return
        patches = self.ide.pending_edits.lineage_patches()
        self.canvas.set_pending_files(patches)
        popup = self.code_popup
        review = popup.apply_button.patch
        if isinstance(review, LinePatch):
            if patches.get(popup.path) is not review:
                popup.show_review(None)
        elif review is not None and review != self.ai_file_diff(popup.node_key):
            popup.show_review(None)

    def apply_pending_file(self, request: LineageCanvas.ApplyRequested) -> None:
        ide, files, key = self.ide, request.files, request.key

        def apply(path: str, entry: EntryKey | None) -> None:
            if path not in files:
                return
            review = files[path]
            if isinstance(review, FileDiff):
                if self.can_apply_direct(key, path, review, entry):
                    ide.diff_controller.handle_bar_action('accept-file', reviewed=review, entry=entry)
                return
            chat = ide.ai_panel.chat
            if not chat or chat.file_patches().get(path) is not review:
                return
            prior_status = chat.status_text
            ok = ide.ai_chats.apply(chat, ide.ai_panel, path=path, patch=review, lineage_key=key, entry=entry)
            ide.pending_edits.sync()
            if ok:
                # Publication starts AI Review. A card already approved this entry, not the entire file.
                if entry is not None:
                    mgr = ide.diff_controller.cached_manager()
                    if mgr and mgr.mode == DiffMode.AI_REVIEW and (written := mgr.file_diff(path)):
                        ide.diff_controller.handle_bar_action('accept-file', reviewed=written, entry=entry)
                self.close_show()
                self.canvas.focus_view()
            elif chat.status_text != prior_status:
                ide._set_status(chat.status_text)

        if key:
            apply(next(iter(files)), request.entry)
            return
        if not self._can_apply(key) or not files or files is not self.canvas.apply_ai.patch:
            return
        # New source tables have no cards until publication. Offer the same isolation here.
        options: list[Option] = []
        choices: dict[str, tuple[str, EntryKey | None]] = {}
        for path in files:
            entries = self.canvas.yaml_entries.get(path, ())
            if len(files) == 1 and len(entries) <= 1:
                apply(path, next(iter(entries), None))
                return
            for entry in sorted(entries):
                token = f':entry:{len(choices)}'
                label = '.'.join(filter(None, entry[1:]))
                options.append(Option(Text(f'{entry[0]} {label} · {path}'), id=token))
                choices[token] = (path, entry)
            options.append(Option(Text(f'Apply File · {path}'), id=path))
            choices[path] = (path, None)

        def selected(token: str | None) -> None:
            if token is not None and token in choices and files is self.canvas.apply_ai.patch:
                apply(*choices[token])

        ide.push_screen(QueryActions(options, self.canvas.apply_ai), selected)

    def _can_apply(self, key: str) -> bool:
        ide = self.ide
        if (not self.visible or ide._modal_open() or self.diff_popup.display
                or (key and not self.current) or not self.project_action_allowed()):
            return False
        if ide.session.busy or ide.runs.busy:
            ide._set_status('Wait for the current operation to finish before applying AI edits.')
            return False
        return True

    def can_apply_direct(self, key: str, path: str, review: LinePatch | FileDiff, entry: EntryKey | None) -> bool:
        if not self._can_apply(key):
            return False
        canvas = self.canvas
        if key:
            if (canvas.graph is not self.graph or not canvas.view.is_on_screen or key not in canvas.visible_keys
                    or key not in canvas.effective_expanded or not self.graph):
                return False
            target = canvas.file_review(key, self.graph.node(key).path)
            if not target or target[0] != path or target[1] is not review or target[2] != entry:
                return False
        elif (not canvas.apply_ai.is_on_screen or not canvas.apply_ai.patch
              or canvas.apply_ai.patch.get(path) is not review
              or (entry is not None and entry not in canvas.yaml_entries.get(path, ()))):
            return False
        if self.graph_edit and not self.ide._finish_yaml_edit():
            return False
        current = self._file_for_review(path, key, published=review if isinstance(review, FileDiff) else None)
        if current is None:
            return False
        if current[2] != review:
            self.ide._set_status('AI edits changed. Reopen Show to review this file.')
            return False
        return True

    def can_apply_shown(self, review: LinePatch | FileDiff) -> bool:
        popup = self.code_popup
        return (popup.viewer.is_on_screen and popup.apply_button.is_on_screen
                and popup.apply_button.patch is review and self._can_apply(popup.node_key))

    def accept_shown_file(self, reviewed: FileDiff) -> None:
        if not self.can_apply_shown(reviewed):
            return
        if self.ai_file_diff(self.code_popup.node_key) != reviewed:
            self.ide._set_status('AI edits changed. Reopen Show to review this file.')
            return
        self.ide.diff_controller.handle_bar_action('accept-file', reviewed=reviewed)

    def ai_file_diff(self, key: str) -> FileDiff | None:
        if not self.visible or not self.graph or not self.impact_report:
            return None
        node = self.graph.nodes.get(key) or self.graph.test_nodes.get(key)
        if node and node.path in self.impact_report.ai_yaml_entries:
            # Show is a file preview; its explicitly labelled Apply File also handles shared configuration.
            return self.impact_report.file_diffs.get(node.path)
        return self.impact_report.ai_file_diff(key, node.path) if node else None

    def inspect_node_diff(self, key: str = '') -> None:
        """Only an explicit keyless request may show the project overview."""
        if key and not self.current:
            self.ide._set_status('Lineage changed. Reopen the node after the graph refreshes.')
            return
        report = self.impact_report or self.ide.diff_controller.refresh_lineage_impact()
        if report is None:
            self.ide._set_status('No active Git diff or Branch Compare overlay. Click Compare first.')
            return
        impact = report.impact_for(key) if key else None
        if key:
            graph = self.graph
            assert graph is not None
            node = graph.nodes.get(key) or graph.test_nodes.get(key)
            if node is None:
                self.close_diff_popup()
                self.ide._set_status('This node is no longer in the graph.')
                return
            if impact is None and node.path:
                # A branch-only or deleted resource can have a synthetic key. A
                # shared YAML path alone does not identify a source or test.
                resource = graph.index.resources.get(key)
                name = resource.name if resource else node.display_name
                source = resource.source if resource else ''
                impact = next((item for item in chain(report.node_impacts.values(), report.deleted_nodes)
                               if item.path == node.path and item.kind == node.kind and item.name == name
                               and item.source_name == source), None)
            if node.path and (impact is None or impact.file_diff is None):
                if file_diff := report.file_diffs.get(node.path):
                    # Show this file without attributing a sibling's changes to the card.
                    impact = replace(impact, file_diff=file_diff) if impact else NodeImpact(
                        key, node.display_name, node.kind, node.path, NodeDiffStatus.UNCHANGED, file_diff=file_diff,
                    )
            if impact is None or (impact.status == NodeDiffStatus.UNCHANGED and not (
                impact.file_diff or impact.column_diffs or impact.source_diff or impact.impacted_by
            )):
                self.close_diff_popup()
                self.ide._set_status(f'No changes for {node.display_name} in the active comparison.')
                if self.code_popup.display:
                    self.code_popup.viewer.focus()
                return
        if self.graph_edit:
            if not self.ide._finish_yaml_edit():
                return
            self.graph_edit = False
            self.graph_edit_key = ''
            self.ide._sync_layout()
        popup = self.diff_popup
        tab = 'lineage-diff-tab-code'
        if impact is not None and impact.file_diff is None:
            tab = 'lineage-diff-tab-columns' if impact.column_diffs else 'lineage-diff-tab-impact'
        popup.show_impact(report, impact, focus_tab=tab)
        self._place_floating(popup, width_ratio=0.76, height_ratio=0.80, reset=True)
        popup.focus()
        target_name = impact.name if impact else report.label
        self.ide._set_status(f'Inspecting diff for {target_name} ({report.mode.value})')

    def _match_schema_node(self, dataset: str) -> str:
        """Resolve an Explorer Schema table name to its matching LineageGraph node key."""
        graph = self.graph
        if graph is None:
            return ''
        parts = relation_parts(dataset, dialect=graph.index.dialect) or (dataset,)
        folded_parts = tuple(part.casefold() for part in parts)
        table_name = folded_parts[-1]
        schema_name = folded_parts[-2] if len(folded_parts) >= 2 else ''
        best: tuple[int, str] | None = None
        for node in graph.nodes.values():
            score: int | None = None
            if node.relation:
                node_parts = tuple(p.casefold() for p in (relation_parts(node.relation, dialect=graph.index.dialect) or (node.relation,)))
                if node_parts == folded_parts:
                    score = 0
                elif len(node_parts) >= 2 and len(folded_parts) >= 2 and node_parts[-2:] == folded_parts[-2:]:
                    score = 1
                elif node_parts and node_parts[-1] == table_name and (not schema_name or not node.schema or node.schema.casefold() == schema_name):
                    score = 2
            if score is None:
                resource = graph.index.resources.get(node.key)
                res_schema = (node.schema or (resource.source if resource and resource.kind == 'source' else '')).casefold()
                res_name = ((resource.name if resource else node.display_name) or node.display_name).casefold()
                if schema_name and res_schema == schema_name and res_name == table_name:
                    score = 1
                elif node.display_name.casefold() == table_name or res_name == table_name:
                    score = 2 if (not schema_name or not res_schema or res_schema == schema_name) else 3
                elif node.full_name.casefold() == '.'.join(folded_parts):
                    score = 1
            if score is not None:
                candidate = (score, node.key)
                if best is None or candidate < best:
                    best = candidate
        return best[1] if best is not None else ''

    def _match_catalog_dataset(self, relation: str, dialect: str) -> str:
        datasets = self.ide.session.source.datasets
        if relation in datasets:
            return relation
        target_parts = tuple(p.casefold() for p in (relation_parts(relation, dialect=dialect) or (relation,)))
        for name in datasets:
            parts = tuple(p.casefold() for p in (relation_parts(name, dialect=dialect) or (name,)))
            if parts == target_parts or (len(target_parts) >= 2 and len(parts) >= 2 and parts[-2:] == target_parts[-2:]):
                return name
        return ''

    def focus_schema_target(self, dataset: str, column: str = '') -> bool:
        """Focus or trace a Schema tree table/column inside the open Lineage canvas."""
        if not self.visible or self.graph is None:
            return False
        key = self._match_schema_node(dataset)
        if not key:
            message = f'No lineage node matches {dataset}'
            self.canvas.update_status(message)
            self.ide._set_status(message)
            return False
        node = self.graph.node(key)
        if column:
            matched_col = next((col.name for col in node.columns if col.name.casefold() == column.casefold()), '')
            if matched_col:
                self.canvas.follow_column(key, matched_col)
                self.canvas.focus_view()
                self.ide._set_status(f'Traced {node.display_name}.{matched_col} in Lineage')
                return True
            self.canvas.focus_node(key, center=True)
            self.focus_node(key)
            self.canvas.focus_view()
            message = f'Focused {node.display_name} · column {column} not indexed in lineage'
            self.canvas.update_status(message)
            self.ide._set_status(message)
            return True
        self.canvas.focus_node(key, center=True)
        self.focus_node(key)
        self.ide._set_status(f'Focused {node.display_name} in Lineage')
        return True

    def focus_node(self, key: str) -> None:
        graph = self.graph
        if graph is None or key not in graph.nodes or self._context != self.context():
            return
        # Keep the bounded offline analysis anchored while the cursor explores.
        if self.selected and key != self.selected[0]:
            return
        node = graph.nodes[key]
        if key not in graph.analyzed_keys and node.path.lower().endswith('.sql'):
            self.requested_focus = key
            self.ide.dbt_authoring.request()

    def select_column(self, key: str, column: str, *, jump: bool = False) -> None:
        if not self.current:
            return
        graph = self.graph
        assert graph is not None
        if column and (key not in graph.nodes or not any(c.name == column for c in graph.node(key).columns)):
            return
        self.selected = (key, column) if column else None
        self.trace = graph.trace(key, column) if column else None
        if self.visible and (self.canvas.review.origin if self.canvas.review else None) != self.selected:
            if column:
                self.canvas.show_trace(key, column, notify=False)
            else:
                self.canvas.clear_trace(notify=False)
        self.ide.query_one(DbtLineage).highlight_trace()
        if jump and column:
            node = graph.nodes[key]
            field = next(c for c in node.columns if c.name == column)
            if field.offset is not None and node.path:
                text = graph.index.read(node.path)
                # Navigate the indexed authored location, never a stale converted preview offset.
                row = (field.line or 1) - 1
                start = text.rfind('\n', 0, field.offset) + 1
                site = self.ide.dbt_authoring._published
                assert site is not None
                self.ide.dbt_authoring._open_resource(site, graph.index, node.path, row, field.offset - start)
        self.focus_node(key)

    def open_node(self, key: str, *, split: bool = False) -> None:
        if not self.current:
            return
        graph = self.graph
        assert graph is not None
        if (self.impact_report is not None and self.impact_report.mode == DiffMode.BRANCH_COMPARE
                and not split and self.impact_report.impact_for(key) is not None):
            self.inspect_node_diff(key)
            return
        node = graph.node(key)
        if not node.path:
            if self.visible and node.relation and (dataset := self._match_catalog_dataset(node.relation, graph.index.dialect)):
                if self.ide.reveal_catalog_relation(dataset):
                    self.show_sql()
                    self.ide._set_status(f'Opened catalog table {dataset}')
                    return
            self.ide._set_status('No authored file for this catalog or package resource.')
            return
        if not self.ide.open_dbt_file(self.ide._dbt_home, node.path, row=node.row):
            return
        if split:
            self.is_open = self.visible = self.split = True
            self.ide._sync_layout()
            self.canvas.set_graph(graph, focus=key)

    def edit_node(self, key: str) -> None:
        """Spawn the full query editor floating inside the Lineage graph."""
        if not self.current:
            return
        graph = self.graph
        assert graph is not None
        node = graph.node(key)
        if not node.path:
            self.ide._set_status('No authored file to edit for this catalog or package resource.')
            return
        if not self.ide.open_dbt_file(self.ide._dbt_home, node.path, row=node.row, keep_lineage=True, focus_editor=False):
            return
        self.code_popup.close_popup()
        self.diff_popup.close_popup()
        self.graph_show_key = ''
        self.is_open = self.visible = self.graph_edit = True
        self.split = False
        self.graph_edit_key = key
        title = f'Edit · {node.display_name} · {node.path}'
        heading = self.ide.query_one('#lineage-editor-title', Static)
        heading.update(title)
        heading.tooltip = Content(title)
        self.ide._sync_layout()
        self._place_floating(self.ide.query_one('#editor-window'), reset=True)
        self.ide.focus_raw_editor(keep_lineage=True)
        self.ide.diff_controller.sync_editor()
        self.ide.diff_controller.schedule_draft_refresh(immediate=True)
        self.ide._set_status(f'Editing {node.path} in Lineage')

    def show_node(self, key: str) -> None:
        """Open a read-only code viewer overlay inside the Lineage graph."""
        if not self.current:
            return
        graph = self.graph
        assert graph is not None
        node = graph.node(key)
        if not node.path:
            self.ide._set_status('No authored file to show for this catalog or package resource.')
            return
        self.show_file(node.path, key=key)

    def _file_for_review(
        self, path: str, key: str, *, published: FileDiff | None = None,
    ) -> tuple[str, FileDiff | None, LinePatch | FileDiff | None] | None:
        """Show and direct Apply must agree on the authored baseline and the eligible edit."""
        patch = None if published else self.ide.pending_edits.lineage_patches().get(path)
        if not key and not patch:
            return None
        home = self.ide._dbt_home
        mgr = self.ide.diff_controller.active_manager()
        fdiff = mgr.file_diff(path) if mgr is not None else None
        review: LinePatch | FileDiff | None = patch
        if (patch is None and fdiff and mgr and mgr.mode == DiffMode.AI_REVIEW
                and fdiff == (published or self.ai_file_diff(key))):
            review = fdiff
        text: str | None = None
        for _, link, draft in self.ide._dbt_page_drafts(home):
            if link['path'] == path:
                text = draft.authored
                break
        if text is None or isinstance(review, FileDiff):
            try:
                disk = DbtFiles(home).read(path, missing=patch is not None).text
            except (DbtError, OSError) as exc:
                self.ide._set_status(str(exc) if isinstance(exc, DbtError) else f'Cannot read {path}.')
                return None
            if text is None:
                text = disk
            elif text != disk:
                # An authored draft isn't evidence of the changes already on disk.
                review = None
        if patch is not None and patch.before != text:
            review = None
        return text, fdiff, review

    def show_file(self, path: str, *, key: str = '') -> None:
        """Show a node's authored file or a staged file that may not have a card yet."""
        contents = self._file_for_review(path, key)
        if contents is None:
            return
        text, fdiff, review = contents
        graph = self.graph
        if not key and graph and self.current:
            key = next((k for k, n in graph.nodes.items() if n.path == path), '')
        node = graph.node(key) if graph and key else None
        if self.graph_edit:
            if not self.ide._finish_yaml_edit():
                return
            self.graph_edit = False
            self.graph_edit_key = ''
            self.ide._sync_layout()
        self.diff_popup.close_popup()
        self.graph_show_key = key
        popup = self.code_popup
        popup.show_code(key, node.display_name if node else '', path, text, dialect=self.ide.session.dialect,
                        row=node.row if node else 0)
        popup.viewer.set_inline_diff(file_diff_to_inline_changes(fdiff))
        popup.show_review(review)
        self._place_floating(popup, width_ratio=0.66, height_ratio=0.72, reset=True)
        popup.viewer.focus()
        self.ide._set_status(f'Showing {path} (read-only)')

    def ai_prompt(self, key: str) -> None:
        """Open a compact prompt box, load the node into AI context, and launch the assistant on Enter."""
        if not self.current or self.ide._modal_open() or not self.project_action_allowed():
            return
        graph, context = self.graph, self._context
        assert graph is not None

        def submitted(prompt: str | None) -> None:
            if not prompt or self.graph is not graph or self._context != context or not self.current:
                return
            self._launch_ai_prompt(key, prompt)

        self.ide.push_screen(LineageAIPromptScreen(graph, key), submitted)

    def _launch_ai_prompt(self, key: str, prompt: str) -> None:
        graph = self.graph
        assert graph is not None
        node = graph.node(key)
        home = self.ide._dbt_home
        if node.path:
            self.ide.open_dbt_file(home, node.path, row=node.row, keep_lineage=True, focus_editor=False)
            link = self.ide._dbt_file
            if not link or (link['project_dir'], link['path']) != (home, node.path):
                return
        elif node.full_name and node.full_name not in prompt:
            prompt = f'[Context: {node.full_name}]\n{prompt}'
        self.ide.ai_panel.start_new_prompt(prompt)

    def menu(self, key: str, *, anchor: tuple[int, int] | None = None, column: str = '') -> None:
        if not self.current or self.ide._modal_open():
            return
        graph, context = self.graph, self._context
        assert graph is not None
        target = build_graph_action_target(self.ide, self, key)
        if target is None:
            return
        if column:
            if (not self.visible or not self.project_action_allowed() or target.node.kind != 'model'
                    or not target.node.path or key not in self.canvas.effective_expanded
                    or not any(c.name == column for c in target.node.columns)):
                return
            target = replace(target, column=column)
            busy = self.ide.session.busy or ('dbt run in progress' if self.ide.runs.busy else '')
            loading = GraphActionItem('loading', 'Loading tests…', 'please wait')
            items = (GraphActionItem('add-column-test', 'Add Test…', busy, children=(loading,)),)
        else:
            items = available_graph_actions(self.ide, graph, target)
        menu = LineageActions(graph, key, anchor=anchor, items=items, column=column)

        def selected(action: str | None) -> None:
            if action is None and self.visible and self._context == context:
                self.canvas.focus_view()
            elif action and self.graph is graph and self._context == context and self.current:
                if column:
                    if self.visible and (choice := menu.column_tests.get(action)) is not None:
                        dispatch_graph_action(self.ide, self, target, 'add-column-test', choice=choice)
                else:
                    dispatch_graph_action(self.ide, self, target, action)

        self.ide.push_screen(menu, selected)

    def reference(self, key: str) -> str:
        assert self.graph is not None
        resource = self.graph.index.resources.get(key)
        if resource is None:
            raise DbtError('This catalog relation has no dbt ref or source declaration.')
        if resource.kind == 'source':
            return f'source({resource.source!r}, {resource.name!r})'
        args = f'{resource.package!r}, {resource.name!r}' if resource.package != self.graph.index.package else repr(resource.name)
        if resource.version:
            args += f', version={resource.version!r}'
        return f'ref({args})'

    def perform(self, key: str, action: str) -> None:
        if action in {'compare', 'init-git', 'build-selector'} and not self.project_action_allowed():
            return
        if action == 'compare':
            self.ide.diff_controller.open_branch_compare()
            return
        if action == 'init-git':
            self.ide.diff_controller.open_init_git()
            return
        if action == 'build-selector':
            self.ide.diff_controller.open_dbt_build_selector()
            return
        if action == 'inspect-diff':
            self.inspect_node_diff(key)
            return
        if action == 'review-trace':
            self._review_trace(key)
            return
        if action == 'execution-scope':
            self.open_execution_scope()
            return
        if not self.current:
            return
        target = build_graph_action_target(self.ide, self, key)
        if target is None:
            return
        dispatch_graph_action(self.ide, self, target, action)

    def explain_evidence(self, key: str) -> None:
        """Open the per-node/per-edge provenance & gap explanation inspector."""
        if not self.current or self.graph is None or self.ide._modal_open():
            return
        if key not in self.graph.nodes and key not in self.graph.test_nodes:
            return
        self.ide.push_screen(LineageEvidenceScreen(self.graph, key))

    def run_test_node(self, key: str) -> None:
        """Execute a single selected test or unit_test node directly."""
        ide, graph = self.ide, self.graph
        if (not self.current or graph is None or (key not in graph.test_nodes and key not in graph.nodes)
                or not self.project_action_allowed()):
            return
        node = graph.node(key)
        if node.kind not in {'test', 'unit_test'}:
            return
        home, context = ide._dbt_home, self._context
        if node.kind == 'unit_test' and node.path and node.path.lower().endswith(('.yml', '.yaml')):
            from .dbt_unit_tests import review_unit_test_node
            review_unit_test_node(ide, home, node.path, node.row)
            return
        if not ide._dbt_action_allowed('Run test'):
            return
        selector = node_dbt_selector(graph, key)
        if not selector:
            ide._set_status(f'Cannot build a literal dbt selector for test {node.display_name}.')
            return
        related_paths = {node.path} if node.path else set()
        for parent_key in graph.index.upstream.get(key, ()):
            parent_res = graph.index.resources.get(parent_key)
            if parent_res and parent_res.path:
                related_paths.add(parent_res.path)

        def saved() -> bool:
            return (context == self.context() and not any(
                link['path'] in related_paths and draft.dirty
                for _, link, draft in ide._dbt_page_drafts(home)
            ))

        if not saved():
            ide._set_status('Save modified test/model drafts before running this test.')
            return
        settings, runtime = ide.session.dbt_target_settings(home), ide.session.dbt_runtime_path
        ide._launch_dbt(
            lambda values: prepare_dbt_run(
                home, '', '', settings, 'test',
                select=selector, runtime_path=runtime,
                vars_override=values, indirect_selection='empty',
            ),
            label='Test selection',
            file_guard=saved,
        )

    def _changed_and_failed_keys(self) -> tuple[frozenset[str], frozenset[str]]:
        """Collect changed and failed graph keys from cached state only (zero I/O)."""
        graph = self.graph
        if graph is None:
            return frozenset(), frozenset()
        changed: set[str] = set()
        failed: set[str] = set()
        badges = self.ide.model_badges
        for key, node in (*graph.nodes.items(), *graph.test_nodes.items()):
            if node.dirty:
                changed.add(key)
            if self.impact_report is not None:
                imp = self.impact_report.impact_for(key)
                if imp is not None and imp.status in {NodeDiffStatus.ADDED, NodeDiffStatus.MODIFIED}:
                    changed.add(key)
            nb = badges.for_node(key, node_path=node.path, kind=node.kind, name=node.display_name)
            if nb.git_status in {'added', 'modified', 'renamed'} or nb.branch_status in {'added', 'modified', 'renamed'}:
                changed.add(key)
            if nb.failed:
                failed.add(key)
        return frozenset(changed), frozenset(failed)

    def _review_trace(self, key: str) -> None:
        canvas, graph = self.canvas, self.graph
        review, canvas.requested_review = canvas.requested_review, None
        if (not self.visible or not self.current or not graph or graph is not canvas.graph or self.ide._modal_open()
                or not review or review is not canvas.review or review.origin[0] != key or review.origin != self.selected
                or not self.project_action_allowed()):
            return
        existing = frozenset(canvas.multi_selected)
        revision = canvas.selection_revision
        proposed = review.models
        merged = proposed | existing
        visible = canvas.visible_keys
        proposed_visible = canvas.review_visible_keys

        def choose(choice: str | None) -> None:
            if not self.visible:
                return
            canvas.focus_view()
            if choice not in ('merge', 'replace'):
                return
            if (self.graph is not graph or canvas.graph is not graph or not self.current or not self.project_action_allowed()
                    or canvas.review is not review or self.selected != review.origin or canvas.selection_revision != revision
                    or canvas.multi_selected != existing or (canvas.visible_keys ^ visible) & existing
                    or (canvas.review_visible_keys ^ proposed_visible) & merged):
                self.ide._set_status('Trace or picks changed. Review the models again.')
                return
            canvas.set_picks(merged if choice == 'merge' else proposed)
            note = f'Trace · {port_label(graph, *review.origin)} · {review.evidence}'
            if choice == 'merge' and (additional := len(existing - proposed)):
                note += f' · {additional} additional manual {"pick" if additional == 1 else "picks"}'
            self.open_execution_scope(review_note=note)

        if not existing:
            choose('replace')
            return

        def count(keys: frozenset[str], shown: frozenset[str] = proposed_visible) -> str:
            return f'{len(keys)} · {len(keys - shown)} hidden'

        choices = [Option(f'Keep picks ({count(existing, visible)}) · back', id='keep'),
                   Option(f'Merge → Scope ({count(merged)})', id='merge'),
                   Option(f'Replace → Scope ({count(proposed)})', id='replace')]
        self.ide.push_screen(_TracePicks(choices, canvas.query_one('#lineage-review', Button)), choose)

    def open_execution_scope(self, *, review_note: str = '') -> None:
        """Open the coherent graph selection & authoritative dbt ls resolution dialog."""
        if not self.current or self.ide._modal_open() or self.graph is None or not self.project_action_allowed():
            return
        ide, graph, context = self.ide, self.graph, self._context
        assert context is not None
        home = ide._dbt_home
        if not self.visible or self.canvas.graph is not graph:
            return
        changed_keys, failed_keys = self._changed_and_failed_keys()
        selected_keys = tuple(sorted(self.canvas.multi_selected))

        def finished(result: tuple[str, GraphSelectionScope | None, DbtRun | None] | None) -> None:
            if not result or self.graph is not graph or self._context != context or not self.current or not self.visible:
                return
            action, scope, run = result
            if action == 'clear':
                self.canvas.set_execution_scope(None)
                ide._set_status('Cleared graph execution scope overlay.')
                return
            if not screen._resolved or not screen.inputs_current(screen._resolved[0]):
                ide._set_status('Selection changed. Reopen Scope and resolve again.')
                return
            if scope is not None:
                self.canvas.set_execution_scope(scope)
                ide._set_status(
                    f'dbt ls ({scope.verb}): {scope.total_selected} selected'
                    + (f', {len(scope.excluded_unique_ids)} excluded' if scope.excluded_unique_ids else '')
                    + (f', {len(scope.indirect_test_ids)} indirect tests' if scope.indirect_test_ids else '')
                )
            if action == 'run' and scope is not None and run is not None:
                selected_paths = {graph.node(k).path for k in scope.selected_keys if graph.node(k).path}

                def saved() -> bool:
                    return (context == self.context() and not any(
                        link['path'] in selected_paths and draft.dirty
                        for _, link, draft in ide._dbt_page_drafts(home)
                    ))

                if not saved():
                    ide._set_status(f'Save modified drafts in the selected scope before running dbt {scope.verb}.')
                    return
                verb_label = f'{scope.verb.title()} selection'
                ide._launch_dbt(
                    lambda values: replace(run, vars_override=values) if values else run,
                    label=verb_label,
                    file_guard=saved,
                    expected=run,
                )

        screen = GraphExecutionScopeScreen(
            ide, graph, home, context,
            selected_keys=selected_keys,
            focused_key=self.canvas.focused_key,
            changed_keys=changed_keys,
            failed_keys=failed_keys,
            review_note=review_note,
            has_overlay=self.canvas.execution_scope is not None,
        )
        ide.push_screen(screen, finished)

    def preview(self, key: str) -> None:
        ide, graph = self.ide, self.graph
        if (not self.current or not self.project_action_allowed() or ide._navigation_busy('Open table query')
                or not ide._finish_yaml_edit()):
            return
        assert graph is not None
        node = graph.node(key)
        if node.kind not in {'source', 'model', 'seed', 'snapshot'}:
            return
        try:
            parts = relation_parts(node.relation, dialect=graph.index.dialect) if node.relation else None
            if parts:
                sql = 'SELECT * FROM ' + '.'.join(map(quote_identifier, parts)) + ' LIMIT 100'
            else:
                template = 'SELECT * FROM {{ ' + self.reference(key) + ' }} LIMIT 100'
                sql, _ = ide.session.dbt_project(ide._dbt_home).query_views(template, **ide._dbt_conversion_target())
        except (DbtError, OSError) as exc:
            ide._set_status(str(exc) if isinstance(exc, DbtError) else 'Cannot read this project relation mapping.')
            return
        ide._flush_workspace()
        ide._load_document(sql)

    def run_dbt(self, key: str, verb: Literal['run', 'test', 'build'], *,
                upstream: bool, downstream: bool) -> None:
        ide, graph = self.ide, self.graph
        if (not self.current or not self.project_action_allowed()
                or not ide._dbt_action_allowed(f'{verb.title()} lineage selection')):
            return
        assert graph is not None
        node = graph.node(key)
        before, after = '+' if upstream else '', '+' if downstream else ''
        if node.kind in {'model', 'seed', 'snapshot'} and node.path:
            # Path selection avoids accidentally targeting a same-named package model.
            selection = f'{before}path:{node.path}{after}'
        elif node.kind == 'source' and not upstream and _valid_source_selector(resource := graph.index.resources.get(key)):
            assert resource is not None
            selection = f'source:{resource.source}.{resource.name}{after}'
        else:
            return
        selected = graph.select(f'{before}{key}{after}')
        paths = {graph.node(k).path for k in selected if graph.node(k).path}
        home, context = ide._dbt_home, self._context

        def saved() -> bool:
            return (context == self.context() and not any(link['path'] in paths and draft.dirty
                    for _, link, draft in ide._dbt_page_drafts(home)))

        if not saved():
            ide._set_status(f'Save the selected model drafts before running dbt {verb}.')
            return
        settings, runtime = ide.session.dbt_target_settings(home), ide.session.dbt_runtime_path
        ide._launch_dbt(lambda values: prepare_dbt_run(home, '', '', settings, verb, select=selection,
                                                       runtime_path=runtime, vars_override=values),
                        label=f'{verb.title()} {before}{node.display_name}{after}', file_guard=saved)

    def build(self, key: str, *, upstream: bool, downstream: bool) -> None:
        self.run_dbt(key, 'build', upstream=upstream, downstream=downstream)
