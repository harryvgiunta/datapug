"""Live and saved dbt runs in the workspace sidebar."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from itertools import count
from pathlib import PureWindowsPath
from time import time
from typing import TYPE_CHECKING, cast

from rich.style import Style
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

from datapug.dbt_run import DBT_STARTUP_MESSAGES
from datapug.dbt_run_status import is_failed_node_status
from datapug.run_history import RunNode, RunRecord

if TYPE_CHECKING:
    from .app import DataPugApp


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

    FIX_STYLE = Style(bold=True, underline=True, meta={'run_fix': True})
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
        self._pressed_fix = False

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
        self._pressed_fix = bool(row and row.fixable and event.style.meta.get('run_fix'))

    def on_click(self, event: events.Click) -> None:
        # OptionList normally treats even an ordinary click as activation.
        event.prevent_default()
        event.stop()
        row = self._hit(event)
        if row is not None and row.stamp == self._pressed_stamp and event.button == 1:
            self.highlighted = self.get_option_index(row.node.unique_id)
            if self._pressed_fix and row.fixable and event.style.meta.get('run_fix'):
                self._fix(row.node)
            elif event.ctrl:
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
            details.append('Click [FIX] or press Shift+F for AI fix')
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
    RunsPanel #runs-history-caption { width: auto; margin-right: 1; color: $text-muted; }
    RunsPanel #runs-history SelectCurrent Static { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    RunsPanel #runs-history:focus SelectCurrent { background: $primary 18%; }
    RunsPanel #runs-summary { height: auto; max-height: 3; padding: 0 1; color: $text-muted; }
    RunsPanel #runs-metrics, RunsPanel #runs-startup { height: auto; padding: 0 1; color: $text-muted; }
    RunsPanel #runs-startup { background: $background; }
    RunsPanel #runs-messages { height: auto; max-height: 4; padding: 0 1; background: $background; color: $text-muted; scrollbar-size-vertical: 1; }
    RunsPanel #runs-messages.solo { height: 1fr; max-height: 100%; }
    RunsPanel #runs-nodes { height: 1fr; padding: 0; border: none; background: $surface; scrollbar-size: 1 1; }
    RunsPanel #runs-nodes > .option-list--option { padding: 0 1; }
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
    RunsPanel #runs-fix-all { height: 1; width: 1fr; min-width: 1; padding: 0 1; border: none; display: none; }
    RunsPanel #runs-actions { height: 1; background: $panel; }
    RunsPanel #runs-actions Button { height: 1; width: 1fr; min-width: 1; padding: 0; border: none; }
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
                    yield Button('Query', id='runs-error-query', compact=True, tooltip='Open the SQL query this test ran')
                    yield Button('Copy', id='runs-error-copy', compact=True, tooltip='Copy error details')
                    yield Button('×', id='runs-error-close', compact=True, tooltip='Hide error details')
                with VerticalScroll(id='runs-error-scroll'):
                    yield Static('', id='runs-error-text', markup=False)
            with Vertical(id='runs-footer'):
                yield Button('FIX ALL FAILURES', id='runs-fix-all', variant='error', compact=True,
                             tooltip='Ask AI to fix all failures in this run')
                with Horizontal(id='runs-actions'):
                    yield Button('Custom…', id='runs-selection', compact=True, tooltip='Configure a dbt selection')
                    yield Button('Cancel', id='runs-cancel', compact=True, tooltip='Cancel the active dbt run')
                    yield Button('Rerun', id='runs-rerun', compact=True, tooltip='Repeat this invocation')
                    yield Button('Investigate', id='runs-investigate', compact=True, tooltip='Inspect this failed test')
                    yield Button('Context / Log…', id='runs-revalidate', compact=True,
                                 tooltip='Inspect changes since this run, view local dbt.log, or revalidate investigation')
        yield Vertical(id='runs-config')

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
        if run_id not in self._records:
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
        entries = tuple((' · '.join(filter(None, (_when(r), r.label, PureWindowsPath(r.file).name))), r.id)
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

    def _prompt(self, node: RunNode, *, fixable: bool = False) -> Text:
        text = Text.assemble(self._status(node.status), ' ', ('[FIX]', _Nodes.FIX_STYLE)) if fixable else self._status(node.status)
        text.append('  ' + _name(node.unique_id))
        if node.status != 'running':
            text.append('\n  ' + _node_stats(node), style='dim')
        if node.reason:
            detail = ' '.join(node.reason.split())
            text.append('\n  ' + (detail if len(detail) <= 160 else detail[:159] + '…'), style='dim')
        return text

    def _upsert(self, listing: _Nodes, node: RunNode, *, fixable: bool = False) -> None:
        try:
            row = listing.get_option(node.unique_id)
        except OptionDoesNotExist:
            listing.add_option(_Row(node, self._prompt(node, fixable=fixable), fixable=fixable))
            if listing.highlighted is None:
                listing.highlighted = 0
        else:
            if isinstance(row, _Row) and (row.node != node or row.fixable != fixable):
                row.node = node
                row.fixable = fixable
                row.stamp = next(_Row.stamps)
                listing.replace_option_prompt(node.unique_id, self._prompt(node, fixable=fixable))
                listing.tooltip = None

    def _run_metrics(self, record: RunRecord) -> None:
        end = record.finished if record.finished is not None else time()
        rows = f'{record.reported_rows:,}' if record.reported_rows is not None else '—'
        text = f'Elapsed: {_duration(max(0.0, end - record.started))} · Rows reported: {rows}'
        metrics = self.query_one('#runs-metrics', Static)
        if metrics.content != text:
            metrics.update(text)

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
                    _Row(n, self._prompt(n, fixable=fixable), fixable=fixable)
                    for n in record.nodes.values()
                    for fixable in (self._can_fix_node(record, n),)
                )
                if listing.option_count:
                    listing.highlighted = 0
            else:
                for row in tuple(listing.options):
                    if row.id is not None and row.id not in record.nodes:
                        listing.remove_option(row.id)
                for node in record.nodes.values():
                    self._upsert(listing, node, fixable=self._can_fix_node(record, node))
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

    def action_rerun(self) -> None:
        if self._config is None and self._selected and self.ide.runs.can_repeat(self._selected):
            self.ide._rerun_dbt(self._selected)

    def _controls(self) -> None:
        runs = self.ide.runs
        key = self._selected
        row = self.query_one('#runs-nodes', _Nodes).highlighted_option
        self.query_one('#runs-fix-all', Button).display = self._can_fix_all(key)
        self.query_one('#runs-selection', Button).disabled = not runs.available or runs.busy
        self.query_one('#runs-cancel', Button).display = bool(key and runs.can_cancel(key))
        self.query_one('#runs-rerun', Button).display = bool(key and runs.can_repeat(key))
        self.query_one('#runs-investigate', Button).display = bool(
            key and row and row.id and runs.can_investigate(key, row.id))
        can_reval = getattr(runs, 'can_revalidate', None)
        self.query_one('#runs-revalidate', Button).display = bool(key and callable(can_reval) and can_reval(key))

    @on(OptionList.OptionHighlighted, '#runs-nodes')
    def _highlight(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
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
        show_query: bool = False,
    ) -> None:
        box = self.query_one('#runs-error-detail', Vertical)
        box.set_class(warn, 'warn-detail')
        self.query_one('#runs-error-title', Static).update(title)
        self.query_one('#runs-error-text', Static).update(body)
        self.query_one('#runs-error-query', Button).display = show_query
        self._error_node = node
        self._error_raw = body
        box.display = True
        self.query_one('#runs-error-scroll', VerticalScroll).scroll_home(animate=False)

    def _inspect_problem(self, node: RunNode) -> None:
        record = self._records.get(self._selected or '')
        if record is None or record.nodes.get(node.unique_id) != node or not _is_problem_node(node):
            self._hide_error_detail()
            return
        getter = getattr(self.ide.runs, 'node_error_detail', None)
        raw = str(getter(record.id, node.unique_id) or '') if callable(getter) else node.reason
        lines: list[str] = []
        if location := _location(node):
            lines.append(f'Location: {location}')
        if raw:
            lines.append(raw)
        if node.reason and node.reason.strip() != (raw or '').strip():
            lines.append(f'Summary: {node.reason}')
        if not lines:
            lines.append(f'{node.status.capitalize()}: {node.unique_id}')
        failed_test = _is_failed_test(node)
        if failed_test:
            lines.append('Ctrl+click to open executed test query · Enter to open definition')
        warn = node.status.casefold() in {'warn', 'warning'}
        self._show_error_detail(
            f'{node.status.capitalize()} · {_name(node.unique_id)}',
            '\n'.join(lines),
            warn=warn,
            node=node,
            show_query=failed_test and callable(getattr(self.ide, '_open_failed_test_query', None)),
        )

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
            self._show_error_detail(f'Run error · {record.label}', detail, warn=False, node=None, show_query=False)

    @on(Button.Pressed, '#runs-error-close')
    def _close_error_detail(self, event: Button.Pressed) -> None:
        event.stop()
        self._hide_error_detail()

    @on(Button.Pressed, '#runs-error-copy')
    def _copy_error_detail(self, event: Button.Pressed) -> None:
        event.stop()
        if self._error_raw:
            self.app.copy_to_clipboard(self._error_raw)
            set_status = getattr(self.ide, '_set_status', None)
            if callable(set_status):
                set_status('Copied dbt run error to clipboard.')

    @on(Button.Pressed, '#runs-error-query')
    def _open_error_query(self, event: Button.Pressed) -> None:
        event.stop()
        record = self._records.get(self._selected or '')
        if record is not None and self._error_node is not None:
            open_query = getattr(self.ide, '_open_failed_test_query', None)
            if callable(open_query):
                open_query(record, self._error_node)

    def _fix_node(self, node: RunNode) -> None:
        record = self._records.get(self._selected or '')
        if record and record.nodes.get(node.unique_id) == node and self._can_fix_node(record, node):
            self.ide._fix_run_node(record.id, node.unique_id)

    @on(Button.Pressed, '#runs-footer Button')
    def _command(self, event: Button.Pressed) -> None:
        event.stop()
        key = self._selected
        runs = self.ide.runs
        match event.button.id:
            case 'runs-fix-all' if key and self._can_fix_all(key):
                self.ide._fix_run_failures(key)
            case 'runs-selection' if runs.available and not runs.busy:
                self.ide.action_dbt_selection()
            case 'runs-cancel' if key and runs.can_cancel(key):
                self.ide.action_cancel_dbt_run()
            case 'runs-rerun' if key and runs.can_repeat(key):
                self.ide._rerun_dbt(key)
            case 'runs-investigate' if key:
                row = self.query_one('#runs-nodes', _Nodes).highlighted_option
                if row and row.id and runs.can_investigate(key, row.id):
                    self.ide._investigate_run_node(key, row.id)
            case 'runs-revalidate' if key and runs.can_revalidate(key):
                row = self.query_one('#runs-nodes', _Nodes).highlighted_option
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
