"""Shared Problems list for the output dock, dbt explorer and function editor."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static, TabbedContent
from textual.widgets.option_list import Option

from datapug.dbt_analysis import DbtAnalysis, Diagnostic
from datapug.dbt_files import file_revision

if TYPE_CHECKING:
    from datapug.project_tools import ToolReport
    from .app import DataPugApp
    from .dbt_authoring import _Site


_PAGE = 100


@dataclass(frozen=True)
class _Lint:
    path: str
    revision: str
    start: int | None
    label: str


@dataclass(frozen=True)
class _Checked:
    revision: str
    checked: bool
    note: str
    findings: tuple[_Lint, ...]


class ProblemsDock(Vertical):
    """A keyboard-first, paged view of the active Problems scope."""

    DEFAULT_CSS = """
    ProblemsDock { height: 1fr; padding: 0; }
    ProblemsDock > Static { height: auto; }
    ProblemsDock > Horizontal { height: auto; }
    ProblemsDock Button { min-width: 3; width: auto; }
    ProblemsDock OptionList { height: 1fr; }
    """
    BINDINGS = [Binding('n', 'next_issue', 'Next issue'), Binding('p', 'previous_issue', 'Previous issue'),
                Binding('f', 'fix', 'Quick fix'), Binding('s', 'scope', 'Change scope')]

    def __init__(self, ide: DataPugApp, *, list_id: str = 'problems-output-list') -> None:
        super().__init__()
        self.ide = ide
        self.list_id = list_id

    @property
    def owner(self) -> ProblemsPanel:
        return self.ide.query_one(ProblemsPanel)

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield Button('Current file', name='scope', classes='problem-scope', compact=True,
                         tooltip='Switch between current file and explicitly checked project files')
            yield Button('Prev', name='previous_issue', compact=True, tooltip='Jump to previous issue')
            yield Button('Next', name='next_issue', compact=True, tooltip='Jump to next issue')
            yield Button('Fix', name='fix', compact=True, tooltip='Apply the selected single-edit quick fix')
        yield Static('Not analyzed', markup=False)
        yield OptionList(id=self.list_id, markup=False)

    def draw(self) -> None:
        owner = self.owner
        rows = owner.rows
        selected = min(owner.selected, max(0, len(rows) - 1))
        first = selected // _PAGE * _PAGE
        end = min(first + _PAGE, len(rows))
        options = [Option('Previous page', id='previous')] if first else []
        for i in range(first, end):
            row = rows[i]
            if isinstance(row, Diagnostic):
                label = owner.label_diagnostic(row)
                if row.replacement is not None:
                    label.append('  [Fix: remove extra closing parenthesis]')
            else:
                label = Text(row.label if isinstance(row, _Lint) else row)
            options.append(Option(label, id=str(i)))
        if end < len(rows):
            options.append(Option('Next page', id='next'))
        listing = self.query_one(OptionList)
        listing.set_options(options)
        if rows:
            listing.highlighted = int(bool(first)) + selected - first
        status = owner.status
        if len(rows) > _PAGE:
            status += f' · {first + 1}–{end} of {len(rows)}'
        self.query_one(Static).update(status)
        scope = self.query_one('.problem-scope', Button)
        scope.label = 'Project' if owner.project else 'Current file'
        scope.disabled = not owner.project_available
        self.update_fix()

    def selected_index(self) -> int | None:
        listing = self.query_one(OptionList)
        index = listing.highlighted
        if index is not None and index < listing.option_count:
            key = listing.get_option_at_index(index).id
            if key and key.isdecimal():
                return int(key)
        return None

    def update_fix(self) -> None:
        index = self.selected_index()
        rows = self.owner.rows
        row = rows[index] if index is not None and index < len(rows) else None
        for button in self.query(Button):
            if button.name == 'fix':
                button.disabled = not (isinstance(row, Diagnostic) and row.replacement is not None
                                       and not self.ide.active_sql_editor().read_only)

    @on(OptionList.OptionHighlighted)
    def _highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.has_focus and event.option_index == event.option_list.highlighted:
            if (index := self.selected_index()) is not None:
                self.owner.selected = index
            self.update_fix()

    @on(OptionList.OptionSelected)
    def _jump(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        listing = event.option_list
        if (event.option_index >= listing.option_count or
                listing.get_option_at_index(event.option_index) is not event.option):
            return  # A publication replaced this row before its message was delivered.
        owner = self.owner
        if event.option_id in ('previous', 'next'):
            first = owner.selected // _PAGE * _PAGE
            owner.select(first + (_PAGE if event.option_id == 'next' else -_PAGE))
        elif (index := self.selected_index()) is not None:
            owner.select(index, redraw=False)
            owner.activate()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.name == 'scope':
            self.action_scope()
        elif event.button.name == 'previous_issue':
            self.action_previous_issue()
        elif event.button.name == 'next_issue':
            self.action_next_issue()
        elif event.button.name == 'fix':
            self.action_fix()

    def action_scope(self) -> None:
        self.owner.change_scope()
        self.query_one(OptionList).focus()

    def action_next_issue(self) -> None:
        self.owner.step(1)

    def action_previous_issue(self) -> None:
        self.owner.step(-1)

    def action_fix(self) -> None:
        self.owner.quick_fix()


class _FunctionProblems(ModalScreen):
    BINDINGS = [Binding('escape', 'close', 'Close', priority=True)]
    DEFAULT_CSS = """
    _FunctionProblems { align: center middle; }
    _FunctionProblems ProblemsDock { width: 92%; height: 80%; border: thick $primary; background: $surface; }
    """

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__()
        self.view = ProblemsDock(ide, list_id='function-problems-list')
        self.origin_screen = ide.screen
        self.origin_focus = ide.focused or ide.active_sql_editor()
        self.origin_site = ide.dbt_authoring._site()

    def compose(self) -> ComposeResult:
        yield self.view

    def on_mount(self) -> None:
        self.view.draw()
        self.view.query_one(OptionList).focus()

    def action_close(self) -> None:
        self.dismiss()
        self.view.ide.call_after_refresh(self._restore_cancelled_focus)

    def _restore_cancelled_focus(self) -> None:
        ide = self.view.ide
        focus = self.origin_focus
        if (ide.screen is self.origin_screen and ide.function_mode and self.origin_site is not None
                and ide.dbt_authoring._site() == self.origin_site and focus.is_mounted and focus.is_on_screen):
            self.origin_screen.set_focus(focus, scroll_visible=False)


class ProblemsPanel(ProblemsDock):
    """Holds one live revision and the last explicitly inspected project scope."""

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__(ide, list_id='dbt-problems-list')
        self.diagnostics: tuple[Diagnostic, ...] = ()
        self.site: _Site | None = None
        self._notes: tuple[str, ...] = ()
        self._live_status = 'Not analyzed'
        self._report_scope: tuple | None = None
        self._files: dict[str, _Checked] = {}
        self._project_rows: tuple[_Lint | str, ...] = ()
        self._project_status = 'Project not analyzed · No explicit check in this workspace'
        self._current_file: _Checked | None = None
        self.project = False
        self.selected = 0
        self._positions = [0, 0]
        self._document = None
        self.rows: tuple[Diagnostic | _Lint | str, ...] = ()
        self.status = self._live_status

    @property
    def owner(self) -> ProblemsPanel:
        return self

    @property
    def project_available(self) -> bool:
        return bool(not self.ide.function_mode and self.ide.session.dbt_enabled and self.ide.session.dbt_project_dir)

    def _project_scope(self) -> tuple | None:
        if not self.ide.session.dbt_enabled or not self.ide.session.dbt_project_dir:
            return None
        return self.ide._workspace_key, self.ide.session.dbt_project_dir, id(self.ide.session.source)

    def clear(self, message: str) -> None:
        self.site = self._current_file = None
        self.diagnostics = self._notes = ()
        self._live_status = message if message.startswith('Checking') else 'Not analyzed · ' + message
        self._update()

    def publish(self, site: _Site, analysis: DbtAnalysis, index_notes: tuple[str, ...]) -> None:
        self.site = site
        document = (site.workspace, site.page, site.source_identity, site.path)
        if document != self._document:
            self._document = document
            self._positions[0] = 0
            if not self.project:
                self.selected = 0
        self.diagnostics = analysis.diagnostics
        self._notes = tuple(f'dbt index  {note}' for note in index_notes)
        status = analysis.coverage_note
        if not site.path:
            status = 'Not analyzed: no supported draft.'
        elif not status:
            status = f'{len(self.diagnostics)} offline diagnostic(s)'
        if self._notes:
            status += ' · Partial project metadata; see index notes'
        if cache := self.ide.session.schema_cache_info(site.source_id):
            status += f' · {cache}'
        self._live_status = status
        self._match_file()
        self._update()

    def _match_file(self) -> None:
        site = self.site
        self._current_file = (self._files.get(site.path) if site and site.linked and self._report_scope is not None
                              and self._report_scope == (site.workspace, site.home, site.source_identity) else None)

    def set_project_report(self, workspace: str, home: str, report: ToolReport) -> None:
        scope = self._project_scope()
        if not self.project_available or scope is None or scope[:2] != (workspace, home) or report.tool != 'sqlfluff':
            return
        files = {}
        rows: list[_Lint | str] = []
        for item in report.files:
            findings = []
            for f in item.findings:
                loc = f':{f.line}:{f.column}' if f.line is not None and f.column is not None else ''
                severity = 'warning' if f.warning else 'error'
                label = f'{item.path}{loc} SQLFluff {f.code} {severity}  {f.description}'
                findings.append(_Lint(item.path, item.before.revision, f.start, label))
            files[item.path] = _Checked(item.before.revision, item.checked, item.note, tuple(findings))
            rows.extend(findings)
            if not item.checked:
                rows.append(f'{item.path} · Not analyzed: {item.note or "skipped by project tool"}')
            elif not findings:
                rows.append(f'{item.path} · No SQLFluff findings')
        self._project_rows = tuple(rows)
        checked = sum(file.checked for file in files.values())
        self._project_status = f'Explicit project check · Cached SQLFluff results · {checked}/{len(files)} files checked'
        self._files, self._report_scope = files, scope
        self._match_file()
        self._update()

    def _update(self) -> None:
        if self._report_scope != self._project_scope():
            self._files.clear()
            self._project_rows = ()
            self._project_status = 'Project not analyzed · No explicit check in this workspace'
            self._report_scope = self._current_file = None
        if self.project and not self.project_available:
            self.project = False
            self.selected = self._positions[0]
        if self.project:
            self.rows = self._project_rows
            self.status = self._project_status
        else:
            self.rows = self.diagnostics + self._notes
            self.status = 'Current file · ' + self._live_status
            file = self._current_file
            if file is not None and self.site is not None:
                if not file.checked:
                    self.status += f' · SQLFluff not analyzed: {file.note or "skipped"}'
                elif file_revision(self.site.text) == file.revision:
                    self.rows += file.findings
                    self.status += f' · Cached SQLFluff: {len(file.findings)} finding(s)'
                else:
                    self.status += ' · Cached SQLFluff is stale; recheck this draft'
        if self.rows:
            self.selected = min(self.selected, len(self.rows) - 1)
        label = f'Problems ({len(self.rows)})' if self.rows else 'Problems'
        self.ide.query_one('#dbt-panels', TabbedContent).get_tab('dbt-panel-problems').label = label
        self._redraw()

    def _redraw(self) -> None:
        for view in self.ide.query(ProblemsDock):
            if view.is_mounted:
                view.draw()
        if isinstance(self.ide.screen, _FunctionProblems) and self.ide.screen.view.is_mounted:
            self.ide.screen.view.draw()

    def change_scope(self) -> None:
        if not self.project_available:
            return
        self._positions[self.project] = self.selected
        self.project = not self.project
        self.selected = self._positions[self.project]
        self._update()

    def select(self, index: int, *, redraw: bool = True) -> None:
        self.selected = max(0, min(index, len(self.rows) - 1))
        if redraw:
            self._redraw()

    def label_diagnostic(self, row: Diagnostic) -> Text:
        from .dbt_authoring import _diagnostic_label
        return _diagnostic_label(self.ide, row)

    def open_surface(self) -> None:
        ide = self.ide
        if ide._modal_open():
            return
        if ide.function_mode:
            ide.push_screen(_FunctionProblems(ide))
        elif ide.session.dbt_enabled and ide.size.width >= 140:
            ide.show_dbt_explorer('dbt-panel-problems')
            self.draw()
        else:
            tabs = ide.query_one('#result-tabs', TabbedContent)
            tabs.show_tab('tab-problems')
            tabs.active = 'tab-problems'
            ide._fit_result_tabs()
            tabs.get_pane('tab-problems').query_one(ProblemsDock).draw()
            ide.workspace_layout.show_output()
            ide.query_one('#problems-output-list', OptionList).focus()

    def step(self, direction: int) -> None:
        for delta in range(1, len(self.rows) + 1):
            index = (self.selected + direction * delta) % len(self.rows)
            row = self.rows[index]
            if isinstance(row, Diagnostic) or isinstance(row, _Lint) and row.start is not None:
                self.select(index)
                self.activate()
                return

    def quick_fix(self) -> None:
        self.activate(fix=True)

    def activate(self, *, fix: bool = False) -> None:
        if not 0 <= self.selected < len(self.rows):
            return
        row, site = self.rows[self.selected], self.site
        if isinstance(row, str):
            return
        if fix and (not isinstance(row, Diagnostic) or row.replacement is None):
            self.ide.notify('No single-edit fix for this issue.')
            return
        if isinstance(self.ide.screen, _FunctionProblems):
            self.ide.screen.dismiss()
            self.ide.call_after_refresh(self._apply, row, site, fix)
        elif not self.ide._modal_open():
            self._apply(row, site, fix)

    def _apply(self, row: Diagnostic | _Lint, site: _Site | None, fix: bool) -> None:
        ide = self.ide
        if ide._modal_open():
            return
        if isinstance(row, _Lint):
            file = self._files.get(row.path)
            if (not self.project_available or self._project_scope() != self._report_scope
                    or file is None or not file.checked or row not in file.findings):
                return
            if row.start is None:
                ide.notify('No verified authored location for this finding.')
                return
            home = ide.session.dbt_project_dir
            link = ide._dbt_file or {}
            if (link.get('project_dir'), link.get('path')) != (home, row.path):
                ide.open_dbt_file(home, row.path)
            editor = ide.active_sql_editor()
            link = ide._dbt_file or {}
            if ((link.get('project_dir'), link.get('path')) != (home, row.path)
                    or file_revision(editor.text) != row.revision or not 0 <= row.start <= len(editor.text)):
                ide.notify('Finding is stale or not in the authored view; recheck the file.')
                return
            start, end = row.start, min(row.start + 1, len(editor.text))
        else:
            if site is None or self.site is not site or not ide.dbt_authoring.current or row not in self.diagnostics:
                ide.notify('Draft changed; wait for the current diagnostics.')
                return
            editor = ide.active_sql_editor()
            start, end = row.start, row.end
            if not 0 <= start <= end <= len(site.text):
                return
            if fix:
                if editor.read_only or row.replacement is None:
                    return
                doc = editor.document
                editor.history.checkpoint()
                editor.replace(row.replacement, doc.get_location_from_index(start), doc.get_location_from_index(end))
                editor.history.checkpoint()
                end = start
        ide.workspace_layout.show_editor()
        if not ide.function_mode:
            ide.focus_raw_editor()
        if end > start:
            editor.reveal_relation_definition((start, end))
        else:
            editor.focus()
            editor.move_cursor(editor.document.get_location_from_index(start), center=True)
