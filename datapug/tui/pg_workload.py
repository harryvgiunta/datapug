"""On-demand PostgreSQL evidence. Opening this modal only reads the cached catalog."""
from __future__ import annotations

import asyncio

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Button, Select, Static, TextArea

from datapug.engine.datasources import EngineError
from datapug.engine.pg_workload import Evidence, collect_workload
from .editing import DraftTextArea
from .session import Session


def format_evidence(e: Evidence) -> str:
    def value(v):
        return 'unknown' if v is None else str(v)

    lines = [e.review(), '', f'Observed: {e.observed}',
             f'Database statistics reset: {value(e.database_reset)} | track_counts: {e.tracking_counts}',
             f'pg_stat_statements global reset: {value(e.extension_reset)}', e.extension_status]
    if e.shapes:
        lines.append('Query ID | calls | total execution ms | rows | entry since')
        lines.extend(f'{s.query_id} | {s.calls} | {s.total_ms:.2f} | {s.rows} | {value(s.since)}' for s in e.shapes)
    if e.shapes_cut:
        lines.append('Further statement shapes not shown.')
    if e.table_withheld:
        lines.append('Table and index details withheld: this role has column grants only.')
    if e.table:
        t = e.table
        lines += ['', t.name, ', '.join(f'{name}: {dtype}' for name, dtype in t.columns),
                  f'Table totals: {value(t.sequential_scans)} sequential scans; {value(t.inserts)} inserted, '
                  f'{value(t.updates)} updated, {value(t.deletes)} deleted.',
                  'Indexes use storage and add write maintenance. Zero recorded scans do not establish disuse: '
                  'table/index counters can reset separately and may miss rare work.']
        if not t.indexes:
            lines.append('No indexes on this table in the visible catalog.')
        for i in t.indexes:
            lines += [f'{i.name} | scans {value(i.scans)} | unique {i.unique} | primary {i.primary} | '
                      f'constraint {i.constraint or "none"} | valid/ready/live {i.valid}',
                      i.definition or 'Index definition exceeds the display limit; withheld.']
        if t.columns_cut or t.indexes_cut:
            lines.append('Table inventory exceeds the display limit; evidence is incomplete.')
    if e.estimate:
        lines += ['', f'Approved estimate | query ID {value(e.estimate.query_id)}', *e.estimate.nodes]
        if e.estimate.truncated:
            lines.append('Plan exceeds the display limit; evidence is incomplete.')
    return '\n'.join(lines)


class PgWorkloadScreen(ModalScreen[None]):
    BINDINGS = [Binding('escape', 'close', 'Close')]
    DEFAULT_CSS = '''
    PgWorkloadScreen { align: center middle; }
    PgWorkloadScreen > Vertical {
        width: 96%; max-width: 120; height: 95%; border: round $primary;
        padding: 0 1; background: $surface;
    }
    #workload-sql { height: 5; }
    #workload-output { height: 1fr; }
    #workload-actions { height: auto; }
    #workload-actions Button { min-width: 6; margin-right: 1; }
    '''

    def __init__(self, session: Session) -> None:
        super().__init__()
        self.session = session
        self.source = session.source
        self.connection = self.source.con
        self._reading = False

    def compose(self) -> ComposeResult:
        tables = [(Content(name), name) for name, meta in self.source.datasets.items()
                  if meta.get('kind') in {'table', 'partitioned table', 'materialized view'}]
        with Vertical():
            yield Static('PostgreSQL workload and index evidence')
            yield Select(tables, prompt='Optional table for index review', id='workload-table')
            yield DraftTextArea('', id='workload-sql', tab_behavior='focus', tooltip='Optional: one native query you approve for a local estimate.')
            with Horizontal(id='workload-actions'):
                yield Button('Read counters', id='workload-read', compact=True,
                             tooltip='Read existing statistics once for this role/database. No SQL text or provider request.')
                yield Button('Read + estimate', id='workload-plan', compact=True, disabled=True,
                             tooltip='Refresh counters and plan this exact query without executing it. Planning may evaluate immutable functions.')
                yield Button('Close', id='workload-close', compact=True)
            yield DraftTextArea('No evidence collected.', id='workload-output', read_only=True, tab_behavior='focus')

    def on_mount(self) -> None:
        self.query_one('#workload-sql', TextArea).border_title = 'Optional statement to estimate'
        self.query_one('#workload-output', TextArea).border_title = 'Local evidence'

    def _target_current(self) -> bool:
        return self.session.source is self.source and self.connection is not None and self.source.con is self.connection

    @on(Select.Changed, '#workload-table')
    @on(TextArea.Changed, '#workload-sql')
    def _input_changed(self) -> None:
        if not self._reading:
            self.query_one('#workload-output', TextArea).load_text('No evidence collected for this selection.')
            self.query_one('#workload-plan', Button).disabled = not self.query_one('#workload-sql', TextArea).text.strip()

    @on(Button.Pressed, '#workload-read')
    @on(Button.Pressed, '#workload-plan')
    async def _read(self, event: Button.Pressed) -> None:
        output = self.query_one('#workload-output', TextArea)
        if self.session.busy or self._reading:
            output.load_text('Connection is busy; no evidence was read.')
            return
        if not self._target_current():
            output.load_text('Target changed. Reopen workload review on the intended connection.')
            return
        editor = self.query_one('#workload-sql', TextArea)
        selected = self.query_one('#workload-table', Select).value
        approved = editor.text if event.button.id == 'workload-plan' else None
        if approved is not None and not approved.strip():
            return
        table = selected if isinstance(selected, str) else None
        self._reading = True
        self.session.busy = 'Workload review running'
        self.query_one('#workload-read', Button).disabled = True
        self.query_one('#workload-plan', Button).disabled = True
        output.load_text('Reading PostgreSQL evidence...')
        try:
            timeout = self.session.query_timeout(self.source)
            def read():
                if not self._target_current():
                    raise EngineError('Target changed; no evidence was read')
                return collect_workload(self.source, table, approved_sql=approved, timeout=timeout)
            evidence = await asyncio.to_thread(read)
            text = format_evidence(evidence)
        except EngineError as exc:
            text = str(exc)
        except Exception:
            text = 'Workload evidence unavailable.'
        finally:
            self._reading = False
            self.session.busy = ''
        if not self.is_mounted:
            return
        self.query_one('#workload-read', Button).disabled = False
        self.query_one('#workload-plan', Button).disabled = not editor.text.strip()
        if not self._target_current():
            text = 'Target changed; evidence discarded.'
        elif self.query_one('#workload-table', Select).value != selected or approved is not None and editor.text != approved:
            text = 'Selection changed; evidence discarded.'
        output.load_text(text)

    @on(Button.Pressed, '#workload-close')
    def action_close(self) -> None:
        if not self._reading:
            self.dismiss()
