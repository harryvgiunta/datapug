"""Project file lists for the AI Edits and Git sidebar tabs."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles
from datapug.dbt_git import GitChange, GitStatus, git_change_diff
from datapug.diff_state import DiffMode
from datapug.lineage_diff import ReviewSelection
from datapug.shadow_git import FileDiff

from .dbt import DbtDiffScreen
from .git_sidebar import GitSidebar
from .git_status import _display
from .model_badges import ProposedEdit, WorkspaceModelBadges

if TYPE_CHECKING:
    from .app import DataPugApp


@dataclass(frozen=True, slots=True)
class _Item:
    # An empty project path means a repository-only change in a monorepo.
    path: str
    proposal: ProposedEdit | None = None
    change: GitChange | None = None
    draft: bool = False


def _git_items(status: GitStatus, drafts: tuple[str, ...]) -> tuple[_Item, ...]:
    remaining = set(drafts)
    items = []
    for change in status.changes:
        path = status.project_path(change.path)
        items.append(_Item(path, change=change, draft=path in remaining))
        remaining.discard(path)
    items.extend(_Item(path, draft=True) for path in sorted(remaining))
    return tuple(items)


class ChangeReview(Vertical):
    """Keep the lists independent of the selected chat and diff overlay."""

    DEFAULT_CSS = """
    ChangeReview { display: none; height: 1fr; }
    ChangeReview Horizontal { height: 1; }
    ChangeReview Button { min-width: 0; padding: 0; }
    ChangeReview #review-selector { width: 3fr; }
    ChangeReview #review-diff { width: 2fr; }
    ChangeReview #ai-edit-files { height: 1fr; border: none; padding: 0; }
    ChangeReview #review-empty { height: auto; color: $text-muted; }
    """

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__(id="change-review")
        self.ide = ide
        self.git = GitSidebar(ide)
        self.proposals = OptionList(id="ai-edit-files")
        self._scope: tuple[str, str] | None = None
        self._mode: DiffMode | None = None
        self._status: GitStatus | None = None
        self._drafts: tuple[str, ...] = ()
        self._ai: tuple[_Item, ...] = ()
        self._git: tuple[_Item, ...] = ()
        self._rows: tuple[_Item, ...] = ()
        self._error = ""

    def compose(self) -> ComposeResult:
        yield self.git
        yield self.proposals
        yield Static("", id="review-empty", markup=False)
        with Horizontal(id="review-actions"):
            yield Button("dbt selector · all", id="review-selector", compact=True,
                         tooltip="Preview a dbt selection for every changed resource in this list")
            yield Button("Diff", id="review-diff", compact=True,
                         tooltip="Inspect the selected file’s staged and working-tree changes")

    def on_mount(self) -> None:
        for button in self.query(Button):
            button.active_effect_duration = 0
        self._render_list()

    @property
    def counts(self) -> tuple[str, str]:
        return str(len(self._ai)), str(len(self._git)) if self._status else "—"

    def sync(self, badges: WorkspaceModelBadges) -> None:
        if not self.is_mounted:
            return
        ide = self.ide
        scope = (ide._dbt_home, ide._workspace_key) if badges.enabled else None
        if scope != self._scope:
            self._scope = scope
            self._status = None
            self._ai = self._git = self._rows = ()
            self.proposals.clear_options()
            self.git.reset()
        if not scope:
            return
        manager = ide.diff_controller.cached_manager()
        locked = manager.locked_ai_paths() if manager else ()
        self._ai = tuple(sorted(
            [*(_Item(edit.path, proposal=edit) for edit in badges.proposals), *(_Item(path) for path in locked)],
            key=lambda item: item.path,
        ))
        status, self._error = ide.git_badge.snapshot_for(*scope)
        drafts = ide._unsaved_dbt_draft_paths() if status else ()
        if status is not self._status or drafts != self._drafts:
            self._status, self._drafts = status, drafts
            self._git = _git_items(status, drafts) if status else ()
        if self._mode is not None:
            self._render_list()

    def _label(self, item: _Item) -> Text:
        label = Text("Not written · " if item.proposal else "On disk · ",
                     style="bold cyan" if item.proposal else "bold yellow")
        label.append(_display(item.path), style="default")
        if item.proposal:
            chat = self.ide.ai_chats.chats[item.proposal.chat_id]
            label.append(f" · {chat.title}", style="dim")
        return label

    def _render_list(self) -> None:
        ai = self._mode == DiffMode.AI_REVIEW
        git = self._mode == DiffMode.GIT_DIFF
        self.git.display = git
        if git and self._scope:
            self.git.sync(self._scope, self._status, self._git, self._error)
        listing = self.proposals
        if ai and self._ai != self._rows:
            index = listing.highlighted or 0
            selected = self._rows[index] if index < len(self._rows) else None
            self._rows = self._ai
            listing.clear_options().add_options(Option(self._label(row)) for row in self._ai)
            if self._ai:
                listing.highlighted = self._ai.index(selected) if selected in self._ai else min(index, len(self._ai) - 1)
        listing.display = ai and bool(self._ai)
        self.query_one("#review-actions").display = bool(self._git if git else self._ai)
        self.query_one("#review-diff").display = git and self.git.working.display
        self._sync_diff_button()
        note = self.query_one("#review-empty", Static)
        note.display = ai and not self._ai
        if note.display:
            note.update("No pending AI edits.")

    def select_mode(self, mode: DiffMode | None) -> None:
        self._mode = mode
        self.display = mode is not None
        self.git.display = mode == DiffMode.GIT_DIFF
        if mode == DiffMode.GIT_DIFF:
            self.ide.git_badge.request_status()
            # A draft may have changed since the last status refresh without changing any Git bytes.
            self.sync(self.ide.model_badges)
        elif mode is not None:
            self._render_list()

    def _selected(self) -> _Item | None:
        if self._mode == DiffMode.GIT_DIFF:
            return self.git.working.selected
        index = self.proposals.highlighted
        return self._rows[index] if index is not None and index < len(self._rows) else None

    @on(OptionList.OptionHighlighted, "#review-files")
    def _sync_diff_button(self) -> None:
        item = self._selected()
        self.query_one("#review-diff", Button).disabled = not (item and item.change)

    def _current(self) -> bool:
        ide = self.ide
        return (self._mode is not None and not ide._closing and not ide._modal_open() and self.is_on_screen
                and ide.session.dbt_enabled
                and self._scope == (ide._dbt_home, ide.session.source_key()))

    @on(OptionList.OptionSelected, "#ai-edit-files")
    @on(OptionList.OptionSelected, "#review-files")
    def _open(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        item = self._selected()
        if (not self._current() or item is None or not event.option_list.display
                or event.option_list.highlighted_option is not event.option):
            return
        ide = self.ide
        manager = ide.diff_controller.cached_manager()
        if self._mode == DiffMode.AI_REVIEW:
            if manager and manager.mode == DiffMode.BRANCH_COMPARE:
                ide._set_status("Exit Branch Compare before reviewing local AI edits.")
                return
            if edit := item.proposal:
                chat = ide.ai_chats.chats.get(edit.chat_id)
                key = None if edit.page else edit.path
                if not chat or chat.closed or (edit.patch and chat.file_patches().get(key) is not edit.patch):
                    return
                # Bind inline Apply to its owner without replacing the user's worklist with chat.
                ide.open_ai_chat(chat.id, reveal=edit.patch is None)
                if edit.patch:
                    ide.pending_edits.open(chat, key)
                return
            if not manager or item.path not in manager.locked_ai_paths():
                return
            # A partially applied file can have two rows. Only the chosen
            # comparison may offer actions, even when the page is already open.
            ide.pending_edits.show_written(item.path)
        elif item.change:
            if not item.path or (manager and manager.mode != DiffMode.GIT_DIFF):
                self._show_diff()
                return
            try:
                file = DbtFiles(ide._dbt_home).editable_path(item.path)
                if not item.draft and not file.is_file():
                    self._show_diff()
                    return
            except (DbtError, OSError):
                self._show_diff()
                return
        if self._mode == DiffMode.GIT_DIFF:
            ide.pending_edits.show_written(item.path)
        if self._mode == DiffMode.GIT_DIFF and manager and not ide.diff_controller.is_git_diff_wanted():
            ide.diff_controller.toggle_git_diff()
        ide.open_dbt_file(ide._dbt_home, item.path)

    @on(Button.Pressed, "#review-diff")
    def _show_diff(self) -> None:
        item, status = self._selected(), self._status
        if not self._current() or not item or not item.change or not status:
            return
        change, home = item.change, self.ide._dbt_home

        async def preview() -> None:
            try:
                diff = await asyncio.to_thread(git_change_diff, home, status, change)
            except (DbtError, OSError) as exc:
                if self._current() and status == self._status:
                    self.ide._set_status(str(exc))
                    self.ide.git_badge.request_status()
                return
            if self._current() and status == self._status and item == self._selected():
                from .diff_view import label_git_layers

                self.ide.push_screen(DbtDiffScreen(_display(change.path), label_git_layers(diff)))

        self.run_worker(preview(), group="review-diff", exclusive=True)

    @on(Button.Pressed, "#review-selector")
    def _selector(self, event: Button.Pressed) -> None:
        event.stop()
        rows = self._git if self._mode == DiffMode.GIT_DIFF else self._ai
        if not self._current() or not rows or not self._mode:
            return
        manager = self.ide.diff_controller.cached_manager()
        files: dict[str, FileDiff] = {}
        proposals = {}
        try:
            project = DbtFiles(self.ide._dbt_home)
        except (DbtError, OSError) as exc:
            self.ide._set_status(str(exc))
            return
        for item in rows:
            path = item.path
            if not path:
                continue
            try:
                project.editable_path(path)
            except (DbtError, OSError):
                continue  # Git status can include protected files, which are never dbt inputs.
            if item.proposal:
                if item.proposal.patch:
                    proposals[path] = item.proposal.patch
                files[path] = FileDiff(path, path, "modified")
            elif self._mode == DiffMode.AI_REVIEW:
                if manager and manager.mode == DiffMode.AI_REVIEW and (diff := manager.file_diff(path)):
                    files[path] = diff
            else:
                change = item.change
                xy = change.xy if change else ""
                old = self._status.project_path(change.original) if self._status and change and change.original else ""
                files[path] = FileDiff(path, old or path, (
                    "deleted" if "D" in xy and not item.draft else "renamed" if old else
                    "added" if xy == "??" or "A" in xy else "modified"
                ))
        if not files:
            self.ide._set_status("No editable dbt project files in this selection.")
            return
        self.ide.diff_controller.open_dbt_build_selector(review=ReviewSelection(self._mode, files, proposals))
