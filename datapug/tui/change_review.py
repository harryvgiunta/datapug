"""Project file lists for the AI Edits (ShadowGit turn history) and Git sidebar tabs."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from datapug.diff_state import DiffMode
from datapug.extensions import get_dbt_extension
from datapug.fs import ProjectError as DbtError, open_project_files
from datapug.git import GitChange, GitStatus
from datapug.shadow_git import AITurnRecord, FileDiff

from .dialogs import DiffDialog as DbtDiffScreen
from .git_sidebar import GitSidebar
from .git_status import _display, working_patch

WorkspaceModelBadges = Any

if TYPE_CHECKING:
    from .app import DataPugApp


@dataclass(frozen=True, slots=True)
class _Item:
    # An empty project path means a repository-only change in a monorepo.
    path: str
    turn: AITurnRecord | None = None
    pending: bool = False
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


def _format_turn_diff(diffs: list[FileDiff]) -> str:
    if not diffs:
        return "No text differences recorded for this turn."
    chunks: list[str] = []
    for fd in diffs:
        chunks.append(f"=== {fd.path} ({fd.status}) +{fd.additions} -{fd.deletions} ===")
        if fd.binary:
            chunks.append("(binary file)")
            continue
        for hunk in fd.hunks:
            chunks.append(hunk.header)
            for line in hunk.lines:
                prefix = "+" if line.kind == "added" else "-" if line.kind == "removed" else " "
                chunks.append(f"{prefix}{line.text}")
    return "\n".join(chunks)


class ChangeReview(Vertical):
    """Unified sidebar view for ShadowGit AI turn history and Git working-tree changes."""

    DEFAULT_CSS = """
    ChangeReview { display: none; height: 1fr; }
    ChangeReview Horizontal { height: 1; }
    ChangeReview Button { min-width: 0; padding: 0; }
    ChangeReview #ai-review-actions { height: 1; margin-bottom: 0; }
    ChangeReview #ai-review-actions Button { width: 1fr; margin-right: 1; }
    ChangeReview #ai-review-actions Button:last-of-type { margin-right: 0; }
    ChangeReview #review-selector { width: 1fr; }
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
        with Horizontal(id="ai-review-actions"):
            yield Button("Open Chat", id="review-open-chat", compact=True,
                         tooltip="Jump to the conversation that made this AI turn")
            yield Button("Diff", id="review-turn-diff", compact=True,
                         tooltip="Inspect the exact ShadowGit diff for this AI turn")
            yield Button("Keep All", id="review-accept-all", variant="success", compact=True,
                         tooltip="Keep all pending AI edits without staging")
            yield Button("Revert Turn", id="review-revert-turn", variant="error", compact=True,
                         tooltip="Restore all files touched by this AI turn to its pre-turn ShadowGit baseline")
        with Horizontal(id="review-actions"):
            yield Button("dbt selector · all", id="review-selector", compact=True,
                         tooltip="Preview a dbt selection for every changed resource in this list")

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
        locked = set(manager.locked_ai_paths()) if manager else set()
        ai_items: list[_Item] = []
        covered_pending: set[str] = set()
        if manager is not None:
            for turn in manager.turn_history():
                is_pending = turn.status == "pending"
                for path in turn.paths:
                    item_pending = is_pending or path in locked
                    if item_pending:
                        covered_pending.add(path)
                    ai_items.append(_Item(path, turn=turn, pending=item_pending))
        for path in sorted(locked - covered_pending):
            ai_items.insert(0, _Item(path, pending=True))
        self._ai = tuple(ai_items)
        status, self._error = ide.git_badge.snapshot_for(*scope)
        drafts = ide._unsaved_dbt_draft_paths() if status else ()
        if status is not self._status or drafts != self._drafts:
            self._status, self._drafts = status, drafts
            self._git = _git_items(status, drafts) if status else ()
        if self._mode is not None:
            self._render_list()

    def _label(self, item: _Item) -> Text:
        turn = item.turn
        if item.pending or (turn and turn.status == "pending"):
            prefix, style = "Pending · ", "bold yellow"
        elif turn and turn.status == "reverted":
            prefix, style = "Reverted · ", "dim"
        else:
            prefix, style = "Applied · ", "bold green"
        label = Text(prefix, style=style)
        label.append(_display(item.path), style="dim" if (turn and turn.status == "reverted") else "default")
        if turn is not None:
            title = turn.chat_title or "Chat"
            label.append(f" · #{turn.turn_number} {title}", style="dim")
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
        self.query_one("#ai-review-actions").display = ai and bool(self._ai)
        self.query_one("#review-actions").display = bool(self._git if git else self._ai)
        self._sync_action_buttons()
        note = self.query_one("#review-empty", Static)
        note.display = ai and not self._ai
        if note.display:
            note.update("No AI edits recorded yet.")

    def select_mode(self, mode: DiffMode | None) -> None:
        self._mode = mode
        self.display = mode is not None
        self.git.display = mode == DiffMode.GIT_DIFF
        if mode == DiffMode.GIT_DIFF:
            self.ide.git_badge.request_status()
            self.sync(self.ide.model_badges)
        elif mode is not None:
            self.sync(self.ide.model_badges)
            self._render_list()

    def _selected(self) -> _Item | None:
        if self._mode == DiffMode.GIT_DIFF:
            return self.git.working.selected
        index = self.proposals.highlighted
        return self._rows[index] if index is not None and index < len(self._rows) else None

    @on(OptionList.OptionHighlighted, "#ai-edit-files")
    @on(OptionList.OptionHighlighted, "#review-files")
    def _sync_action_buttons(self) -> None:
        item = self._selected()
        if self._mode == DiffMode.GIT_DIFF:
            try:
                self.query_one("#review-diff", Button).disabled = not (item and item.change and item.change.unstaged)
            except Exception:
                pass
            return
        if self._mode == DiffMode.AI_REVIEW:
            turn = item.turn if item else None
            manager = self.ide.diff_controller.cached_manager()
            has_pending = bool(manager and manager.mode == DiffMode.AI_REVIEW and manager.locked_ai_paths())
            self.query_one("#review-open-chat", Button).disabled = not (turn and turn.chat_id)
            self.query_one("#review-turn-diff", Button).disabled = turn is None
            accept_btn = self.query_one("#review-accept-all", Button)
            accept_btn.display = has_pending
            accept_btn.disabled = not has_pending
            self.query_one("#review-revert-turn", Button).disabled = not (turn and turn.status != "reverted")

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
            try:
                project = open_project_files(ide._dbt_home, require_project=True)
                assert project is not None
                file = project.editable_path(item.path)
            except (DbtError, OSError):
                if item.turn is not None:
                    self._show_turn_diff()
                return
            if not file.is_file() and item.turn is not None and not item.pending:
                self._show_turn_diff()
                return
            if not item.pending and manager and not ide.diff_controller.is_git_diff_wanted():
                ide.diff_controller.toggle_git_diff()
            ide.open_dbt_file(ide._dbt_home, item.path)
            return
        if item.change:
            if not item.path or (manager and manager.mode != DiffMode.GIT_DIFF):
                self._show_diff()
                return
            try:
                project = open_project_files(ide._dbt_home, require_project=True)
                assert project is not None
                file = project.editable_path(item.path)
                if not item.draft and not file.is_file():
                    self._show_diff()
                    return
            except (DbtError, OSError):
                self._show_diff()
                return
        if self._mode == DiffMode.GIT_DIFF and manager and not ide.diff_controller.is_git_diff_wanted():
            ide.diff_controller.toggle_git_diff()
        ide.open_dbt_file(ide._dbt_home, item.path)

    @on(Button.Pressed, "#review-open-chat")
    def _open_chat(self, event: Button.Pressed) -> None:
        event.stop()
        item = self._selected()
        if not self._current() or not item or not item.turn or not item.turn.chat_id:
            return
        self.ide.open_ai_chat(item.turn.chat_id, reveal=True)

    @on(Button.Pressed, "#review-turn-diff")
    def _show_turn_diff(self, event: Button.Pressed | None = None) -> None:
        if event is not None:
            event.stop()
        item = self._selected()
        if not self._current() or not item or not item.turn:
            return
        turn = item.turn
        diffs = self.ide.diff_controller.diff_omp_turn(self.ide._dbt_home, turn.turn_id)
        title = f"Turn #{turn.turn_number} · {turn.chat_title or 'AI Turn'}"
        self.ide.push_screen(DbtDiffScreen(title, _format_turn_diff(diffs)))

    @on(Button.Pressed, "#review-accept-all")
    def _accept_all(self, event: Button.Pressed) -> None:
        event.stop()
        if not self._current():
            return
        self.ide.diff_controller.handle_bar_action("accept-all")

    @on(Button.Pressed, "#review-revert-turn")
    def _revert_turn(self, event: Button.Pressed) -> None:
        event.stop()
        item = self._selected()
        if not self._current() or not item or not item.turn or item.turn.status == "reverted":
            return
        self.ide.diff_controller.revert_omp_turn(self.ide._dbt_home, item.turn.turn_id)

    @on(Button.Pressed, "#review-diff")
    def _show_diff(self) -> None:
        item, status = self._selected(), self._status
        if not self._current() or not item or not item.change or not item.change.unstaged or not status:
            return
        change, home = item.change, self.ide._dbt_home

        async def preview() -> None:
            try:
                diff = await asyncio.to_thread(working_patch, home, status, change)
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
        rows = self._git if self._mode == DiffMode.GIT_DIFF else self._ai
        if not self._current() or not rows or not self._mode:
            return
        manager = self.ide.diff_controller.cached_manager()
        files: dict[str, FileDiff] = {}
        try:
            project = open_project_files(self.ide._dbt_home, require_project=True)
            assert project is not None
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
            if self._mode == DiffMode.AI_REVIEW:
                if item.turn and item.turn.status == "reverted":
                    continue
                if manager and manager.mode == DiffMode.AI_REVIEW and (diff := manager.file_diff(path)):
                    files[path] = diff
                else:
                    files.setdefault(path, FileDiff(path, path, "modified"))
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
        dbt_ext = get_dbt_extension()
        if dbt_ext is None:
            self.ide._set_status("dbt build selection requires the datapug-dbt extension.")
            return
        ReviewSelection = dbt_ext.lineage_diff_module().ReviewSelection
        self.ide.diff_controller.open_dbt_build_selector(review=ReviewSelection(self._mode, files, {}))
