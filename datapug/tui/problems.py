"""Shared Problems list for the output dock, dbt explorer and function editor."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.widgets import Button, OptionList, Static, TabbedContent
from textual.widgets.option_list import Option
from textual.widgets.text_area import Document

from typing import TYPE_CHECKING, Any

from datapug.diagnostics import Diagnostic, IndexNote
from datapug.fs import file_revision

if TYPE_CHECKING:
    from .app import DataPugApp

DbtAnalysis = Any
ToolReport = Any
_Site = Any


_PAGE = 100


@dataclass(frozen=True)
class _ReportRow:
    path: str
    revision: str
    start: int | None
    end: int | None
    label: str
    kind: str = 'finding'


@dataclass(frozen=True)
class _WorkspaceActionRow:
    kind: str
    home: str
    label: str
    action_label: str = ''


@dataclass(frozen=True)
class _Checked:
    revision: str
    checked: bool
    note: str
    rows: tuple[_ReportRow, ...]


def _removes_parenthesis(row: Diagnostic, site: _Site) -> bool:
    return (row.replacement == '' and row.end == row.start + 1
            and 0 <= row.start < len(site.text) and site.text[row.start] == ')')


def _preview(sql: str, start: int, width: int, *, inline: bool) -> Text:
    """Keep the deletion visible even at the end of a long, wide-character line."""
    if inline:
        width = (width - 2) // 2
    left = sql[max(0, start - width):start].replace('\r', '\n').split('\n')[-1]
    right = sql[start + 1:start + 1 + width].replace('\r', '\n').split('\n')[0]
    prefix = Text(left.expandtabs(4)[::-1])
    prefix.truncate(max(1, width - 3 - min(8, len(right))), overflow='ellipsis')
    suffix = Text(right.expandtabs(4))
    suffix.truncate(max(1, width - 3 - prefix.cell_len), overflow='ellipsis')
    before = prefix.plain[::-1]
    return Text.assemble(('− ', 'bold red'), before, (')', 'bold reverse'), suffix,
                         ('  + ' if inline else '\n+ ', 'bold green'), before, suffix)


class ProblemsDock(Vertical):
    """A keyboard-first, paged view of the active Problems scope."""

    DEFAULT_CSS = """
    ProblemsDock { height: 1fr; padding: 0; }
    ProblemsDock > Horizontal { height: 1; background: $panel; }
    ProblemsDock .problem-count { width: auto; margin-right: 1; text-style: bold; }
    ProblemsDock .problem-context { width: 1fr; height: 1; text-align: center; color: $text-muted;
        text-wrap: nowrap; text-overflow: ellipsis; }
    ProblemsDock .problem-status { color: $text-muted; max-height: 3; }
    ProblemsDock.with-rows .problem-status { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    ProblemsDock Button { min-width: 3; width: auto; padding: 0 1; line-pad: initial; }
    ProblemsDock OptionList { height: auto; min-height: 1; scrollbar-size-vertical: 1; }
    """
    BINDINGS = [Binding('n', 'next_issue', 'Next issue'), Binding('p', 'previous_issue', 'Previous issue'),
                Binding('s', 'scope', 'Change scope'), Binding('f', 'fix', 'Remove extra )', show=False),
                Binding('shift+f', 'request_fix', 'Ask AI', show=False)]

    def __init__(self, ide: DataPugApp, *, list_id: str = 'problems-output-list', **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.ide = ide
        self.list_id = list_id

    @property
    def owner(self) -> ProblemsPanel:
        return self.ide.query_one(ProblemsPanel)

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield Static('Problems', classes='problem-count', markup=False)
            yield Button('Current file', name='scope', classes='problem-scope', compact=True,
                         tooltip='Switch between current file and explicitly checked project files (S)')
            yield Static(classes='problem-context', markup=False)
            yield Button('P Prev', name='previous_issue', compact=True, tooltip='Jump to previous issue (P)')
            yield Button('N Next', name='next_issue', compact=True, tooltip='Jump to next issue (N)')
        yield _ProblemList(id=self.list_id, markup=False, compact=True)
        yield Static(classes='problem-actions', markup=False)
        yield Static('Not analyzed', classes='problem-status', markup=False)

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
                if owner.site and _removes_parenthesis(row, owner.site):
                    line, col = self.ide.active_sql_editor().dbt_diagnostic_location(row.start)
                    label = Text.assemble((f'{line + 1}:{col + 1}', 'bold'), ' Extra closing parenthesis')
                else:
                    label = owner.label_diagnostic(row)
            elif isinstance(row, _WorkspaceActionRow):
                parts: list[str | tuple[str, str | Style]] = [('Workspace', 'bold'), '  ', row.label]
                if row.action_label:
                    parts.extend(('  ', (row.action_label, _ProblemList.ACTION_STYLE)))
                label = Text.assemble(*parts)
            else:
                label = Text(row.label)
            options.append(Option(label, id=str(i)))
        if end < len(rows):
            options.append(Option('Next page', id='next'))
        listing = self.query_one(_ProblemList)
        self._page_start = first
        listing.publication += 1
        listing.set_options(options)
        if rows:
            listing.highlighted = int(bool(first)) + selected - first
        status = owner.status.removeprefix('Current file · ')
        if len(rows) > _PAGE:
            status += f' · {first + 1}–{end} of {len(rows)}'
        summary = self.query_one('.problem-status', Static)
        summary.update(status)
        summary.tooltip = self.query_one('.problem-context').tooltip = Text(status)
        self._layout_controls()

    def on_resize(self) -> None:
        self._layout_controls()

    def _layout_controls(self) -> None:
        owner = self.owner
        width, height = self.size
        self.set_class(bool(owner.rows), 'with-rows')
        self.query_one(Horizontal).display = height >= (3 if width >= 48 else 4) or not owner.rows
        self.query_one('.problem-count', Static).update(f'Problems {owner.issue_count:,}')
        scope = self.query_one('.problem-scope', Button)
        current = 'Current file' if width >= 36 else 'File'
        scope.label = ('S ' if owner.project_available else '') + ('Project' if owner.project else current)
        scope.disabled = not owner.project_available
        for button in self.query(Button):
            if button.name in ('previous_issue', 'next_issue'):
                name = 'P Prev' if button.name == 'previous_issue' else 'N Next'
                button.label = name if width >= 48 else name[0]
                button.disabled = not owner.issue_count
                button.display = width >= 29 and bool(owner.issue_count)
        self.update_fix()

    def selected_index(self) -> int | None:
        listing = self.query_one(OptionList)
        index = listing.highlighted
        if index is not None and index < listing.option_count:
            key = listing.get_option_at_index(index).id
            if key and key.isdecimal():
                return int(key)
        return None

    @on(events.DescendantFocus, 'OptionList')
    @on(events.DescendantBlur, 'OptionList')
    def _list_focus_changed(self) -> None:
        self.update_fix()

    def update_fix(self) -> None:
        listing = self.query_one(_ProblemList)
        actions = self.query_one('.problem-actions', Static)
        owner, index = self.owner, self.selected_index()
        width, height = self.size
        status = self.query_one('.problem-status', Static)
        status.display = not owner.rows or height >= 8
        # Keep coverage discoverable in a short split without spending an issue row on it.
        hints = []
        if not status.display:
            coverage = str(status.content).partition(':')[0]
            if coverage in ('Partial', 'Not analyzed'):
                hints.append(coverage)
            elif 'Cached SQLFluff' in owner.status:
                hints.append('Cached SQLFluff')
        if listing.has_focus and listing.option_count and width >= 55:
            hints.append('↑↓ select · Enter open' if width >= 76 else 'Enter open')
        self.query_one('.problem-context', Static).update(' · '.join(hints))

        available = height - int(self.query_one(Horizontal).display) - int(status.display)
        text = Text()
        if index is not None and owner.can_request_fix(index):
            row = owner.rows[index]
            target = {'problem_publication': listing.publication, 'option': listing.highlighted}

            def link(command: str) -> Style:
                return Style(bold=True, underline=True, meta={**target, 'problem_command': command})

            ask = 'Shift+F Ask AI' if listing.has_focus else 'Ask AI'
            provider = 'Uses provider' if width >= 29 else 'Provider'
            gap = 2
            if isinstance(row, Diagnostic) and owner.site and owner.can_edit(row):
                # At five lines, put the diff and commands on one line each, not the issues.
                stacked = available >= 5 or width < 48
                commands = 2 if stacked else 1
                reserve = min(2, listing.option_count) if available >= commands + 3 else 1
                lines = available - commands - reserve
                if lines > 0:
                    text.append(_preview(owner.site.text, row.start, width, inline=lines == 1)).append('\n')
                compact = not stacked and width < 66
                local = 'Remove )' if compact or width < 23 else 'Remove extra )'
                edit = ('F ' if listing.has_focus else '') + local
                text.append(edit, link('edit'))
                text.append('  Local · Undoable' if not compact and width >= 34 else '  Local', 'dim')
                text.append('\n' if stacked else '   ')
                if stacked and width >= 31:
                    gap += len(edit) - len(ask)
                if compact:
                    provider = 'Provider'
            text.append(ask, link('ask'))
            text.append(' ' * gap + provider, 'dim')
            if ((isinstance(row, _ReportRow) and row.kind == 'skipped')
                    or (isinstance(row, IndexNote) and not row.path)
                    or (isinstance(row, Diagnostic) and self.ide.active_sql_editor().read_only)):
                text.append(' · Advice only' if width >= 43 else '\nAdvice only', 'dim')
        elif index is not None and owner.is_issue(index):
            text.append('Stale · Recheck the source')
        actions.update(text)
        actions.display = bool(text) and available > 1
        action_lines = text.plain.count('\n') + 1 if actions.display else 0
        listing.styles.max_height = max(1, available - action_lines)

    @on(events.Click, '.problem-actions')
    def _click_action(self, event: events.Click) -> None:
        event.stop()
        listing = self.query_one(_ProblemList)
        meta = event.style.meta
        if meta.get('problem_publication') != listing.publication:
            return
        # Capture the painted option, not a highlight that may already have moved.
        if meta.get('problem_command') == 'edit':
            listing.request(meta['option'], listing.EditRequested)
        elif meta.get('problem_command') == 'ask':
            listing.request(meta['option'], listing.FixRequested)

    @on(OptionList.OptionHighlighted)
    def _highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_index == event.option_list.highlighted and self._current_option(event):
            if event.option_list.has_focus and event.option_id and event.option_id.isdecimal():
                self.owner.selected = int(event.option_id)
            self.update_fix()

    @staticmethod
    def _current_option(event: OptionList.OptionMessage) -> bool:
        listing = event.option_list
        return (0 <= event.option_index < listing.option_count
                and listing.get_option_at_index(event.option_index) is event.option)

    @on(OptionList.OptionSelected)
    def _jump(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if not self._current_option(event):
            return
        owner = self.owner
        key = event.option_id
        if key in ('previous', 'next'):
            owner.select(self._page_start + (_PAGE if key == 'next' else -_PAGE))
        elif key and key.isdecimal():
            index = int(key)
            owner.select(index, redraw=False)
            owner.activate(fix=isinstance(event, _ProblemList.EditRequested),
                           ai=isinstance(event, _ProblemList.FixRequested),
                           action=isinstance(event, _ProblemList.ActionRequested))

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.name == 'scope':
            self.action_scope()
        elif event.button.name == 'previous_issue':
            self.action_previous_issue()
        elif event.button.name == 'next_issue':
            self.action_next_issue()

    def action_scope(self) -> None:
        self.owner.change_scope()
        self.query_one(OptionList).focus()

    def action_next_issue(self) -> None:
        self.owner.step(1)

    def action_previous_issue(self) -> None:
        self.owner.step(-1)

    def action_fix(self) -> None:
        listing = self.query_one(_ProblemList)
        if listing.has_focus:
            listing.request(listing.highlighted, listing.EditRequested)

    def action_request_fix(self) -> None:
        listing = self.query_one(_ProblemList)
        if listing.has_focus:
            listing.request(listing.highlighted, listing.FixRequested)


class _ProblemList(OptionList):
    """One keyboard stop for navigation and the selected problem's actions."""

    ACTION_STYLE = Style(bold=True, underline=True, meta={'problem_action': True})
    publication = 0

    class EditRequested(OptionList.OptionSelected):
        """Apply the previewed local edit on this exact option."""

    class FixRequested(OptionList.OptionSelected):
        """Select this exact option for AI review instead of navigation."""

    class ActionRequested(OptionList.OptionSelected):
        """Invoke this option's inline workspace action link."""

    def _get_left_gutter_width(self) -> int:
        return 2

    def render_line(self, y: int) -> Strip:
        row = super().render_line(y)
        line = self.scroll_offset.y + y
        if line < len(self._lines):
            index, offset = self._lines[line]
            mark = '› ' if index == self.highlighted and (not offset or y == 0) else '  '
            row = Strip([Segment(mark, Style(bold=True, meta={'option': index}))]) + row
        # A queued click carries the painted page, not merely a reusable row number.
        return row.apply_meta({'problem_publication': self.publication})

    def on_resize(self) -> None:
        # The preview changes the space left for the list as the selection moves.
        self.call_after_refresh(self.scroll_to_highlight)

    def on_click(self, event: events.Click) -> None:
        event.prevent_default()  # Don't also trigger OptionList's ordinary selection.
        event.stop()
        meta = event.style.meta
        index = meta.get('option')
        if meta.get('problem_publication') != self.publication or index is None:
            return
        self.highlighted = index
        if meta.get('problem_action'):
            self.request(index, self.ActionRequested)
        else:
            self.action_select()

    def request(self, index: int | None, message: type[OptionList.OptionSelected]) -> None:
        if index is not None:
            option = self.get_option_at_index(index)
            if option.id and option.id.isdecimal():
                self.post_message(message(self, option, index))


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


class _ProblemResolution(ModalScreen[str | None]):
    BINDINGS = [Binding('escape', 'close', 'Close')]
    DEFAULT_CSS = '''
    _ProblemResolution { align: center middle; }
    _ProblemResolution > Vertical { width: 80; max-width: 96%; height: auto; max-height: 90%;
        overflow-y: auto; padding: 1 2; border: thick $primary; background: $surface; }
    _ProblemResolution Static { height: auto; margin-bottom: 1; }
    _ProblemResolution Button { height: 1; width: auto; min-width: 6; }
    '''

    def __init__(self, label: str, detail: str, actions: tuple[tuple[str, str], ...]) -> None:
        super().__init__()
        self.label, self.detail, self.actions = label, detail, actions

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(self.label, markup=False)
            yield Static(self.detail, markup=False)
            for name, label in self.actions:
                yield Button(label, id=f'problem-{name}', name=name, compact=True)
            yield Button('Close', name='close', compact=True)

    @on(Button.Pressed)
    def _choose(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.name)

    def action_close(self) -> None:
        self.dismiss(None)


class ProblemsPanel(ProblemsDock):
    """Holds one live revision and the last explicitly inspected project scope."""

    def __init__(self, ide: DataPugApp, **kwargs: Any) -> None:
        super().__init__(ide, list_id='dbt-problems-list', **kwargs)
        self.diagnostics: tuple[Diagnostic, ...] = ()
        self.site: _Site | None = None
        self._notes: tuple[IndexNote, ...] = ()
        self._live_status = 'Not analyzed'
        self._report_scope: tuple | None = None
        self._files: dict[str, _Checked] = {}
        self._project_rows: tuple[_ReportRow, ...] = ()
        self._project_status = 'Project not analyzed · No explicit check in this workspace'
        self._current_file: _Checked | None = None
        self.project = False
        self.selected = 0
        self.issue_count = 0
        self._positions = [0, 0]
        self._document = None
        self.rows: tuple[Diagnostic | _ReportRow | IndexNote | _WorkspaceActionRow, ...] = ()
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

    def publish(self, site: _Site, analysis: DbtAnalysis, index_notes: tuple[IndexNote, ...]) -> None:
        self.site = site
        document = (site.workspace, site.page, site.source_identity, site.path)
        if document != self._document:
            self._document = document
            self._positions[0] = 0
            if not self.project:
                self.selected = 0
        self.diagnostics = analysis.diagnostics
        self._notes = index_notes
        status = analysis.coverage_note
        if not site.path:
            status = 'Not analyzed: no supported draft.'
        elif not status:
            count = len(self.diagnostics)
            status = f'{count} offline diagnostic' + ('' if count == 1 else 's')
        # Permission changes need not publish another diagnostic revision.
        self.watch(self.ide.active_sql_editor(), 'read_only', self._redraw, init=False)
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
        if (not self.project_available or scope is None or scope[:2] != (workspace, home)
                or report.root != Path(home) or report.tool != 'sqlfluff'):
            return
        files = {}
        rows: list[_ReportRow] = []
        for item in report.files:
            findings = []
            for f in item.findings:
                loc = f':{f.line}:{f.column}' if f.line is not None and f.column is not None else ''
                severity = 'warning' if f.warning else 'error'
                label = f'{item.path}{loc} SQLFluff {f.code} {severity}  {f.description}'
                findings.append(_ReportRow(item.path, item.before.revision, f.start, f.end, label))
            if not item.checked or not findings:
                status = f'Not analyzed: {item.note or "skipped by project tool"}' if not item.checked else 'No SQLFluff findings'
                findings.append(_ReportRow(item.path, item.before.revision, None, None, f'{item.path} · {status}',
                                           'skipped' if not item.checked else 'clean'))
            files[item.path] = _Checked(item.before.revision, item.checked, item.note, tuple(findings))
            rows.extend(findings)
        self._project_rows = tuple(rows)
        checked = sum(file.checked for file in files.values())
        self._project_status = f'Explicit project check · Cached SQLFluff results · {checked}/{len(files)} files checked'
        self._files, self._report_scope = files, scope
        self._match_file()
        self._update()

    def _workspace_rows(self) -> tuple[_WorkspaceActionRow, ...]:
        if self.ide.function_mode or not self.ide.session.dbt_enabled:
            return ()
        home = self.ide._dbt_home or self.ide.session.dbt_project_dir
        if not home:
            return ()
        issue = self.ide.diff_controller.missing_git_problem(home)
        if issue is None:
            return ()
        kind, home_key = issue
        if kind == 'no_repo':
            return (_WorkspaceActionRow(
                'init-git',
                home_key,
                'No Git repository found — initialize Git with .gitignore & initial commit',
                '[Initialize Git]',
            ),)
        if kind == 'no_git_cli':
            return (_WorkspaceActionRow(
                'missing-git-cli',
                home_key,
                'Git is not installed or not on PATH — install Git to enable Git diffs and Branch Compare',
            ),)
        return ()

    def refresh_workspace_problems(self) -> None:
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
        workspace_rows = self._workspace_rows()
        if self.project:
            self.rows = self._project_rows + workspace_rows
            self.status = self._project_status
        else:
            self.rows = workspace_rows + self.diagnostics + self._notes
            self.status = 'Current file · ' + self._live_status
            file = self._current_file
            if file is not None and self.site is not None:
                if file_revision(self.site.text) == file.revision:
                    findings = tuple(row for row in file.rows if row.kind != 'clean')
                    self.rows += findings
                    self.status += (f' · Cached SQLFluff: {len(findings)} finding(s)' if file.checked else
                                    f' · SQLFluff not analyzed: {file.note or "skipped"}')
                else:
                    self.status += ' · Cached SQLFluff is stale; recheck this draft'
        if self.rows:
            self.selected = min(self.selected, len(self.rows) - 1)
        self.issue_count = sum(self.is_issue(i) for i in range(len(self.rows)))
        label = f'Problems ({self.issue_count})' if self.issue_count else 'Problems'
        for panels in self.ide.query('#dbt-panels'):
            if isinstance(panels, TabbedContent):
                panels.get_tab('dbt-panel-problems').label = label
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
        editor = self.ide.active_sql_editor()
        line_no, col_no = editor.dbt_diagnostic_location(row.start)
        if row.line_only:
            last, _ = editor.dbt_diagnostic_location(max(row.start, row.end - 1))
            location = f"line {line_no + 1}" if last == line_no else f"lines {line_no + 1}–{last + 1}"
        else:
            location = f"{line_no + 1}:{col_no + 1}"
        prefix = f"{location} {row.source} {row.severity}"
        return Text.assemble((prefix, 'bold'), f"  {row.message}")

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
            ide._results_closed = False
            tabs.active = 'tab-problems'
            ide._fit_result_tabs()
            tabs.get_pane('tab-problems').query_one(ProblemsDock).draw()
            ide.workspace_layout.show_output()
            ide.query_one('#problems-output-list', OptionList).focus()

    def step(self, direction: int) -> None:
        for delta in range(1, len(self.rows) + 1):
            index = (self.selected + direction * delta) % len(self.rows)
            if self.is_issue(index):
                self.select(index)
                self.activate()
                return

    def is_issue(self, index: int) -> bool:
        """Stale findings remain navigable even when they cannot authorize actions."""
        if not 0 <= index < len(self.rows):
            return False
        row = self.rows[index]
        if isinstance(row, _WorkspaceActionRow):
            return False
        return not (isinstance(row, _ReportRow) and row.kind == 'clean')

    def can_request_fix(self, index: int) -> bool:
        if not self.is_issue(index):
            return False
        row = self.rows[index]
        if isinstance(row, _ReportRow):
            if not self.project_available or self._project_scope() != self._report_scope:
                return False
        elif self.site is None or not self.ide.dbt_authoring.current:
            return False
        if isinstance(row, Diagnostic):
            return self.site is not None and 0 <= row.start <= row.end <= len(self.site.text)
        if isinstance(row, (_ReportRow, IndexNote)) and row.path:
            # Don't open or read another file on highlight. Verify those on activation.
            link = self.ide._dbt_file or {}
            if (link.get('project_dir'), link.get('path')) == (self.ide.session.dbt_project_dir, row.path):
                return file_revision(self.ide.active_sql_editor().text) == row.revision
        return True

    def can_edit(self, row: Diagnostic) -> bool:
        return (self.site is not None and _removes_parenthesis(row, self.site)
                and not self.ide.active_sql_editor().read_only and self.ide.dbt_authoring.current)

    def activate(self, *, fix: bool = False, ai: bool = False, action: bool = False) -> None:
        if not 0 <= self.selected < len(self.rows):
            return
        row, site = self.rows[self.selected], self.site
        if ai and not self.can_request_fix(self.selected):
            return
        if fix and (not isinstance(row, Diagnostic) or not self.can_edit(row)):
            return
        if isinstance(self.ide.screen, _FunctionProblems):
            self.ide.screen.dismiss()
            self.ide.call_after_refresh(self._apply, row, site, fix, ai, action)
        elif not self.ide._modal_open():
            self._apply(row, site, fix, ai, action)

    def _apply(
        self,
        row: Diagnostic | _ReportRow | IndexNote | _WorkspaceActionRow,
        site: _Site | None,
        fix: bool,
        ai: bool = False,
        action: bool = False,
    ) -> None:
        ide = self.ide
        if ide._modal_open():
            return
        if isinstance(row, _WorkspaceActionRow):
            if row not in self._workspace_rows():
                return
            if row.kind == 'init-git':
                if action:
                    ide.diff_controller.initialize_git_now(row.home)
                else:
                    ide.diff_controller.open_init_git(
                        row.home,
                        reason='No Git repository found in this workspace.',
                    )
            elif row.kind == 'missing-git-cli':
                ide._set_status(row.label)
                ide.notify(row.label, title='Git Not Found', severity='warning', timeout=8)
            return
        if isinstance(row, _ReportRow):
            file = self._files.get(row.path)
            if (self.project_available and self._project_scope() == self._report_scope and file is not None
                    and any(item is row for item in file.rows)):
                self._open_file_problem(row, ai)
            return
        if site is None or self.site is not site or not ide.dbt_authoring.current:
            ide.notify('Draft changed; wait for the current diagnostics.')
            return
        if isinstance(row, IndexNote):
            if row not in self._notes:
                return
            if row.path:
                self._open_file_problem(row, ai)
            elif ai:
                ide.fix_problem(row.label, advice_only=True)
            else:
                self._resolution(row.label, 'Project-wide index finding; no authored location was reported.', tools=False)
            return
        if row not in self.diagnostics:
            return
        editor = ide.active_sql_editor()
        start, end = row.start, row.end
        if not 0 <= start <= end <= len(site.text):
            return
        label = self.label_diagnostic(row).plain if ai else ''
        if fix:
            if not self.can_edit(row):
                return
            doc = editor.document
            assert isinstance(doc, Document)
            editor.history.checkpoint()
            editor.replace('', doc.get_location_from_index(start), doc.get_location_from_index(end))
            editor.history.checkpoint()
            end = start
        self._reveal(start, end)
        if ai:
            if editor.read_only:
                ide.fix_problem(label, advice_only=True)
            else:
                ide.fix_problem(label)

    def open_index_note(self, note: IndexNote) -> None:
        self._apply(note, self.site, False)

    def _open_file_problem(self, row: _ReportRow | IndexNote, ai: bool) -> None:
        ide = self.ide
        home = ide.session.dbt_project_dir
        report = isinstance(row, _ReportRow)
        if report and row.kind == 'skipped' and ai:
            ide.fix_problem(row.label, advice_only=True)
            return
        link = ide._dbt_file or {}
        if (link.get('project_dir'), link.get('path')) != (home, row.path):
            ide.open_dbt_file(home, row.path)
        link = ide._dbt_file or {}
        editor = ide.active_sql_editor()
        if (link.get('project_dir'), link.get('path')) != (home, row.path) or file_revision(editor.text) != row.revision:
            self._resolution(row.label, 'This file changed, is unavailable, or is not in its authored view. '
                             'Recheck the current source before applying a fix.', tools=report, stale=True)
            return
        if report and row.kind == 'skipped':
            self._resolution(row.label, 'SQLFluff did not check this file. Review the tool settings and exclusions.', tools=True)
            return
        start = row.start
        end = row.end if report else None
        if start is None:
            ide.workspace_layout.show_editor()
            ide.focus_raw_editor()
            ide._set_status(row.label)
        else:
            end = min(start + 1, len(editor.text)) if end is None else end
            if not 0 <= start <= end <= len(editor.text):
                self._resolution(row.label, 'The reported position does not match this draft. Recheck the file.', tools=report, stale=True)
                return
            self._reveal(start, end)
        if ai and (not report or row.kind != 'clean'):
            if editor.read_only:
                ide.fix_problem(row.label, advice_only=True)
            else:
                ide.fix_problem(row.label)

    def _resolution(self, label: str, detail: str, *, tools: bool, stale: bool = False) -> None:
        ide, scope = self.ide, self._project_scope()
        if tools:
            actions = [('tools', 'Project SQL tools')]
        else:
            actions = [('refresh', 'Refresh project index'), ('config', 'Open dbt_project.yml')]
            if 'manifest.json' in label or 'Artifact ignored:' in label:
                actions.insert(0, ('compile', 'Review Compile Project'))
        if not stale:
            actions.append(('advice', 'Ask AI · Uses provider'))

        def choose(action: str | None) -> None:
            if not self.project_available or scope != self._project_scope():
                return
            if action == 'advice':
                ide.fix_problem(label, advice_only=True)
            elif action == 'tools':
                ide.action_dbt_project_tools()
            elif action == 'refresh':
                ide.dbt_authoring.invalidate()
            elif action == 'config':
                ide.open_dbt_file(ide.session.dbt_project_dir, 'dbt_project.yml')
            elif action == 'compile':
                ide.action_dbt_compile_project()

        ide.push_screen(_ProblemResolution(label, detail, tuple(actions)), choose)

    def _reveal(self, start: int, end: int) -> None:
        ide = self.ide
        editor = ide.active_sql_editor()
        ide.workspace_layout.show_editor()
        if not ide.function_mode:
            ide.focus_raw_editor()
        if end > start:
            editor.reveal_relation_definition((start, end))
        else:
            editor.focus()
            doc = editor.document
            assert isinstance(doc, Document)
            editor.move_cursor(doc.get_location_from_index(start), center=True)
