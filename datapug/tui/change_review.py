"""Project review lists shared by Conversations and Runs."""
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


def _project_path(status: GitStatus, path: str) -> str:
    full = status.root / path
    home = status.home or status.root
    return full.relative_to(home).as_posix() if full.is_relative_to(home) else ""


def _git_items(status: GitStatus, drafts: tuple[str, ...]) -> tuple[_Item, ...]:
    remaining = set(drafts)
    items = []
    for change in status.changes:
        path = _project_path(status, change.path)
        items.append(_Item(path, change=change, draft=path in remaining))
        remaining.discard(path)
    items.extend(_Item(path, draft=True) for path in sorted(remaining))
    return tuple(items)


class ChangeReview(Vertical):
    """Keep the lists independent of the selected chat and diff overlay."""

    DEFAULT_CSS = """
    ChangeReview { display: none; height: auto; }
    ChangeReview Horizontal { height: 1; }
    ChangeReview Button { width: 1fr; min-width: 0; padding: 0; }
    ChangeReview #review-ai, ChangeReview #review-selector { width: 3fr; }
    ChangeReview #review-git, ChangeReview #review-diff { width: 2fr; }
    ChangeReview #review-files { height: auto; max-height: 8; border: none; padding: 0; }
    ChangeReview #review-empty { height: auto; color: $text-muted; }
    """

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__(id="change-review")
        self.ide = ide
        self._scope: tuple[str, str] | None = None
        self._mode: DiffMode | None = None
        self._status: GitStatus | None = None
        self._drafts: tuple[str, ...] = ()
        self._ai: tuple[_Item, ...] = ()
        self._git: tuple[_Item, ...] = ()
        self._rows: tuple[_Item, ...] = ()
        self._error = ""

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield Button("AI Edits (0)", id="review-ai", compact=True,
                         tooltip="Proposals from open conversations and files awaiting AI review")
            yield Button("Git (—)", id="review-git", compact=True,
                         tooltip="Staged, unstaged and untracked files, plus project drafts")
        yield OptionList(id="review-files")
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

    def sync(self, badges: WorkspaceModelBadges) -> None:
        if not self.is_mounted:
            return
        ide = self.ide
        scope = (ide._dbt_home, ide._workspace_key) if badges.enabled else None
        if scope != self._scope:
            self._scope = scope
            self._mode = None
            self._status = None
            self._ai = self._git = self._rows = ()
            self.query_one(OptionList).clear_options()
        self.display = scope is not None
        if not scope:
            return
        manager = ide.diff_controller.cached_manager()
        locked = manager.locked_ai_paths() if manager else ()
        self._ai = tuple(sorted(
            [*(_Item(edit.path, proposal=edit) for edit in badges.proposals), *(_Item(path) for path in locked)],
            key=lambda item: item.path,
        ))
        self.query_one("#review-ai", Button).label = f"AI Edits ({len(self._ai)})"
        status, self._error = ide.git_badge.snapshot_for(*scope)
        drafts = ide._unsaved_dbt_draft_paths() if status else ()
        if status is not self._status or drafts != self._drafts:
            self._status, self._drafts = status, drafts
            self._git = _git_items(status, drafts) if status else ()
        self.query_one("#review-git", Button).label = f"Git ({len(self._git)})" if status else "Git (—)"
        self._render_list()

    def _label(self, item: _Item) -> Text:
        if change := item.change:
            label = Text(f"{change.xy} ", style="bold")
            path = item.path or f"[repo] {change.path}"
            label.append(_display(path), style="")
        elif item.proposal:
            label = Text(_display(item.path))
            chat = self.ide.ai_chats.chats[item.proposal.chat_id]
            label.append(f" · {chat.title}", style="dim")
        else:
            label = Text(_display(item.path))
            if not item.draft:
                label.append(" · AI review", style="bold yellow")
        if item.draft:
            label.append(" · draft", style="italic")
        return label

    def _render_list(self) -> None:
        ai = self._mode == DiffMode.AI_REVIEW
        git = self._mode == DiffMode.GIT_DIFF
        self.query_one("#review-ai", Button).variant = "primary" if ai else "default"
        self.query_one("#review-git", Button).variant = "primary" if git else "default"
        rows = self._ai if ai else self._git if git else ()
        listing = self.query_one(OptionList)
        if rows != self._rows:
            index = listing.highlighted or 0
            selected = self._rows[index] if index < len(self._rows) else None
            self._rows = rows
            listing.clear_options().add_options(Option(self._label(row)) for row in rows)
            if rows:
                listing.highlighted = rows.index(selected) if selected in rows else min(index, len(rows) - 1)
        listing.display = self.query_one("#review-actions").display = bool(rows)
        self.query_one("#review-diff").display = git
        self._sync_diff_button()
        note = self.query_one("#review-empty", Static)
        note.display = self._mode is not None and not rows
        if note.display:
            text = "No pending AI edits." if ai else "Working tree clean."
            if git and not self._status:
                text = self._error or "No Git status available for this project."
            note.update(text)

    @on(Button.Pressed, "#review-ai")
    @on(Button.Pressed, "#review-git")
    def _toggle(self, event: Button.Pressed) -> None:
        event.stop()
        mode = DiffMode.AI_REVIEW if event.button.id == "review-ai" else DiffMode.GIT_DIFF
        self._mode = None if mode == self._mode else mode
        if self._mode == DiffMode.GIT_DIFF:
            self.ide.git_badge.request_status()
        self._render_list()
        if self._rows:
            self.query_one(OptionList).focus()

    def _selected(self) -> _Item | None:
        index = self.query_one(OptionList).highlighted
        return self._rows[index] if index is not None and index < len(self._rows) else None

    @on(OptionList.OptionHighlighted, "#review-files")
    def _sync_diff_button(self) -> None:
        item = self._selected()
        self.query_one("#review-diff", Button).disabled = not (item and item.change)

    def _current(self) -> bool:
        ide = self.ide
        return (not ide._closing and not ide._modal_open() and self.is_on_screen and ide.session.dbt_enabled
                and self._scope == (ide._dbt_home, ide.session.source_key()))

    @on(OptionList.OptionSelected, "#review-files")
    def _open(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        item = self._selected()
        if (not self._current() or item is None or event.option_index != event.option_list.highlighted
                or event.option_list.get_option_at_index(event.option_index) is not event.option):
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
                ide.open_ai_chat(chat.id)
                if edit.patch:
                    ide.pending_edits.open(chat, key)
                return
            if not manager or item.path not in manager.locked_ai_paths():
                return
        elif item.change:
            if not item.path or (manager and manager.mode == DiffMode.BRANCH_COMPARE):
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
                self.ide.push_screen(DbtDiffScreen(_display(change.path), diff))

        self.run_worker(preview(), group="review-diff", exclusive=True)

    @on(Button.Pressed, "#review-selector")
    def _selector(self, event: Button.Pressed) -> None:
        event.stop()
        if not self._current() or not self._rows or not self._mode:
            return
        manager = self.ide.diff_controller.cached_manager()
        files: dict[str, FileDiff] = {}
        proposals = {}
        try:
            project = DbtFiles(self.ide._dbt_home)
        except (DbtError, OSError) as exc:
            self.ide._set_status(str(exc))
            return
        for item in self._rows:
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
                old = _project_path(self._status, change.original) if self._status and change and change.original else ""
                files[path] = FileDiff(path, old or path, (
                    "deleted" if "D" in xy and not item.draft else "renamed" if old else
                    "added" if xy == "??" or "A" in xy else "modified"
                ))
        if not files:
            self.ide._set_status("No editable dbt project files in this selection.")
            return
        self.ide.diff_controller.open_dbt_build_selector(review=ReviewSelection(self._mode, files, proposals))
