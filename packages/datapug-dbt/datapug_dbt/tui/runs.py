"""Live and saved dbt runs in the workspace sidebar."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from itertools import count
from pathlib import PureWindowsPath
from time import time
from typing import TYPE_CHECKING, cast

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Button, OptionList, Select, Static
from textual.widgets.option_list import Option, OptionDoesNotExist

from datapug_dbt.dbt_run import DBT_STARTUP_MESSAGES
from datapug_dbt.dbt_run_status import is_failed_node_status
from datapug_dbt.run_history import RunNode, RunRecord

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


def provider_label(ide: object) -> str:
    session = getattr(ide, 'session', None)
    if not session or not session.active_ai_provider:
        return 'not configured'
    name = session._ai_provider(session.active_ai_provider)['name']
    return f'{name} · {session.ai_config.model}'


def _location(node: RunNode) -> str:
    # Treat drive-relative paths and UNC paths as non-local even on POSIX.
    path = PureWindowsPath(node.path)
    if not path.name or path.anchor or '..' in path.parts or ':' in node.path:
        return ''
    return node.path + (f':{node.row + 1}' if node.row is not None and node.row >= 0 else '')


def _name(unique_id: str) -> str:
    kind, _, rest = unique_id.partition('.')
    name = rest.partition('.')[2] or unique_id
    if kind == 'test':
        # Generic tests end in dbt's generated hash; keep it in the tooltip.
        base, _, suffix = name.rpartition('.')
        if base and len(suffix) == 10 and all(char in '0123456789abcdef' for char in suffix):
            return base
    return name


def _when(record: RunRecord, *, full: bool = False) -> str:
    try:
        local = datetime.fromtimestamp(record.started)
    except (OSError, OverflowError, ValueError):
        # Some valid journal dates exceed the Windows localtime range.
        local = datetime(1970, 1, 1) + timedelta(seconds=int(record.started))
    return local.strftime('%Y-%m-%d %H:%M:%S' if full else '%m-%d %H:%M')


def _duration(seconds: float) -> str:
    if seconds < 1:
        return '<1 ms' if 0 < seconds < 0.001 else f'{seconds * 1000:.0f} ms'
    if seconds < 60:
        return f'{seconds:.2f} s'
    minutes, rest = divmod(int(seconds), 60)
    return f'{minutes}m {rest:02d}s'


def _node_stats(node: RunNode) -> str:
    rows = f'{node.rows_affected:,}' if node.rows_affected is not None else '—'
    duration = _duration(node.execution_time) if node.execution_time is not None else '—'
    return f'Rows: {rows} · Time: {duration}'


def _node_inline_stats(node: RunNode) -> str:
    parts: list[str] = []
    if node.rows_affected is not None:
        unit = 'row' if node.rows_affected == 1 else 'rows'
        parts.append(f'{node.rows_affected:,} {unit}')
    if node.execution_time is not None:
        parts.append(_duration(node.execution_time))
    return ' · '.join(parts)


def _is_failed_test(node: RunNode) -> bool:
    return node.unique_id.startswith(('test.', 'unit_test.')) and is_failed_node_status(node.status)


def _is_problem_node(node: RunNode) -> bool:
    word = node.status.casefold()
    return is_failed_node_status(word) or word in {'warn', 'warning'}


class _Row(Option):
    stamps = count(1)

    def __init__(self, node: RunNode, prompt: Text, *, fixable: bool = False) -> None:
        super().__init__(prompt, id=node.unique_id)
        self.node = node
        self.fixable = fixable
        self.stamp = next(self.stamps)


class _Nodes(OptionList):
    """Identify the painted row, including trailing cells and wrapped diagnostics."""

    BINDINGS = [Binding('shift+f', 'request_fix', 'AI fix')]

    def __init__(
        self,
        activate: Callable[[RunNode], None],
        fix: Callable[[RunNode], None],
        *,
        ctrl_activate: Callable[[RunNode], None] | None = None,
        inspect_problem: Callable[[RunNode], None] | None = None,
    ) -> None:
        super().__init__(id='runs-nodes', markup=False, compact=True)
        self._activate = activate
        self._fix = fix
        self._ctrl_activate = ctrl_activate
        self._inspect_problem = inspect_problem
        self._pressed_stamp: int | None = None

    def action_select(self) -> None:
        row = self.highlighted_option
        if isinstance(row, _Row):
            self._activate(row.node)

    def action_request_fix(self) -> None:
        row = self.highlighted_option
        if isinstance(row, _Row) and row.fixable:
            self._fix(row.node)

    def render_line(self, y: int) -> Strip:
        strip = super().render_line(y)
        first = next(iter(strip), None)
        index = first.style.meta.get('option') if first and first.style else None
        if index is not None:
            row = self.get_option_at_index(index)
            if isinstance(row, _Row):
                return strip.apply_meta({'run_row': row.stamp})
        return strip

    def _hit(self, event: events.MouseEvent) -> _Row | None:
        meta = event.style.meta
        index = meta.get('option')
        if isinstance(index, int) and 0 <= index < self.option_count:
            row = self.get_option_at_index(index)
            if isinstance(row, _Row) and meta.get('run_row') == row.stamp:
                return row
        return None

    def on_mouse_down(self, event: events.MouseDown) -> None:
        row = self._hit(event)
        self._pressed_stamp = row.stamp if row else None

    def on_click(self, event: events.Click) -> None:
        # OptionList normally treats even an ordinary click as activation.
        event.prevent_default()
        event.stop()
        row = self._hit(event)
        if row is not None and row.stamp == self._pressed_stamp and event.button == 1:
            self.highlighted = self.get_option_index(row.node.unique_id)
            if event.ctrl:
                if self._ctrl_activate is not None:
                    self._ctrl_activate(row.node)
                else:
                    self.action_select()
            elif self._inspect_problem is not None:
                self._inspect_problem(row.node)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        row = self._hit(event)
        if row is None:
            self.tooltip = None
            return
        node = row.node
        location = _location(node)
        details = [node.unique_id, node.status]
        if node.status != 'running':
            details.append(_node_stats(node))
        if location:
            details.append(location)
        if node.reason:
            details.append(node.reason)
        if _is_failed_test(node):
            details.append('Click to view error · Ctrl+click to open test query')
            if location and node.revision:
                details.append('Enter to open definition')
        else:
            if _is_problem_node(node):
                details.append('Click to view error')
            if location and node.revision:
                details.append('Ctrl+click or Enter to open')
        if row.fixable:
            details.append('Shift+F sends this failure to the active AI provider')
        tip = Content('\n'.join(details))
        if self.tooltip != tip:
            self.tooltip = tip

    def on_leave(self) -> None:
        self.tooltip = None


class RunsPanel(Vertical):
    COMPONENT_CLASSES = {'runs--good', 'runs--bad', 'runs--muted', 'runs--live', 'runs--warn'}
    DEFAULT_CSS = '''
    RunsPanel { height: 1fr; background: $surface; }
    RunsPanel > #runs-view, RunsPanel > #runs-config { height: 1fr; }
    RunsPanel > #runs-config { display: none; }
    RunsPanel #runs-history { height: 1; }
    RunsPanel #runs-history > SelectCurrent { height: 1; border: none !important; padding: 0 1; }
    RunsPanel #runs-history > SelectCurrent #label { text-wrap: nowrap; text-overflow: ellipsis; }
    RunsPanel #runs-history-caption { width: auto; margin-right: 1; color: $text-muted; }
    RunsPanel #runs-history SelectCurrent Static { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    RunsPanel #runs-history:focus SelectCurrent { background: $primary 18%; }
    RunsPanel #runs-summary { height: auto; max-height: 3; padding: 0 1; color: $text-muted; }
    RunsPanel #runs-metrics { height: 1; padding: 0 1; color: $text-muted; text-wrap: nowrap; text-overflow: ellipsis; }
    RunsPanel #runs-startup { height: auto; padding: 0 1; color: $text-muted; }
    RunsPanel #runs-startup { background: $background; }
    RunsPanel #runs-messages { height: auto; max-height: 4; padding: 0 1; background: $background; color: $text-muted; scrollbar-size-vertical: 1; }
    RunsPanel #runs-messages.solo { height: 1fr; max-height: 100%; }
    RunsPanel #runs-nodes {
        height: 1fr; padding: 0; border: none; background: $surface; scrollbar-size: 1 1;
        overflow-x: hidden; text-wrap: nowrap; text-overflow: ellipsis;
    }
    RunsPanel #runs-nodes > .option-list--option { padding: 0 1; text-wrap: nowrap; text-overflow: ellipsis; }
    RunsPanel #runs-nodes > .option-list--option-highlighted { background: $primary 16%; color: $text; }
    RunsPanel #runs-nodes:focus > .option-list--option-highlighted { background: $primary 32%; }
    RunsPanel #runs-error-detail {
        display: none; height: auto; max-height: 7;
        border-top: solid $error; background: $background; padding: 0 1;
    }
    RunsPanel #runs-error-detail.warn-detail { border-top: solid $warning; }
    RunsPanel #runs-error-header { height: 1; }
    RunsPanel #runs-error-title {
        width: 1fr; text-style: bold; color: $error;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    RunsPanel #runs-error-detail.warn-detail #runs-error-title { color: $warning; }
    RunsPanel #runs-error-header Button {
        width: auto; min-width: 3; height: 1; padding: 0 1; margin-left: 1; border: none;
    }
    RunsPanel #runs-error-close { width: 3; padding: 0; color: $text-muted; }
    RunsPanel #runs-error-scroll { height: auto; max-height: 5; scrollbar-size-vertical: 1; }
    RunsPanel #runs-error-text { height: auto; color: $text; }
    RunsPanel #runs-footer { dock: bottom; height: auto; background: $panel; }
    RunsPanel #runs-footer Horizontal { height: auto; }
    RunsPanel #runs-footer Button { height: 1; width: 1fr; min-width: 1; padding: 0; border: none; }
    RunsPanel #runs-footer > Button { width: 100%; }
    RunsPanel #runs-footer Static { height: 1; padding: 0 1; text-wrap: nowrap; text-overflow: ellipsis; color: $text-muted; }
    RunsPanel #runs-footer #runs-evidence, RunsPanel #runs-footer #runs-provider {
        height: auto; max-height: 3; text-wrap: wrap;
    }
    RunsPanel #runs-footer #runs-evidence { color: $text; }
    RunsPanel #runs-footer #runs-read-note { text-align: center; }
    RunsPanel.narrow #runs-footer Horizontal { layout: vertical; }
    RunsPanel.narrow #runs-footer Horizontal Button { width: 100%; }
    RunsPanel.short.problem #runs-startup, RunsPanel.short.problem #runs-metrics { display: none !important; }
    RunsPanel.short #runs-error-detail { max-height: 5; }
    RunsPanel.short #runs-messages { max-height: 1; }
    RunsPanel.short #runs-messages.solo { max-height: 100%; }
    RunsPanel.short #runs-error-scroll { max-height: 3; }
    RunsPanel > .runs--good { color: $success; }
    RunsPanel > .runs--bad { color: $error; }
    RunsPanel > .runs--warn { color: $warning; }
    RunsPanel > .runs--live { color: $accent; }
    RunsPanel > .runs--muted { color: $text-muted; }
    '''
    BINDINGS = [Binding('escape', 'close_config', 'Close selection', show=False),
                Binding('ctrl+r', 'rerun', 'Rerun', show=False)]

    def __init__(self, ide: DataPugApp, *, id: str = 'runs-panel') -> None:
        super().__init__(id=id)
        self.ide = ide
        self._records: dict[str, RunRecord] = {}
        self._selected: str | None = None
        self._shown: str | None = None
        self._history_entries: tuple[tuple[str, str], ...] = ()
        self._config: Widget | None = None
        self._config_pending = False
        self._error_node: RunNode | None = None
        self._error_raw = ''
        self._more = False
        self._running = False
        self._provider_revision = None

    def compose(self) -> ComposeResult:
        with Vertical(id='runs-view'):
            yield Select([], prompt='Latest run', id='runs-history', compact=True, tooltip='Run history')
            yield Static('', id='runs-summary', markup=False)
            yield Static('', id='runs-metrics', markup=False)
            yield Static('', id='runs-startup', markup=False)
            with VerticalScroll(id='runs-messages'):
                yield Static('', id='runs-message-text', markup=False)
            yield _Nodes(
                self._activate,
                self._fix_node,
                ctrl_activate=self._ctrl_activate,
                inspect_problem=self._inspect_problem,
            )
            with Vertical(id='runs-error-detail'):
                with Horizontal(id='runs-error-header'):
                    yield Static('', id='runs-error-title', markup=False)
                    yield Button('Copy', id='runs-error-copy', compact=True, tooltip='Copy error details')
                    yield Button('×', id='runs-error-close', compact=True, tooltip='Hide error details')
                with VerticalScroll(id='runs-error-scroll'):
                    yield Static('', id='runs-error-text', markup=False)
            with Vertical(id='runs-footer'):
                yield Static('', id='runs-evidence', markup=False)
                yield Button('Return to evidence', id='runs-return', compact=True, variant='primary',
                             tooltip='Review the captured rows and counts without reading again')
                yield Button('Review fresh build…', id='runs-verify', compact=True,
                             tooltip='Verify the saved model and this test on the same target. Review first; no automatic run.')
                yield Button('Investigate failing keys', id='runs-investigate', compact=True, variant='primary',
                             tooltip='Choose evidence first. Opening this report does not query the database.')
                yield Static('No database read yet', id='runs-read-note')
                with Horizontal(id='runs-links'):
                    yield Button('Definition', id='runs-definition', compact=True, tooltip='Enter · open verified source')
                    yield Button('Executed SQL', id='runs-error-query', compact=True,
                                 tooltip='Ctrl+click · open this test’s SQL in a tab without executing it')
                with Horizontal(id='runs-actions'):
                    yield Button('Cancel', id='runs-cancel', compact=True, tooltip='Cancel the active dbt run')
                    yield Button('Rerun', id='runs-rerun', compact=True, tooltip='Repeat this invocation')
                    yield Button('Ask AI', id='runs-ask', compact=True)
                    yield Button('More…', id='runs-more', compact=True)
                yield Static('', id='runs-provider', markup=False)
                with Horizontal(id='runs-tools'):
                    yield Button('Custom…', id='runs-selection', compact=True, tooltip='Configure a dbt selection')
                    yield Button('Context / Log…', id='runs-revalidate', compact=True,
                                 tooltip='Inspect changes, view local dbt.log, or revalidate historical evidence')
                yield Button('Ask AI: all failures', id='runs-fix-all', compact=True)
        yield Vertical(id='runs-config')

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 24, 'narrow')
        self.set_class(event.size.height < 24, 'short')
        self.query_one('#runs-investigate', Button).label = 'Investigate' if event.size.width < 24 else 'Investigate failing keys'
        self.query_one('#runs-fix-all', Button).label = 'Ask AI: all' if event.size.width < 21 else 'Ask AI: all failures'
        self.query_one('#runs-revalidate', Button).label = 'Context…' if event.size.width < 30 else 'Context / Log…'

    def on_show(self) -> None:
        if self.is_mounted:
            self._controls()

    def on_mount(self) -> None:
        self.query_one('#runs-history SelectCurrent').mount(Static('Run:', id='runs-history-caption'), before=0)
        self._draw_history()
        if self._config is not None:
            self._schedule_config()

    def show_runs(self, records: Iterable[RunRecord], *, select: str | None = None) -> None:
        self._records = {record.id: record for record in records}
        if select in self._records:
            self._selected = select
        elif self._selected not in self._records:
            self._selected = next(iter(self._records), None)
        if self.is_mounted:
            self._draw_history()

    def select_run_node(self, run_id: str, node_id: str) -> bool:
        """Select a specific run and highlight one node inside it."""
        if run_id not in self._records or node_id not in self._records[run_id].nodes:
            return False
        self._selected = run_id
        if self.is_mounted:
            self._draw_history()
            listing = self.query_one('#runs-nodes', _Nodes)
            try:
                idx = listing.get_option_index(node_id)
            except OptionDoesNotExist:
                return False
            listing.highlighted = idx
            self._controls()
            listing.focus()
            return True
        return True

    def _draw_history(self) -> None:
        picker = self.query_one('#runs-history', Select)
        entries = tuple((' · '.join(filter(None, (r.label, PureWindowsPath(r.file).name, _when(r)))), r.id)
                        for r in self._records.values())
        with picker.prevent(Select.Changed):
            if entries != self._history_entries:
                self._history_entries = entries
                picker.set_options((Text(label), key) for label, key in entries)
            picker.value = self._selected if self._selected is not None else Select.NULL
        picker.display = bool(self._records)
        self._draw_record()

    @on(Select.Changed, '#runs-history')
    def _choose(self, event: Select.Changed) -> None:
        event.stop()
        if event.value != event.select.value:
            return
        key = event.select.selection or next(iter(self._records), None)
        if isinstance(key, str) and key in self._records:
            if event.value == Select.NULL:
                cast(Select[str], event.select).value = key
            if self._selected != key:
                self._selected = key
                self._draw_record()

    def _status(self, status: str) -> Text:
        word = status.casefold()
        if word in {'success', 'succeeded', 'completed', 'passed', 'pass'}:
            tone = 'good'
        elif word in {'failed', 'fail', 'error', 'runtime error'}:
            tone = 'bad'
        elif word in {'warn', 'warning', 'cancelled', 'canceled', 'interrupted'}:
            tone = 'warn'
        elif word in {'running', 'started', 'preparing', 'compiling'}:
            tone = 'live'
        else:
            tone = 'muted'
        return Text.assemble((status.capitalize(), self.get_component_rich_style('runs--' + tone, partial=True)))

    def _can_fix_node(self, record: RunRecord | None, node: RunNode) -> bool:
        can_fix = getattr(self.ide.runs, 'can_fix', None)
        return bool(record is not None and callable(can_fix) and can_fix(record.id, node.unique_id))

    def _can_fix_all(self, key: str | None) -> bool:
        can_fix_all = getattr(self.ide.runs, 'can_fix_all', None)
        return bool(key and callable(can_fix_all) and can_fix_all(key))

    def _prompt(self, node: RunNode) -> Text:
        text = self._status(node.status)
        text.append(' ' + _name(node.unique_id))
        if not _is_problem_node(node):
            details: list[str] = []
            if stats := _node_inline_stats(node):
                details.append(stats)
            # The selected problem has one description, not another copy in every list row.
            if node.reason:
                detail = ' '.join(node.reason.split())
                details.append(detail if len(detail) <= 160 else detail[:159] + '…')
            if details:
                text.append(' · ' + ' · '.join(details), style='dim')
        text.no_wrap = True
        text.overflow = 'ellipsis'
        return text

    def _upsert(self, listing: _Nodes, node: RunNode, *, fixable: bool = False) -> None:
        try:
            row = listing.get_option(node.unique_id)
        except OptionDoesNotExist:
            listing.add_option(_Row(node, self._prompt(node), fixable=fixable))
            if listing.highlighted is None:
                listing.highlighted = 0
        else:
            if isinstance(row, _Row) and (row.node != node or row.fixable != fixable):
                row.node = node
                row.fixable = fixable
                row.stamp = next(_Row.stamps)
                listing.replace_option_prompt(node.unique_id, self._prompt(node))
                listing.tooltip = None

    def _run_metrics(self, record: RunRecord) -> None:
        end = record.finished if record.finished is not None else time()
        rows = f'{record.reported_rows:,}' if record.reported_rows is not None else '—'
        text = f'Elapsed: {_duration(max(0.0, end - record.started))} · Rows reported: {rows}'
        metrics = self.query_one('#runs-metrics', Static)
        if metrics.content != text:
            metrics.update(text)
            metrics.tooltip = Content(text)

    def automatic_refresh(self) -> None:
        if self.is_on_screen and self._config is None and (record := self._records.get(self._selected or '')):
            self._run_metrics(record)

    def _draw_record(self) -> None:
        record = self._records.get(self._selected or '')
        listing = self.query_one('#runs-nodes', _Nodes)
        metrics = self.query_one('#runs-metrics', Static)
        summary = self.query_one('#runs-summary', Static)
        changed = self._shown != self._selected
        self._shown = self._selected
        if changed:
            self._more = False
            listing.clear_options()
            listing.tooltip = None
            self._hide_error_detail()
        metrics.display = record is not None
        interval = 1.0 if record and record.finished is None else None
        if self.auto_refresh != interval:
            self.auto_refresh = interval
        if record is None:
            summary.update('No runs in this project.')
        else:
            self.query_one('#runs-history', Select).tooltip = Content('\n'.join(filter(None, (
                record.label, record.file, _when(record, full=True)))))
            text = self._status(record.status)
            if record.target:
                text.append(' · ' + record.target)
            if record.exit_code not in (None, 0):
                text.append(f' · exit {record.exit_code}')
            self._run_metrics(record)
            summary.update(text)
            if changed:
                listing.add_options(
                    _Row(n, self._prompt(n), fixable=self._can_fix_node(record, n)) for n in record.nodes.values()
                )
                if listing.option_count:
                    listing.highlighted = 0
            else:
                for row in tuple(listing.options):
                    if row.id is not None and row.id not in record.nodes:
                        listing.remove_option(row.id)
                for node in record.nodes.values():
                    self._upsert(listing, node, fixable=self._can_fix_node(record, node))
            if record.status != 'running' and (changed or (self._running and not listing.has_focus and not listing.highlighted)):
                # Prefer a failed test, but don't steal a user's live selection on progress updates.
                first = next((n for n in record.nodes.values() if _is_failed_test(n)), None)
                if first is None:
                    first = next((n for n in record.nodes.values() if is_failed_node_status(n.status)), None)
                if first is not None:
                    listing.highlighted = listing.get_option_index(first.unique_id)
        self._running = bool(record and record.status == 'running')
        self._messages(record)
        if changed:
            self.query_one('#runs-messages', VerticalScroll).scroll_home(animate=False)
        self._output_layout()
        self._controls()

    def _messages(self, record: RunRecord | None) -> None:
        startup = self.query_one('#runs-startup', Static)
        messages = record.messages if record else ()
        header = '\n'.join(m for m in DBT_STARTUP_MESSAGES if m in messages)
        if startup.content != header:
            startup.update(header)
        startup.display = bool(header)
        body = self.query_one('#runs-message-text', Static)
        text = '\n'.join(m for m in messages if m not in DBT_STARTUP_MESSAGES)
        if body.content != text:
            body.update(text)
        self.query_one('#runs-messages', VerticalScroll).display = bool(text)

    def _output_layout(self) -> None:
        listing = self.query_one('#runs-nodes', _Nodes)
        log = self.query_one('#runs-messages', VerticalScroll)
        listing.display = bool(listing.option_count)
        log.set_class(not listing.option_count, 'solo')

    def progress(self, record: RunRecord, *, node: RunNode | None = None, message: str = '') -> None:
        if record.id not in self._records:
            return
        self._records[record.id] = record
        if self._selected != record.id or not self.is_mounted:
            return
        if node is not None:
            self._upsert(self.query_one('#runs-nodes', _Nodes), node, fixable=self._can_fix_node(record, node))
            if node.rows_affected is not None:
                self._run_metrics(record)
        if message:
            self._messages(record)
        self._output_layout()

    def _selection(self) -> tuple[str, RunNode] | None:
        if self._config is not None or self._selected is None or not self.is_mounted:
            return None
        row = self.query_one('#runs-nodes', _Nodes).highlighted_option
        record = self._records.get(self._selected)
        if isinstance(row, _Row) and record and record.nodes.get(row.node.unique_id) == row.node:
            return record.id, row.node
        return None

    def investigation_unavailable(self) -> str:
        """Palette availability is local only. Never select another node as a fallback."""
        selected = self._selection()
        if not selected or not _is_failed_test(selected[1]) or not selected[1].unique_id.startswith('test.'):
            return 'Requires an eligible failed test in Runs and a verified matching PostgreSQL connection.'
        return self.ide.runs.investigation_unavailable(selected[0], selected[1].unique_id)

    def investigate_selected(self) -> bool:
        if reason := self.investigation_unavailable():
            self.ide._set_status(reason)
            return False
        selected = self._selection()
        if not selected:
            return False
        self.ide._investigate_run_node(selected[0], selected[1].unique_id)
        return True

    def action_rerun(self) -> None:
        if self._config is not None or not self._selected:
            return
        selected = self._selection()
        if selected and self.query_one('#runs-verify').display:
            self.ide.runs.review_verification(selected[0], selected[1].unique_id)
        elif self.ide.runs.can_repeat(self._selected):
            self.ide._rerun_dbt(self._selected)

    def _controls(self) -> None:
        runs = self.ide.runs
        key = self._selected
        row = self.query_one('#runs-nodes', _Nodes).highlighted_option
        node = row.node if isinstance(row, _Row) else None
        if self._error_node is not None and self._error_node != node:
            self._hide_error_detail()
        record = self._records.get(key or '')
        self.set_class(bool(record and record.status != 'running' and node and _is_problem_node(node)), 'problem')
        ask = bool(node and self._can_fix_node(record, node))
        bulk = self._can_fix_all(key)
        investigate = bool(key and node and runs.can_investigate(key, node.unique_id))
        has_capture = getattr(runs, 'has_capture', None)
        saved = bool(key and node and has_capture and has_capture(key, node.unique_id))
        more = self._more and bulk
        self.query_one('#runs-return').display = saved
        self.query_one('#runs-verify').display = saved
        self.query_one('#runs-verify').disabled = runs.busy
        self.query_one('#runs-investigate').display = investigate and (not saved or more or not bulk)
        self.query_one('#runs-read-note').display = investigate and not saved
        self.query_one('#runs-definition').display = bool(node and _location(node) and node.revision)
        self.query_one('#runs-error-query').display = bool(node and _is_failed_test(node)
                                                          and callable(getattr(self.ide, '_open_failed_test_query', None)))
        evidence = self.query_one('#runs-evidence', Static)
        description = ''
        if key and node and _is_problem_node(node) and self._error_node is None:
            description = self._failure_text(key, node)
        evidence.display = bool(description)
        evidence.update(description)
        evidence.tooltip = Content(description) if description else None
        self.query_one('#runs-ask').display = ask
        self.query_one('#runs-more').display = bulk
        self.query_one('#runs-more', Button).label = 'Less' if more else 'More…'
        self.query_one('#runs-fix-all').display = more
        provider = self.query_one('#runs-provider', Static)
        provider.display = ask or more
        if provider.display:
            label = provider_label(self.ide)
            self._provider_revision = getattr(getattr(self.ide, 'session', None), 'ai_provider_revision', None)
            provider.update('AI: ' + label)
            provider.tooltip = Content(label)
            self.query_one('#runs-ask').tooltip = Content('Send the selected failure to ' + label + ' · Shift+F')
            self.query_one('#runs-fix-all').tooltip = Content('Send all failures in this run to ' + label)
        self.query_one('#runs-selection', Button).disabled = not runs.available or runs.busy
        self.query_one('#runs-selection').display = more or not bulk or not (ask or investigate)
        self.query_one('#runs-cancel', Button).display = bool(key and runs.can_cancel(key))
        self.query_one('#runs-rerun', Button).display = bool(key and not saved and runs.can_repeat(key))
        can_reval = getattr(runs, 'can_revalidate', None)
        self.query_one('#runs-revalidate').display = bool(key and callable(can_reval) and can_reval(key)
                                                        and (more or not investigate or not bulk))

    @on(OptionList.OptionHighlighted, '#runs-nodes')
    def _highlight(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        self._more = False
        self._controls()

    def _activate(self, node: RunNode) -> None:
        record = self._records.get(self._selected or '')
        if record and record.nodes.get(node.unique_id) == node and node.revision and _location(node):
            self.ide._open_run_node(record, node)

    def _ctrl_activate(self, node: RunNode) -> None:
        record = self._records.get(self._selected or '')
        if record is None or record.nodes.get(node.unique_id) != node:
            return
        if _is_failed_test(node):
            open_query = getattr(self.ide, '_open_failed_test_query', None)
            if callable(open_query):
                open_query(record, node)
                return
        self._activate(node)

    def _hide_error_detail(self) -> None:
        self._error_node = None
        self._error_raw = ''
        if self.is_mounted:
            self.query_one('#runs-error-detail', Vertical).display = False

    def _show_error_detail(
        self,
        title: str,
        body: str,
        *,
        warn: bool = False,
        node: RunNode | None = None,
    ) -> None:
        box = self.query_one('#runs-error-detail', Vertical)
        box.set_class(warn, 'warn-detail')
        self.query_one('#runs-error-title', Static).update(title)
        self.query_one('#runs-error-text', Static).update(body)
        self._error_node = node
        self._error_raw = body
        box.display = True
        self.query_one('#runs-error-scroll', VerticalScroll).scroll_home(animate=False)

    def _failure_text(self, key: str, node: RunNode, raw: str = '') -> str:
        describe = getattr(self.ide.runs, 'failure_description', None)
        rule = describe(key, node.unique_id) if describe else ''
        reason = node.reason.removesuffix(' Review the test definition and affected data.')
        detail = raw if raw.strip() not in (node.reason.strip(), rule.strip()) else ''
        location = _location(node)
        lines = [detail, rule or ('' if detail else reason), location if location not in detail else '']
        return '\n'.join(filter(None, lines)) or 'No further detail reported.'

    def _inspect_problem(self, node: RunNode) -> None:
        record = self._records.get(self._selected or '')
        if record is None or record.nodes.get(node.unique_id) != node or not _is_problem_node(node):
            self._hide_error_detail()
            return
        getter = getattr(self.ide.runs, 'node_error_detail', None)
        raw = str(getter(record.id, node.unique_id) or '') if callable(getter) else node.reason
        warn = node.status.casefold() in {'warn', 'warning'}
        self._show_error_detail(
            'Warning' if warn else 'Details',
            self._failure_text(record.id, node, raw),
            warn=warn,
            node=node,
        )
        self.query_one('#runs-evidence').display = False

    @on(events.Click, '#runs-message-text')
    @on(events.Click, '#runs-messages')
    def _inspect_run_message(self, event: events.Click) -> None:
        if event.button != 1 or event.ctrl:
            return
        record = self._records.get(self._selected or '')
        if record is None or record.status == 'running':
            return
        getter = getattr(self.ide.runs, 'run_error_detail', None)
        detail = str(getter(record.id) or '') if callable(getter) else '\n'.join(
            m for m in record.messages if m not in DBT_STARTUP_MESSAGES
        )
        if detail and (record.status == 'failed' or record.exit_code not in (None, 0)):
            event.stop()
            self._show_error_detail(f'Run error · {record.label}', detail)

    @on(Button.Pressed, '#runs-error-close')
    def _close_error_detail(self, event: Button.Pressed) -> None:
        event.stop()
        self._hide_error_detail()
        self._controls()

    @on(Button.Pressed, '#runs-error-copy')
    def _copy_error_detail(self, event: Button.Pressed) -> None:
        event.stop()
        if self._error_raw:
            self.app.copy_to_clipboard(self._error_raw)
            set_status = getattr(self.ide, '_set_status', None)
            if callable(set_status):
                set_status('Copied dbt run error to clipboard.')

    def _provider_current(self) -> bool:
        if self._provider_revision == getattr(getattr(self.ide, 'session', None), 'ai_provider_revision', None):
            return True
        self._controls()
        self.app.notify('AI provider changed. Review the destination and choose Ask AI again. Nothing sent.')
        return False

    def _fix_node(self, node: RunNode) -> None:
        record = self._records.get(self._selected or '')
        if record and record.nodes.get(node.unique_id) == node and self._can_fix_node(record, node) and self._provider_current():
            self.ide._fix_run_node(record.id, node.unique_id)

    @on(Button.Pressed, '#runs-footer Button')
    def _command(self, event: Button.Pressed) -> None:
        event.stop()
        key = self._selected
        runs = self.ide.runs
        row = self.query_one('#runs-nodes', _Nodes).highlighted_option
        node = row.node if isinstance(row, _Row) else None
        match event.button.id:
            case 'runs-more':
                self._more = not self._more
                self._controls()
            case 'runs-return' if key and node:
                runs.return_to_evidence(key, node.unique_id)
            case 'runs-verify' if key and node and not runs.busy:
                runs.review_verification(key, node.unique_id)
            case 'runs-definition' if node:
                self._activate(node)
            case 'runs-error-query' if node and _is_failed_test(node):
                self._ctrl_activate(node)
            case 'runs-ask' if node:
                self._fix_node(node)
            case 'runs-fix-all' if key and self._more and self._can_fix_all(key) and self._provider_current():
                self.ide._fix_run_failures(key)
            case 'runs-selection' if runs.available and not runs.busy:
                self.ide.action_dbt_selection()
            case 'runs-cancel' if key and runs.can_cancel(key):
                self.ide.action_cancel_dbt_run()
            case 'runs-rerun':
                self.action_rerun()
            case 'runs-investigate' if key:
                if row and row.id and runs.can_investigate(key, row.id):
                    self.ide._investigate_run_node(key, row.id)
            case 'runs-revalidate' if key and runs.can_revalidate(key):
                runs.open_revalidation(key, node_id=str(row.id) if (row and row.id) else "")

    def configuring(self, widget: Widget) -> bool:
        return self._config is widget and self.is_attached

    def configure(self, widget: Widget) -> None:
        self._config = widget
        if self.is_mounted:
            self._schedule_config()

    def close_config(self) -> None:
        if self._config is not None:
            self._config = None
            if self.is_mounted:
                self._schedule_config()

    def _schedule_config(self) -> None:
        if not self._config_pending:
            self._config_pending = True
            self.call_later(self._apply_config)

    async def _apply_config(self) -> None:
        host = self.query_one('#runs-config', Vertical)
        restore_focus = host.has_focus_within
        await host.remove_children()
        # A new choice or close may arrive while Textual unmounts the old form.
        widget = self._config
        self._config_pending = False
        host.display = widget is not None
        self.query_one('#runs-view', Vertical).display = widget is None
        if widget is not None:
            await host.mount(widget)
        elif restore_focus:
            self.query_one('#runs-selection', Button).focus()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        return self._config is not None if action == 'close_config' else True

    def action_close_config(self) -> None:
        self.close_config()
