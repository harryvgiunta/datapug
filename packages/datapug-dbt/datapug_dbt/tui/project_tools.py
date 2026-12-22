"""Trust, review and publication for explicit project SQL tool runs."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Select, Static, TextArea

from datapug_dbt.dbt import DbtError
from datapug.git import file_diff
from datapug_dbt.project_tools import TOOLS, CheckedFile, ToolReport, apply_report, run_project_tool
from datapug.repo_formatting import RepoFormatConfig
from .dbt import DbtDialog
from .dbt_authoring import DbtProblems
from datapug.tui.editing import DraftTextArea

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


class RepoFormatterTrustScreen(DbtDialog):
    """One-time workspace trust prompt before running a repo's sqlfmt or SQLFluff CLI."""

    AUTO_FOCUS = "#fmt-trust-workspace"
    DEFAULT_CSS = """
    RepoFormatterTrustScreen .dbt-dialog { width: 88; }
    RepoFormatterTrustScreen .trust-detail { color: $text-muted; margin-bottom: 1; }
    """

    def __init__(self, config: RepoFormatConfig, *, allow_builtin: bool = True) -> None:
        super().__init__()
        self.config = config
        self.allow_builtin = allow_builtin

    def compose(self) -> ComposeResult:
        cfg = self.config
        label = TOOLS.get(cfg.tool, cfg.tool)
        files = []
        for item in cfg.config_files:
            try:
                files.append(item.relative_to(cfg.root).as_posix())
            except ValueError:
                files.append(str(item))
        files_text = ", ".join(files) if files else "repo defaults"
        exe_text = str(cfg.executable) if cfg.executable else "not found"
        if cfg.executable_source:
            exe_text += f" ({cfg.executable_source})"
        fp_short = cfg.trust_fingerprint[:16] if cfg.trust_fingerprint else "unhashed"
        with Vertical(classes="dbt-dialog"):
            yield Static(f"Trust repository formatter ({label})?", markup=False)
            yield Static(f"Detected config: {files_text}", classes="trust-detail", markup=False)
            yield Static(f"Executable: {exe_text}", markup=False)
            yield Static(f"Working directory: {cfg.root}", classes="trust-detail", markup=False)
            yield Static(
                f"Fingerprint: {fp_short}… (trust automatically invalidates if any config file or executable changes)",
                classes="trust-detail",
                markup=False,
            )
            if cfg.tool == "sqlfluff" and cfg.uses_dbt_templater:
                warning = (
                    "SQLFluff is configured with the dbt templater, which can execute project macros, "
                    "connect to a warehouse, and write dbt logs. It will only run on explicit Ctrl+Shift+F, "
                    "Ctrl+S, or Format Project — never on idle autosave."
                )
            elif cfg.tool == "sqlfluff":
                warning = (
                    "Trust only a repository, SQLFluff config, plugins, and executable you recognize. "
                    "Once trusted for this workspace, SQLFluff runs via stdin->stdout without in-place mutation "
                    "and formats automatically after an idle autosave pause (configurable in Settings)."
                )
            else:
                warning = (
                    "Trust only a repository and installed sqlfmt executable you recognize. "
                    "Once trusted for this workspace, sqlfmt formats via stdin->stdout after an idle "
                    "autosave pause, on Ctrl+S, Ctrl+Shift+F, and Format Project so inline Git diffs stay clean."
                )
            yield Static(warning, classes="trust-detail", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Trust for workspace & format", id="fmt-trust-workspace", variant="primary", compact=True)
                yield Button("Trust once", id="fmt-trust-once", compact=True)
                if self.allow_builtin:
                    yield Button("Use built-in (matched)", id="fmt-use-builtin", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    @on(Button.Pressed, "#fmt-trust-workspace")
    def _trust_workspace(self) -> None:
        self.dismiss("workspace")

    @on(Button.Pressed, "#fmt-trust-once")
    def _trust_once(self) -> None:
        self.dismiss("once")

    @on(Button.Pressed, "#fmt-use-builtin")
    def _use_builtin(self) -> None:
        self.dismiss("builtin")


class ProjectToolsScreen(DbtDialog):
    DEFAULT_CSS = '''
    ProjectToolsScreen .dbt-dialog { width: 96; }
    ProjectToolsScreen #tool-setup, ProjectToolsScreen #tool-review { height: 1fr; }
    ProjectToolsScreen #tool-output { height: 1fr; min-height: 3; }
    ProjectToolsScreen #tool-setup Static { margin: 0; }
    ProjectToolsScreen #tool-summary { margin: 0; }
    '''

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__()
        self.ide = ide
        self.home = ide.session.dbt_project_dir
        self.workspace = ide._workspace_key
        self.source = ide.session.source
        self.page = ide._document_identity
        link = ide._dbt_file
        self.current = link['path'] if link and link['project_dir'] == self.home else None
        self.detected = ide.session.cached_repo_formatting(self.home, file_path=self.current or '')
        self.report: ToolReport | None = None
        self.index = 0
        self.reviewed: set[str] = set()

    def compose(self) -> ComposeResult:
        detected = self.detected
        initial_tool = detected.tool if detected and detected.tool in TOOLS else 'sqlfluff'
        initial_exe = str(detected.executable) if (detected and detected.tool == initial_tool and detected.executable) else ''
        with Vertical(classes='dbt-dialog diff'):
            yield Static('Project SQL tools', markup=False)
            with VerticalScroll(id='tool-setup'):
                yield Static(f'Project: {self.home}', markup=False)
                if detected and detected.is_repo_managed:
                    yield Static(f'Auto-detected: {detected.summary}', id='tool-detected', markup=False)
                yield Select([(label, name) for name, label in TOOLS.items()], value=initial_tool, allow_blank=False,
                             id='tool-choice', compact=True)
                yield Input(value=initial_exe, placeholder='Absolute path to the installed, project-pinned executable',
                            id='tool-executable', compact=True)
                yield Input(placeholder='Absolute path to Perl (only for the pg_format Perl script)', id='tool-perl',
                            compact=True)
                options = [('Git changed files', 'changed')]
                if self.current:
                    options.insert(0, (f'Current saved file: {self.current}', 'current'))
                yield Select(options, value=options[0][1], allow_blank=False, id='tool-scope', compact=True)
                yield Select([('Check only', 'check'), ('Preview fixes for review', 'fix')], value='check',
                             allow_blank=False, id='tool-operation', compact=True)
                yield Static('Trust only a known project, its configuration, plugins and executable. The SQLFluff dbt '
                             'templater can execute project macros, connect to a warehouse, and produce dbt logs or '
                             'artifacts. Closing cancels the local process, not completed external work.', markup=False)
            with Vertical(id='tool-review'):
                yield Static('', id='tool-summary', markup=False)
                yield DraftTextArea(read_only=True, soft_wrap=False, id='tool-output')
            yield Static('', id='dbt-message', markup=False)
            with Horizontal(classes='dbt-buttons'):
                yield Button('Trust and run', id='tool-run', variant='primary', compact=True)
                yield Button('Back', id='tool-back', compact=True)
                yield Button('Previous', id='tool-prev', compact=True)
                yield Button('Next', id='tool-next', compact=True)
                yield Button('Apply', id='tool-apply', variant='primary', compact=True)
                yield Button('Close', id='dbt-close', compact=True)

    def on_mount(self) -> None:
        self._mode(review=False)
        self.query_one('#tool-choice').focus()
        self.query_one('#tool-perl').display = False

    def _mode(self, *, review: bool) -> None:
        for selector in ('#tool-review', '#tool-back', '#tool-next', '#tool-prev', '#tool-apply'):
            self.query_one(selector).display = review
        for selector in ('#tool-setup', '#tool-run'):
            self.query_one(selector).display = not review

    def _same_site(self) -> bool:
        ide = self.ide
        return (self.is_mounted and ide.screen is self and not ide._closing and ide.session.dbt_enabled and
                ide.session.source is self.source and ide._workspace_key == self.workspace == ide.session.source_key()
                and self.home == ide.session.dbt_project_dir and self.page == ide._document_identity)

    def _check_pages(self, report: ToolReport) -> None:
        if not self._same_site():
            raise DbtError('The active source, page or project changed. Reopen the action.')
        revisions = {entry.path: entry.before.revision for entry in report.files}
        for _, link, state in self.ide._dbt_page_drafts(self.home, all_sources=True):
            path = link['path']
            if path in revisions and (state.dirty or link['revision'] != revisions[path]):
                raise DbtError(f'{path} has an edited or stale open page. Save or reload it and run the tool again.')

    @on(Button.Pressed, '#tool-run')
    def _run(self) -> None:
        if not self._same_site() or self.query_one('#tool-run', Button).disabled:
            return
        self.query_one('#tool-run', Button).disabled = True
        self.query_one('#tool-setup').disabled = True
        self._message('Running the selected tool on saved authored files...')
        self.run_worker(self._check(), group='project-sql-tools', exclusive=True)

    @on(Select.Changed, '#tool-choice')
    def _tool_changed(self, event: Select.Changed) -> None:
        self.query_one('#tool-perl').display = event.value == 'pg_format'

    async def _check(self) -> None:
        try:
            tool = str(self.query_one('#tool-choice', Select).value)
            blocked = frozenset(link['path'] for _, link, state in self.ide._dbt_page_drafts(self.home, all_sources=True)
                                if state.dirty)
            config_root = self.detected.root if self.detected and self.detected.root != Path(self.home) else None
            report = await run_project_tool(self.home, tool, self.query_one('#tool-executable', Input).value.strip(),
                                            self.current if self.query_one('#tool-scope', Select).value == 'current' else None,
                                            trusted=True, fixes=self.query_one('#tool-operation', Select).value == 'fix',
                                            dialect=self.ide.session.dialect, blocked=blocked,
                                            perl=self.query_one('#tool-perl', Input).value.strip() if tool == 'pg_format' else '',
                                            config_root=config_root)
            self._check_pages(report)
            if tool == 'sqlfluff':
                self.ide.query_one(DbtProblems).set_project_report(self.workspace, self.home, report)
            self.report, self.index = report, 0
            self.reviewed.clear()
            self._mode(review=True)
            self._show()
            self.query_one('#tool-output').focus()
        except (ValueError, OSError) as exc:
            if self.is_mounted:
                self._message(str(exc) if isinstance(exc, DbtError) else 'Could not safely read or run the selected project tool.')
        finally:
            if self.is_mounted:
                self.query_one('#tool-run', Button).disabled = False
                self.query_one('#tool-setup').disabled = False

    @staticmethod
    def _detail(entry: CheckedFile) -> str:
        parts = [entry.note] if entry.note else []
        for finding in entry.findings:
            where = f'{finding.line}:{finding.column}' if finding.line else 'unmapped'
            parts.append(f'{where}  {finding.code}  {finding.description}')
        draft = entry.draft
        if draft:
            if max(draft.before.text.count('\n'), draft.text.count('\n')) <= 2000:
                parts.append(file_diff(draft.before.text, draft.text, 'before/' + entry.path, 'after/' + entry.path))
            else:
                parts.extend(('--- Before', draft.before.text, '+++ After', draft.text))
        return '\n'.join(parts) or 'No findings or changes.'

    def _show(self) -> None:
        assert self.report
        entries = self.report.files
        entry = entries[self.index] if entries else None
        self.query_one('#tool-summary', Static).update(
            f'{self.index + 1}/{len(entries)}   {entry.path}' if entry else 'No changed authored SQL files.')
        self.query_one('#tool-output', TextArea).load_text(self._detail(entry) if entry else '')
        self.query_one('#tool-prev', Button).disabled = self.index == 0
        self.query_one('#tool-next', Button).disabled = self.index + 1 >= len(entries)
        if entry and entry.draft:
            self.reviewed.add(entry.path)
        count = len(self.report.drafts)
        pending = count - len(self.reviewed)
        self.query_one('#tool-apply', Button).disabled = not count or bool(pending)
        self._message(f'Review {pending} more changed file(s) before Apply.' if pending else
                      f'Apply writes the reviewed changes to {count} file(s).' if count else 'No changes to apply.')

    @on(Button.Pressed, '#tool-back')
    def _back(self) -> None:
        self.report = None
        self._mode(review=False)
        self._message('')
        self.query_one('#tool-choice').focus()

    @on(Button.Pressed, '#tool-prev')
    def _prev(self) -> None:
        if self.report and self.index:
            self.index -= 1
            self._show()

    @on(Button.Pressed, '#tool-next')
    def _next(self) -> None:
        if self.report and self.index + 1 < len(self.report.files):
            self.index += 1
            self._show()

    @on(Button.Pressed, '#tool-apply')
    def _apply(self) -> None:
        if not self.report or not self.report.drafts or self.query_one('#tool-apply', Button).disabled:
            return
        self.query_one('#tool-apply', Button).disabled = True
        try:
            self._check_pages(self.report)
            outputs = apply_report(self.report)
            self.ide._finish_dbt_paths(self.home, {Path(name): (name, file) for name, file in outputs.items()},
                                       f'{TOOLS[self.report.tool]}: applied reviewed changes to {len(outputs)} file(s).')
            self.dismiss(None)
        except (ValueError, OSError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else 'Could not publish the reviewed files safely.')
