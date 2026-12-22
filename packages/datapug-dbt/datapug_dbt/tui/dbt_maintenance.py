"""Explicit review and publication of local project formatting and documentation."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Static, TextArea, Tree
from textual.widgets.tree import TreeNode

from datapug.ai.client import AIConfig, AIError
from datapug_dbt.ai.dbt_documentation import DocumentationRequest, DocumentationResult, describe_table
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_edits import DbtDraft, save_dbt_drafts
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_project_docs import DocColumn, DocCounts, DocProgress, DocTable
from datapug.engine import transaction_open
from datapug.formatting import FormattingProfile
from datapug.repo_formatting import TOOL_LABELS as PROJECT_TOOLS, RepoFormatConfig
from datapug.sql import SchemaContext
from .dbt import DbtDialog
from .dbt_maintenance_catalog import current_doc_schema
from .dbt_maintenance_plan import LinkedInput, MaintenancePlan, build_cli_format_plan, build_maintenance_plan
from datapug.tui.editing import DraftTextArea

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


_PAGE_CHARS = 12_000
_GROUP = 20
_SITE_CHANGED = 'The source, open drafts, provider or schema permission changed. Reopen the action.'
_REQUEST_CHANGED = 'The documentation inputs changed after preview. Reopen the action.'


def _review_text(draft: DbtDraft) -> str:
    old, new = draft.before.text, draft.text
    if max(len(old), len(new)) > 128_000 or max(old.count("\n"), new.count("\n")) > 2_000:
        # Avoid quadratic line matching. Both complete versions remain accessible.
        return f"--- Before: {draft.path}\n{old}\n+++ After: {draft.path}\n{new}"
    return "\n".join(unified_diff(old.splitlines(), new.splitlines(), fromfile=draft.path,
                                  tofile=draft.path, lineterm="")) or "Only line endings changed."


def _manifest_label(row: DocTable | DocColumn, name: str) -> Text:
    text = Text()
    if row.status == 'checked':
        text.append('✓ ', style='bold green')
    text.append(name)
    if row.status != 'checked':
        text.append(f'  {row.status.capitalize()}', style='yellow' if row.status == 'pending' else 'italic')
    if row.detail:
        text.append(f'  {row.detail}', style='dim')
    return text


def _totals(summary: dict[str, DocCounts]) -> Text:
    text = Text()
    for kind, title in (('source', 'Sources'), ('model', 'Models')):
        if text:
            text.append('\n')
        text.append(title + ': ', style='bold')
        counts = summary[kind]
        items = (
            (counts.tables_added, 'table', 'added'),
            (counts.columns_removed, 'column', 'removed'),
            (counts.columns_added, 'column', 'added'),
            (counts.column_descriptions_added, 'column description', 'added'),
            (counts.table_descriptions_added, 'table description', 'added'),
            (counts.column_descriptions_updated, 'column description', 'updated'),
            (counts.table_descriptions_updated, 'table description', 'updated'),
            (counts.source_descriptions_added, 'source description', 'added'),
            (counts.source_descriptions_updated, 'source description', 'updated'),
            (counts.data_types_changed, 'data type', 'changed'),
            (counts.metadata_changed, 'metadata change', ''),
        )
        text.append(', '.join(f'{n:,} {label}{"s" if n != 1 else ""} {verb}'.rstrip()
                              for n, label, verb in items if n) or 'No changes')
    return text


class _ReviewCancelled(Exception):
    pass


@dataclass(frozen=True)
class _DocumentationSettings:
    provider: AIConfig
    revision: int
    share_schema: bool
    permission_revision: int

    def mode(self) -> tuple[bool, str]:
        if not self.share_schema:
            return False, 'Offline descriptions: AI schema sharing is off'
        try:
            self.provider.validate()
        except ValueError:
            return False, 'Offline descriptions: no usable AI provider configured'
        return True, 'AI descriptions: schema metadata only'


@dataclass(frozen=True)
class _ReviewSite:
    workspace: str
    metadata_identity: tuple[int, ...]
    can_read_schema: bool
    dialect: str
    formatting: FormattingProfile
    settings: DbtTargetSettings
    address: tuple[str, str, str, str]
    pages: tuple[LinkedInput, ...]
    documentation: _DocumentationSettings | None
    repo_format: RepoFormatConfig | None = None
    repo_cli_trusted: bool = False


class ProjectMaintenanceScreen(DbtDialog):
    DEFAULT_CSS = """
    ProjectMaintenanceScreen #maintenance-review { height: 1fr; min-height: 6; margin: 0 0 1 0; }
    ProjectMaintenanceScreen #maintenance-title { text-style: bold; }
    ProjectMaintenanceScreen .dbt-dialog.manifest-dialog { width: 108; height: 95%; }
    ProjectMaintenanceScreen .manifest-dialog Static { margin-bottom: 0; }
    ProjectMaintenanceScreen #maintenance-manifest { height: 1fr; margin: 1 0; }
    ProjectMaintenanceScreen #maintenance-totals { margin-top: 1; }
    ProjectMaintenanceScreen .manifest-dialog Button { min-width: 0; }
    """

    def __init__(self, ide: DataPugApp, home: str, *, document: bool) -> None:
        super().__init__()
        self.ide, self.home, self.document_project = ide, home, document
        self.label = "Document Project" if document else "Format Project"
        self.site = self._capture_site()
        self._can_ai, self._ai_mode = self.site.documentation.mode() if self.site.documentation else (False, '')
        self._use_ai = False
        self._mode = (
            'Deterministic metadata scan (no AI yet)' if self._can_ai else self._ai_mode
        ) if self.document_project else ''
        self._responses: dict[DocumentationRequest, DocumentationResult] = {}
        self._request_task: asyncio.Task | None = None
        self.plan: MaintenancePlan | None = None
        self.section = self.part = 0
        self.text = ""
        self.sections = 0
        self.applying = False
        self._preview_started = False
        self._cancelled = Event()
        self._progress_lock = Lock()
        self._stage = ''
        self._updates: dict[str, DocTable] = {}
        self._groups: dict[str, TreeNode] = {}
        self._tables: dict[str, TreeNode[DocTable]] = {}
        self._reviewed = 0

    def _capture_site(self) -> _ReviewSite:
        ide, session = self.ide, self.ide.session
        source = session.source
        pages = tuple(LinkedInput(link['path'], link['revision'], page['source'] == ide._workspace_key,
                                  state.authored if state.authored_dirty else None, state.edited_preview)
                      for page, link, state in ide._dbt_page_drafts(self.home, all_sources=True))
        db = source.postgres
        address = (str(db.get('host', '')).casefold(), str(db.get('port', '')),
                   str(db.get('database', '')), str(source.default_schema or ''))
        schema = session.schema
        live = session.source_connected() and not transaction_open(source)
        documentation = (_DocumentationSettings(session.ai_config, session.ai_provider_revision,
                                                 session.ai_allow_schema_refreshes, session.ai_schema_permission_revision)
                         if self.document_project else None)
        repo_format = None if self.document_project else session.cached_repo_formatting(self.home)
        repo_cli_trusted = bool(
            repo_format is not None
            and repo_format.is_repo_managed
            and repo_format.executable is not None
            and session.is_formatter_trusted(repo_format.trust_fingerprint, ide._workspace_key)
        )
        return _ReviewSite(ide._workspace_key, (id(source), id(source.con), id(source.datasets), id(schema)), live,
                           session.dialect, session.formatting_profile(session.dialect),
                           session.dbt_target_settings(self.home), address, pages, documentation,
                           repo_format=repo_format, repo_cli_trusted=repo_cli_trusted)

    def _current(self) -> bool:
        return (not self.ide._closing and self.is_mounted and self.ide.screen is self
                and self.ide._workspace_key == self.ide.session.source_key() and self.ide.session.dbt_enabled
                and self.home == self.ide.session.dbt_project_dir and self._capture_site() == self.site)

    def _format_title(self) -> str:
        if self.document_project:
            return f'{self.label} | {self._mode}'
        repo = self.site.repo_format
        if repo is not None and repo.is_repo_managed:
            tool = PROJECT_TOOLS.get(repo.tool, repo.tool)
            if self.site.repo_cli_trusted:
                return f'{self.label} | {tool}'
            return f'{self.label} | DataPug matching {tool}'
        return self.label

    def compose(self) -> ComposeResult:
        classes = 'dbt-dialog diff manifest-dialog' if self.document_project else 'dbt-dialog diff'
        with Vertical(classes=classes):
            yield Static(self._format_title(), id='maintenance-title', markup=False)
            stage = ('Reading current source schema...' if self.site.can_read_schema else 'Reading dbt project...')
            yield Static(stage if self.document_project else 'Reading project files...', id='maintenance-summary', markup=False)
            if self.document_project:
                yield Static(id='maintenance-totals')
                yield Tree('Project manifest', id='maintenance-manifest')
            section = Static('', id='maintenance-section', markup=False)
            section.display = not self.document_project
            yield section
            review = DraftTextArea(read_only=True, soft_wrap=False, id='maintenance-review')
            review.display = not self.document_project
            yield review
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                if self.document_project:
                    yield Button('File review', id='maintenance-view', compact=True, disabled=True)
                    yield Button('Write missing descriptions', id='maintenance-ai-describe', compact=True, disabled=True,
                                 tooltip=self._ai_mode or 'Request AI descriptions for missing table/column docs')
                yield Button("Previous", id="maintenance-prev", compact=True, disabled=True)
                yield Button("Next", id="maintenance-next", compact=True, disabled=True)
                yield Button("Apply", id="maintenance-apply", variant="primary", compact=True, disabled=True)
                yield Button('Cancel' if self.document_project else 'Close', id='dbt-close', compact=True)

    def on_mount(self) -> None:
        if self.document_project:
            tree = self.query_one('#maintenance-manifest', Tree)
            self._groups = {key: tree.root.add(Text(name, style='bold'), expand=True)
                            for key, name in (('source', 'Sources'), ('model', 'Models'))}
            tree.root.expand()
            self.query_one('#maintenance-totals').display = False
        for button in self.query('#maintenance-prev, #maintenance-next').results(Button):
            button.active_effect_duration = 0
        self.query_one('#maintenance-manifest' if self.document_project else '#dbt-close').focus()

    def on_screen_resume(self) -> None:
        # Live Textual workers start eagerly. Wait for both mount and activation
        # before checking the workspace and screen, even on the first push.
        if not self._preview_started and self.ide.screen is self:
            self._preview_started = True
            self.run_worker(self._review(apply=False), group="project-maintenance")

    def on_screen_suspend(self) -> None:
        self._cancel_request()

    def on_unmount(self) -> None:
        self._cancelled.set()
        self._cancel_request()

    def _cancel_request(self) -> None:
        if self._request_task is not None:
            self._request_task.cancel()

    def _check_site(self) -> None:
        if self._cancelled.is_set():
            raise _ReviewCancelled
        if not self._current():
            # Keep this distinct from DbtError, which the planner handles per table.
            raise AIError(_SITE_CHANGED)

    async def _ask_provider(self, request: DocumentationRequest) -> DocumentationResult:
        self._check_site()
        self._flush_progress()
        self.query_one('#maintenance-summary', Static).update(
            f'Requesting AI descriptions ({len(self._responses) + 1}): {request.name}')
        record = self.ide.session.ai_usage_recorder(self.site.workspace, 'utility')

        def guarded_usage(event, usage):
            if event == 'request':
                self._check_site()  # Also guard transport retries and split batches before dispatch.
            record(event, usage)

        self._request_task = asyncio.current_task()
        documentation = self.site.documentation
        assert documentation is not None
        try:
            result = await describe_table(documentation.provider, request, on_usage=guarded_usage)
        except asyncio.CancelledError:
            if self._cancelled.is_set():
                raise _ReviewCancelled from None
            raise AIError(_SITE_CHANGED) from None
        except (AIError, _ReviewCancelled):
            raise
        except Exception:
            # Exception text from third-party transports can contain credentials.
            raise AIError('Could not generate descriptions. Check the AI provider in Settings.') from None
        finally:
            self._request_task = None
        self._check_site()
        return result

    def _describe(self, request: DocumentationRequest) -> DocumentationResult:
        # Only the planner thread touches this memo; only the UI loop reads live settings.
        if self._cancelled.is_set():
            raise _ReviewCancelled
        if request not in self._responses:
            self._responses[request] = self.ide.call_from_thread(self._ask_provider, request)
        return self._responses[request]

    def _progress(self, event: DocProgress, *, recheck: bool) -> None:
        # Worker thread: coalesce updates until the next UI frame, not a message per column.
        if self._cancelled.is_set():
            raise _ReviewCancelled
        with self._progress_lock:
            self._stage = ('Rechecking: ' if recheck else '') + event.stage
            if not recheck:
                self._updates.update((table.key, table) for table in event.tables)

    def _review_open(self) -> bool:
        # A popped screen can still be mounted while Textual removes its children.
        return self.is_mounted and self in self.ide.screen_stack

    def _flush_progress(self) -> None:
        if self._request_task is not None and not self._current():
            self._cancel_request()
        if not self._review_open():
            return
        with self._progress_lock:
            if not self._stage:
                return
            stage, self._stage = self._stage, ''
            updates, self._updates = self._updates, {}
        self.query_one('#maintenance-summary', Static).update(stage)
        for table in updates.values():
            self._upsert_table(table)
        if updates:
            self._manifest_heading()

    def _manifest_heading(self) -> None:
        total = len(self._tables)
        self.query_one('#maintenance-manifest', Tree).root.set_label(
            Text(f'Project manifest  {self._reviewed:,}/{total:,} tables reviewed', style='bold'))

    def _upsert_table(self, table: DocTable) -> None:
        node = self._tables.get(table.key)
        if node is None:
            node = self._groups[table.kind].add(_manifest_label(table, table.label), table,
                                                allow_expand=bool(table.columns))
            self._tables[table.key] = node
        else:
            old = node.data
            if old == table:
                return
            if old is not None:
                self._reviewed -= int(old.status != 'pending')
            node.data = table
            node.set_label(_manifest_label(table, table.label))
            node.allow_expand = bool(table.columns)
            if node.is_expanded or node.children:
                self._render_columns(node, table)
        self._reviewed += int(table.status != 'pending')

    @staticmethod
    def _render_columns(node: TreeNode, table: DocTable) -> None:
        children = node.children
        if len(children) == len(table.columns) and all(
                child.data is not None and child.data.name == col.name for child, col in zip(children, table.columns)):
            for child, col in zip(children, table.columns):
                if child.data != col:
                    child.data = col
                    child.set_label(_manifest_label(col, col.name))
        else:
            node.remove_children()
            for col in table.columns:
                node.add_leaf(_manifest_label(col, col.name), col)

    @on(Tree.NodeExpanded, '#maintenance-manifest')
    def _expand_table(self, event: Tree.NodeExpanded) -> None:
        if isinstance(event.node.data, DocTable) and not event.node.children:
            self._render_columns(event.node, event.node.data)

    async def _review(self, *, apply: bool) -> None:
        timer = self.set_interval(0.08, self._flush_progress) if self.document_project else None
        try:
            self._check_site()
            site = self.site
            schema = SchemaContext()
            if self.document_project and site.can_read_schema:
                source = self.ide.session.source
                schema = await asyncio.to_thread(current_doc_schema, source, source.con)
                self._check_site()
            replayed: set[DocumentationRequest] = set()

            def replay(request: DocumentationRequest) -> DocumentationResult:
                if request not in self._responses:
                    raise AIError(_REQUEST_CHANGED)
                replayed.add(request)
                return self._responses[request]

            if not self.document_project and site.repo_format is not None and site.repo_cli_trusted:
                fresh_repo = await asyncio.to_thread(
                    self.ide.session.refresh_repo_formatting,
                    self.home,
                    repo_root=self.ide._enclosing_git_root(self.home),
                    source_key=site.workspace,
                )
                self._check_site()
                if (fresh_repo is None or fresh_repo.trust_fingerprint != site.repo_format.trust_fingerprint
                        or not self.ide.session.is_formatter_trusted(fresh_repo.trust_fingerprint, site.workspace)):
                    raise DbtError("Repository formatter configuration changed. Reopen Format Project.")
                fresh = await build_cli_format_plan(
                    self.home,
                    site.pages,
                    dialect=site.dialect,
                    repo_config=fresh_repo,
                )
            else:
                fresh = await asyncio.to_thread(build_maintenance_plan, home=self.home, pages=site.pages,
                                                document=self.document_project, dialect=site.dialect,
                                                formatting=site.formatting, settings=site.settings, schema=schema,
                                                project_only=site.workspace.startswith('dbt:'),
                                                postgres=site.address, progress=(lambda e: self._progress(e, recheck=apply))
                                                if self.document_project else None,
                                                describe=(replay if apply else self._describe) if self._use_ai else None,
                                                repo_config=site.repo_format)
            self._check_site()
            if apply:
                if len(replayed) != len(self._responses):
                    raise AIError(_REQUEST_CHANGED)
                if fresh != self.plan:
                    raise DbtError("The project, target metadata or authored files changed after preview. Reopen the action.")
                # Keep the last UI-state check and link publication in the same UI turn:
                # no source switch or pending autosave can interleave with this write.
                saved = save_dbt_drafts(DbtFiles(self.home), fresh.drafts)
                if self._responses:
                    self.ide.session.record_ai_accept(site.workspace, 'utility')
                updates = {Path(path): (path, result) for path, result in saved.items()}
                self.ide._finish_dbt_paths(self.home, updates,
                                           f"{self.label}: {len(saved)} file(s) updated; no dbt commands run")
                self.dismiss(None)
                return
            if self.document_project:
                self._flush_progress()
                for table in fresh.manifest:
                    self._upsert_table(table)
                self._manifest_heading()
                totals = self.query_one('#maintenance-totals', Static)
                totals.update(_totals(fresh.summary))
                totals.display = True
                self.query_one('#dbt-close', Button).label = 'Close'
            self.plan = fresh
            count, notes = len(fresh.drafts), len(fresh.notes)
            self.query_one('#maintenance-summary', Static).update(f"{count} file(s) to change | {notes} review note(s)")
            self.sections = (count + notes + _GROUP - 1) // _GROUP + count
            if self.document_project:
                self.query_one('#maintenance-view', Button).disabled = not self.sections
                ai_btn = self.query_one('#maintenance-ai-describe', Button)
                ai_btn.disabled = not self._can_ai or self._use_ai
            self._show()
            note = 'Apply writes the reviewed files. No dbt commands run.' if count else 'No changes to apply.'
            if self.document_project and not self._use_ai:
                if self._can_ai:
                    note += ' Click Write missing descriptions to draft descriptions with AI.'
                elif self._ai_mode:
                    note += f' ({self._ai_mode}.)'
            self._message(note)
            self.query_one('#maintenance-apply', Button).disabled = not count
        except _ReviewCancelled:
            return
        except asyncio.CancelledError:
            self._cancelled.set()
            self._cancel_request()
            raise
        except (AIError, ValueError, OSError, RecursionError) as exc:
            if not self._review_open():
                return
            if self.document_project and not apply and self._use_ai:
                self._use_ai = False
                self._responses.clear()
                self.query_one('#maintenance-ai-describe', Button).disabled = not self._can_ai
            self.query_one('#maintenance-summary', Static).update("Review stopped")
            self._message(str(exc))
        finally:
            self.applying = False
            if timer:
                timer.stop()

    def _show_manifest(self, visible: bool) -> None:
        if self.document_project:
            self.query_one('#maintenance-manifest').display = visible
            self.query_one('#maintenance-section').display = not visible
            self.query_one('#maintenance-review').display = not visible
            self.query_one('#maintenance-view', Button).label = 'File review' if visible else 'Manifest'

    @on(Button.Pressed, '#maintenance-view')
    def _toggle_manifest(self) -> None:
        self._show_manifest(not self.query_one('#maintenance-manifest').display)

    @on(Button.Pressed, '#maintenance-ai-describe')
    def _start_ai_descriptions(self) -> None:
        if not self.document_project or self.applying or not self._can_ai or self._use_ai:
            return
        self._use_ai = True
        self._mode = self._ai_mode
        self.query_one('#maintenance-title', Static).update(self._format_title())
        self.query_one('#maintenance-ai-describe', Button).disabled = True
        self.query_one('#maintenance-apply', Button).disabled = True
        self.query_one('#dbt-close', Button).label = 'Cancel'
        self._message('Requesting AI descriptions for missing documentation…')
        self.run_worker(self._review(apply=False), group="project-maintenance")

    def _show(self, *, last: bool = False) -> None:
        plan = self.plan
        if not plan or not self.sections:
            return
        count = len(plan.drafts)
        overviews = self.sections - count
        if self.section < overviews:
            start = self.section * _GROUP
            self.text = "\n".join(("Update " if plan.drafts[i].before.revision else "Create ") + plan.drafts[i].path
                                  if i < count else plan.notes[i - count]
                                  for i in range(start, min(start + _GROUP, count + len(plan.notes))))
            title = "Summary"
        else:
            draft = plan.drafts[self.section - overviews]
            self.text = _review_text(draft)
            title = draft.path
        self.part = (len(self.text) - 1) // _PAGE_CHARS if last else 0
        self._show_part(title)

    def _show_part(self, title: str | None = None) -> None:
        if title is not None:
            self.section_title = title
        parts = max(1, (len(self.text) + _PAGE_CHARS - 1) // _PAGE_CHARS)
        page = f" | part {self.part + 1}/{parts}" if parts > 1 else ""
        self.query_one('#maintenance-section', Static).update(f"{self.section + 1}/{self.sections}  {self.section_title}{page}")
        start = self.part * _PAGE_CHARS
        self.query_one('#maintenance-review', TextArea).load_text(self.text[start:start + _PAGE_CHARS])
        self.query_one('#maintenance-prev', Button).disabled = self.section == self.part == 0
        self.query_one('#maintenance-next', Button).disabled = self.section + 1 == self.sections and self.part + 1 == parts

    @on(Button.Pressed, '#maintenance-prev')
    def _previous(self) -> None:
        self._show_manifest(False)
        if self.part:
            self.part -= 1
            self._show_part()
        else:
            self.section -= 1
            self._show(last=True)

    @on(Button.Pressed, '#maintenance-next')
    def _next(self) -> None:
        self._show_manifest(False)
        if (self.part + 1) * _PAGE_CHARS < len(self.text):
            self.part += 1
            self._show_part()
        else:
            self.section += 1
            self._show()

    @on(Button.Pressed, '#maintenance-apply')
    def _apply(self) -> None:
        if not self.applying and self.plan and self.plan.drafts:
            self.applying = True
            self.query_one('#maintenance-apply', Button).disabled = True
            self._message("Rechecking the reviewed inputs...")
            if self.document_project:
                self.query_one('#dbt-close', Button).label = 'Cancel'
                stage = 'Rechecking current source schema...' if self.site.can_read_schema else 'Rechecking project files...'
                self.query_one('#maintenance-summary', Static).update(stage)
            self.run_worker(self._review(apply=True), group="project-maintenance")
