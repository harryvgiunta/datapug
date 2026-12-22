"""User-selected local dbt impact baseline and separately authorized data read."""
from __future__ import annotations

import asyncio

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_impact import (
    DataDiffSample, Impact, compare_materializations, model_impact, sample_materialization_changes, verify_comparison,
)
from datapug_dbt.dbt_index import DbtIndex
from datapug.engine import EngineError
from datapug.sql import relation_name
from datapug.tui.editing import DraftTextArea
from datapug.tui.query_runner import QueryCompleted, QueryFailed


def _section(title: str, lines: tuple[str, ...], *, empty='No indexed consumers.') -> str:
    text = '\n'.join(lines[:100]) if lines else empty
    if len(lines) > 100:
        text += f'\n{len(lines) - 100} additional entries omitted.'
    return title + '\n' + text


class DbtImpactScreen(ModalScreen):
    BINDINGS = [Binding('escape', 'close', 'Close'), Binding('f8', 'cancel_read', 'Cancel read')]
    DEFAULT_CSS = '''
    DbtImpactScreen { align: center middle; background: $background 65%; }
    DbtImpactScreen #impact-body { width: 96; max-width: 98%; height: 94%; border: thick $primary; background: $surface; padding: 0 1; }
    DbtImpactScreen Static, DbtImpactScreen Horizontal { height: auto; }
    DbtImpactScreen Button { min-width: 0; margin-right: 1; }
    DbtImpactScreen #impact-status { color: $text-warning; }
    DbtImpactScreen #impact-sample-view { height: 12; display: none; margin-top: 1; }
    '''

    def __init__(self, *, path, build, source, runner, current, timeout):
        super().__init__()
        self.path, self.build, self.source = path, build, source
        self.runner, self.current, self.timeout = runner, current, timeout
        self.connection = source.con
        self.impact: Impact | None = None
        self.generation = 0
        self.reading = self.cancelled = self.allowed = False

    def compose(self) -> ComposeResult:
        with VerticalScroll(id='impact-body'):
            yield Static('Impact: ' + self.path, markup=False)
            yield Input(placeholder='Local baseline manifest.json or directory', id='impact-baseline', max_length=4096)
            yield Button('Compare metadata', id='impact-load', compact=True)
            yield Static('No baseline selected.', id='impact-report', markup=False)
            yield Static('Data comparison: not authorized.', id='impact-targets', markup=False)
            yield Input(
                placeholder='Exact key column(s), comma-separated (e.g. id or order_id, line_no)',
                id='impact-key',
                max_length=512,
                disabled=True,
            )
            with Horizontal():
                yield Button('Authorize both reads', id='impact-read', compact=True, disabled=True)
                yield Button('Sample changed rows (≤25)', id='impact-sample', compact=True, disabled=True)
                yield Button('Cancel read', id='impact-cancel', compact=True, disabled=True)
                yield Button('Close', id='impact-close', compact=True)
            yield Static('', id='impact-status', markup=False)
            yield DraftTextArea('', read_only=True, soft_wrap=False, id='impact-sample-view')

    def _status(self, text):
        self.query_one('#impact-status', Static).update(text)

    def _controls(self):
        self.query_one('#impact-baseline', Input).disabled = self.reading
        self.query_one('#impact-load', Button).disabled = self.reading
        key = self.query_one('#impact-key', Input)
        key.disabled = self.reading or not self.allowed
        can_run = not self.reading and self.allowed and bool(key.value.strip())
        self.query_one('#impact-read', Button).disabled = not can_run
        self.query_one('#impact-sample', Button).disabled = not can_run
        self.query_one('#impact-cancel', Button).disabled = not self.reading

    def _active(self):
        return self.is_mounted and self.app.screen is self and self.current()

    @on(Input.Changed, '#impact-baseline')
    def _invalidate(self):
        self.generation += 1
        self.impact = None
        self.allowed = False
        self.query_one('#impact-report', Static).update('No reviewed baseline.')
        self.query_one('#impact-targets', Static).update('Data comparison: not authorized.')
        sample_view = self.query_one('#impact-sample-view', DraftTextArea)
        sample_view.load_text('')
        sample_view.display = False
        self._controls()
        self._status('')

    @on(Input.Changed, '#impact-key')
    def _key_changed(self):
        sample_view = self.query_one('#impact-sample-view', DraftTextArea)
        sample_view.load_text('')
        sample_view.display = False
        self._status('')
        self._controls()

    @on(Input.Submitted, '#impact-baseline')
    @on(Button.Pressed, '#impact-load')
    def _load(self):
        if self.reading:
            return
        self._invalidate()
        generation = self.generation
        value = self.query_one('#impact-baseline', Input).value
        self._status('Comparing local metadata...')
        def build():
            result = self.build(value)
            reason = result.unavailable
            if not reason:
                try:
                    verify_comparison(result, self.source, self.connection)
                except DbtError as exc:
                    reason = str(exc)
            result.check()
            return result, reason
        async def load():
            try:
                impact, reason = await asyncio.to_thread(build)
            except (DbtError, OSError, ValueError) as exc:
                if self.is_mounted and self.generation == generation:
                    self._status(str(exc) if isinstance(exc, DbtError) else 'Cannot inspect this local baseline.')
                return
            if not self.is_mounted or self.generation != generation:
                return
            if not self._active():
                self._status('Draft, workspace or connection changed. Reopen Impact.')
                return
            self.impact, self.allowed = impact, not reason
            self.query_one('#impact-report', Static).update('\n\n'.join((
                f'Offline metadata: {impact.model}\n{impact.baseline.path} | manifest v{impact.version} | SHA-256 {impact.baseline.stamp[-1][:16]}',
                _section('Output projection: recorded SQL vs draft', impact.outputs),
                _section('Declared columns and contract', impact.contract),
                _section('Potential downstream and tests: draft index', impact.draft_consumers),
                _section('Potential downstream and tests: baseline manifest', impact.baseline_consumers),
                _section('Coverage', impact.notices),
            )))
            destinations = []
            for label, entry in (('Development', impact.dev), ('Baseline', impact.previous)):
                if entry:
                    destinations.append(f'{label}: {entry.target.profile}/{entry.target.name}  {relation_name(*entry.relation)}')
            destinations.append('Data comparison unavailable: ' + reason if reason else
                                'Read both current relations, not historical rows or the unsaved draft. Full scan; single or composite keys. Authorize counts only, or explicitly sample up to 25 differing rows.')
            self.query_one('#impact-targets', Static).update('\n'.join(destinations))
            self._status('Metadata only. No database read performed.')
            self._controls()
        self.run_worker(load(), group='impact-metadata', exclusive=True, exit_on_error=False)

    @on(Button.Pressed, '#impact-read')
    def _read(self):
        self._start_comparison(sample=False)

    @on(Button.Pressed, '#impact-sample')
    def _sample(self):
        self._start_comparison(sample=True)

    @staticmethod
    def _format_sample(sample: DataDiffSample) -> str:
        counts = sample.counts
        total_diff = counts.added + counts.removed + counts.changed
        if not sample.rows:
            return 'No differing rows found between baseline and development.'
        header = (
            f'Showing {len(sample.rows)} of {total_diff} differing row(s)'
            + (' (truncated to 25)' if sample.truncated else '')
            + ' — read-only live sample, not saved to history:\n'
        )
        lines = [header]
        for row in sample.rows:
            key_str = ', '.join(f'{col}={val}' for col, val in row.key_values)
            if row.status == 'changed' and row.changed_columns:
                col_diffs = '; '.join(f'{col}: {before} -> {after}' for col, before, after in row.changed_columns)
                lines.append(f'[CHANGED] {key_str} | {col_diffs}')
            else:
                lines.append(f'[{row.status.upper()}] {key_str}')
        return '\n'.join(lines)

    def _start_comparison(self, *, sample: bool):
        if not self._active():
            self._invalidate()
            self._status('Draft, workspace or connection changed. Reopen Impact.')
            return
        if self.reading or not self.allowed or not self.impact:
            return
        report, generation = self.impact, self.generation
        key = self.query_one('#impact-key', Input).value
        if not key.strip():
            return
        self.reading, self.cancelled = True, False
        self._controls()

        def work(source, stop):
            try:
                if stop.is_set() or not self.app.call_from_thread(self._active):
                    raise DbtError('Context changed before dispatch. No read performed.')
                if sample:
                    return sample_materialization_changes(report, source, self.connection, key, stop, timeout=self.timeout)
                return compare_materializations(report, source, self.connection, key, stop, timeout=self.timeout)
            except DbtError as exc:
                raise EngineError(str(exc)) from None

        def done(result):
            self.reading = False
            if not self.is_mounted:
                return
            if (not self._active() or self.cancelled or self.generation != generation
                    or key != self.query_one('#impact-key', Input).value):
                self._invalidate()
                self._status('Read cancelled or context changed. No comparison published.')
            elif isinstance(result, QueryCompleted):
                sample_view = self.query_one('#impact-sample-view', DraftTextArea)
                if sample and isinstance(result.value, DataDiffSample):
                    counts = result.value.counts
                    sample_view.load_text(self._format_sample(result.value))
                    sample_view.display = True
                else:
                    counts = result.value
                    sample_view.load_text('')
                    sample_view.display = False
                self._status(f'Live data, baseline to development, key {key}: {counts.added} added, '
                             f'{counts.removed} removed, {counts.changed} changed, {counts.unchanged} unchanged.')
            else:
                self._status(result.message if isinstance(result, QueryFailed) else 'Read not completed.')
            self._controls()

        try:
            self.runner.start(self.source, 'dbt Impact sample' if sample else 'dbt Impact comparison', work, done)
            self._status('Sampling differing rows...' if sample else 'Comparing the two reviewed relations...')
        except RuntimeError:
            self.reading = False
            self._status('Connection unavailable or already reserved.')
            self._controls()

    @on(Button.Pressed, '#impact-cancel')
    def action_cancel_read(self):
        if self.reading:
            self.cancelled = True
            self.runner.cancel()

    @on(Button.Pressed, '#impact-close')
    def action_close(self):
        self.action_cancel_read()
        self.dismiss(None)

    def on_unmount(self):
        self.action_cancel_read()


def open_dbt_impact(ide) -> None:
    if not ide._dbt_action_allowed('Impact') or ide.function_mode:
        return
    home, link = ide.session.dbt_project_dir, ide._dbt_file
    if not home or not link or link['project_dir'] != home or not link['path'].lower().endswith('.sql'):
        ide._set_status('Open a SQL model draft from this workspace to compare impact.')
        return
    path, page, workspace = link['path'], ide._document_identity, ide._workspace_key
    source, connection, schema = ide.session.source, ide.session.source.con, ide.session.schema
    settings = ide.session.dbt_target_settings(home)
    drafts = ide._dbt_project_drafts(home)
    active = ide._active_dbt_draft()
    if active.edited_preview:
        ide._set_status('Switch to the authored model before comparing impact.')
        return
    inputs = {**drafts, path: active.authored}
    def current():
        return (not ide._closing and ide.session.dbt_enabled and not ide.function_mode and ide.session.dbt_project_dir == home
                and ide._workspace_key == workspace == ide.session.source_key() and ide.session.source is source
                and source.con is connection and ide._document_identity == page and ide.session.schema is schema
                and ide._dbt_file and ide._dbt_file['path'] == path and ide._active_dbt_draft() == active
                and ide._dbt_project_drafts(home) == drafts and ide.session.dbt_target_settings(home) == settings)
    def build(baseline):
        index = DbtIndex(DbtFiles(home), inputs, dialect=source.dialect, target_settings=settings)
        return model_impact(index, path, baseline, schema, settings)
    ide.palette.close()
    ide.push_screen(DbtImpactScreen(path=path, build=build, source=source, runner=ide._query_runner,
                                    current=current, timeout=ide.session.query_timeout(source)))
