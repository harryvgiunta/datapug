"""Explicit review and publication of local project formatting and documentation."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path
from typing import TYPE_CHECKING

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Static, TextArea

from pugtui.dbt import DbtError
from pugtui.dbt_edits import DbtDraft, save_dbt_drafts
from pugtui.dbt_files import DbtFiles
from pugtui.dbt_profiles import DbtTargetSettings
from pugtui.engine import transaction_open
from pugtui.formatting import FormattingProfile
from pugtui.sql import SchemaContext
from .dbt import DbtDialog
from .dbt_maintenance_plan import LinkedInput, MaintenancePlan, build_maintenance_plan
from .editing import DraftTextArea

if TYPE_CHECKING:
    from .app import PugTUIApp


_PAGE_CHARS = 12_000
_GROUP = 20


def _review_text(draft: DbtDraft) -> str:
    old, new = draft.before.text, draft.text
    if max(len(old), len(new)) > 128_000 or max(old.count("\n"), new.count("\n")) > 2_000:
        # Avoid quadratic line matching. Both complete versions remain accessible.
        return f"--- Before: {draft.path}\n{old}\n+++ After: {draft.path}\n{new}"
    return "\n".join(unified_diff(old.splitlines(), new.splitlines(), fromfile=draft.path,
                                  tofile=draft.path, lineterm="")) or "Only line endings changed."


@dataclass(frozen=True)
class _ReviewSite:
    workspace: str
    metadata_identity: tuple[int, ...]
    live_catalog: bool
    dialect: str
    formatting: FormattingProfile
    settings: DbtTargetSettings
    address: tuple[str, str, str, str]
    pages: tuple[LinkedInput, ...]


class ProjectMaintenanceScreen(DbtDialog):
    DEFAULT_CSS = """
    ProjectMaintenanceScreen #maintenance-review { height: 1fr; min-height: 6; margin: 0 0 1 0; }
    ProjectMaintenanceScreen #maintenance-title { text-style: bold; }
    """

    def __init__(self, ide: PugTUIApp, home: str, *, document: bool) -> None:
        super().__init__()
        self.ide, self.home, self.document_project = ide, home, document
        self.label = "Document Project" if document else "Format Project"
        self.site = self._capture_site()
        self.plan: MaintenancePlan | None = None
        self.section = self.part = 0
        self.text = ""
        self.sections = 0
        self.applying = False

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
        snapshot = session._schema_snapshots.get(source.id)
        live = (session.source_connected() and not transaction_open(source) and snapshot is not None
                and snapshot[0] is source and snapshot[1] is source.datasets and snapshot[2] is schema
                and (source.kind != 'postgres-live' or source._pg_origin_catalog is not None))
        return _ReviewSite(ide._workspace_key, (id(source), id(source.con), id(source.datasets), id(schema)), live,
                           session.dialect, session.formatting_profile(session.dialect),
                           session.dbt_target_settings(self.home), address, pages)

    def _current(self) -> bool:
        return (not self.ide._closing and self.is_mounted and self.ide.screen is self
                and self.ide._workspace_key == self.ide.session.source_key() and self.ide.session.dbt_enabled
                and self.home == self.ide.session.dbt_project_dir and self._capture_site() == self.site)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog diff"):
            yield Static(self.label, id="maintenance-title", markup=False)
            yield Static("Reading project files...", id="maintenance-summary", markup=False)
            yield Static("", id="maintenance-section", markup=False)
            yield DraftTextArea(read_only=True, soft_wrap=False, id="maintenance-review")
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Previous", id="maintenance-prev", compact=True, disabled=True)
                yield Button("Next", id="maintenance-next", compact=True, disabled=True)
                yield Button("Apply", id="maintenance-apply", variant="primary", compact=True, disabled=True)
                yield Button("Close", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        for button in self.query('#maintenance-prev, #maintenance-next').results(Button):
            button.active_effect_duration = 0
        self.query_one('#dbt-close', Button).focus()
        self.run_worker(self._review(apply=False), group="project-maintenance")

    def _build_args(self) -> dict:
        session = self.ide.session
        site = self.site
        schema = session.schema if site.live_catalog and self.document_project else SchemaContext()
        if schema.tables and any(data.get('temp') for data in session.source.datasets.values()):
            schema = SchemaContext(tables=tuple(t for t in schema.tables
                                                if not session.source.datasets.get(t.name, {}).get('temp')),
                                   default_schema=schema.default_schema)
        return dict(home=self.home, pages=site.pages, document=self.document_project, dialect=site.dialect,
                    formatting=site.formatting, settings=site.settings, schema=schema, postgres=site.address)

    async def _review(self, *, apply: bool) -> None:
        try:
            if not self._current():
                raise DbtError("The source workspace or its open drafts changed. Reopen the action.")
            fresh = await asyncio.to_thread(build_maintenance_plan, **self._build_args())
            if not self._current():
                raise DbtError("The source, metadata or its open drafts changed. Reopen the action.")
            if apply:
                if fresh != self.plan:
                    raise DbtError("The project, target metadata or authored files changed after preview. Reopen the action.")
                # Keep the last UI-state check and link publication in the same UI turn:
                # no source switch or pending autosave can interleave with this write.
                saved = save_dbt_drafts(DbtFiles(self.home), fresh.drafts)
                updates = {Path(path): (path, result) for path, result in saved.items()}
                self.ide._finish_dbt_paths(self.home, updates,
                                           f"{self.label}: {len(saved)} file(s) updated; nothing executed")
                self.dismiss(None)
                return
            self.plan = fresh
            count, notes = len(fresh.drafts), len(fresh.notes)
            self.query_one('#maintenance-summary', Static).update(f"{count} file(s) to change | {notes} review note(s)")
            self.sections = (count + notes + _GROUP - 1) // _GROUP + count
            self._show()
            self._message("Apply writes the reviewed files to disk. Nothing runs." if count else "No changes to apply.")
            self.query_one('#maintenance-apply', Button).disabled = not count
        except (ValueError, OSError, RecursionError) as exc:
            if self.is_mounted and self.ide.screen is self:
                self.query_one('#maintenance-summary', Static).update("Review stopped")
                self._message(str(exc))
        finally:
            self.applying = False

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
        if self.part:
            self.part -= 1
            self._show_part()
        else:
            self.section -= 1
            self._show(last=True)

    @on(Button.Pressed, '#maintenance-next')
    def _next(self) -> None:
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
            self.run_worker(self._review(apply=True), group="project-maintenance")
