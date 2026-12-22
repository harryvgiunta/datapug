"""Everyday Git operations for the project sidebar; Alt+G remains the full repository dialog."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from textual import events, on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.widgets import Button, Input, OptionList, Static

from datapug.fs import ProjectError as DbtError
from datapug.git import (
    GitChange,
    GitOpResult,
    GitStatus,
    git_commit,
    git_pull_ff_only,
    git_push,
    git_stage_all,
    git_stage_path,
    git_unstage_all,
    git_unstage_path,
)

from .git_status import _PATH_HINT, GitOption, GitPathList, StagedReview, _commit_label, _display, _short_paths, staged_patch

if TYPE_CHECKING:
    from .app import DataPugApp
    from .change_review import _Item


class GitFiles(GitPathList):
    """Keep ChangeReview's project items aligned with their displayed versions."""

    def __init__(self, detail: Static, *, staged: bool) -> None:
        super().__init__("git-ready" if staged else "review-files", detail, staged=staged)
        self.items: tuple[_Item, ...] = ()

    def set_files(self, items: tuple[_Item, ...], status: GitStatus, names: dict[str, str], both: set[str]) -> None:
        self.items = items
        self.populate([
            GitOption(status, item.change, names, staged=self.staged, draft=item.draft, draft_path=item.path,
                      split=bool(item.change and item.change.path in both))
            for item in items
        ])

    @property
    def selected(self) -> _Item | None:
        index = self.highlighted
        return self.items[index] if index is not None and index < len(self.items) else None


class GitSidebar(Vertical):
    DEFAULT_CSS = """
    GitSidebar { height: 1fr; display: none; overflow-y: auto; }
    GitSidebar Horizontal { height: 1; }
    GitSidebar Button { min-width: 0; width: auto; padding: 0; }
    GitSidebar .git-wide { width: 1fr; }
    GitSidebar .git-section { height: 1; margin-top: 1; background: $panel; }
    GitSidebar .git-section Button { margin-left: 1; }
    GitSidebar.compact .git-section, GitSidebar.compact #git-sidebar-message { margin-top: 0; }
    GitSidebar #git-sidebar-path { height: auto; max-height: 3; overflow-y: auto; color: $text-muted; }
    GitSidebar .git-section Static { width: 1fr; text-style: bold; text-wrap: nowrap; text-overflow: ellipsis; }
    GitSidebar #git-sidebar-message { width: 1fr; height: 1; border: none; padding: 0 1; margin: 1 0 0 0; }
    GitSidebar #git-sidebar-hint, GitSidebar #git-sidebar-result { height: auto; max-height: 3; color: $text-muted; }
    GitSidebar #git-sidebar-hint.warning, GitSidebar #git-sidebar-result.warning { color: $warning; }
    GitSidebar GitFiles { height: 1fr; min-height: 1; border: none; padding: 0; }
    GitSidebar #git-sidebar-refresh { margin: 0 1; }
    GitSidebar #git-sidebar-sync { dock: bottom; background: $surface; }
    GitSidebar #git-sidebar-upstream { width: 1fr; color: $text-muted; text-wrap: nowrap; text-overflow: ellipsis; }
    GitSidebar #git-sidebar-sync Button { margin-left: 1; }
    GitSidebar #git-sidebar-init { width: 100%; margin-top: 1; }
    """

    def __init__(self, ide: DataPugApp) -> None:
        super().__init__(id="git-sidebar")
        self.ide = ide
        self.path_bar = Static(_PATH_HINT, id="git-sidebar-path", markup=False)
        self.ready = GitFiles(self.path_bar, staged=True)
        self.working = GitFiles(self.path_bar, staged=False)
        self.branch = Button("Git", id="git-sidebar-branch", classes="git-wide", compact=True)
        self.message = Input(placeholder="Commit message", id="git-sidebar-message", compact=True, select_on_focus=False)
        self.commit = Button("Commit", id="git-sidebar-commit", variant="success", classes="git-wide", compact=True)
        self.status: GitStatus | None = None
        self._target: tuple[str, str] | None = None
        self._items: tuple[_Item, ...] = ()
        self._can_commit = False

    def compose(self) -> ComposeResult:
        with Horizontal():
            yield self.branch
            yield Button("Refresh", id="git-sidebar-refresh", compact=True)
            yield Button("More…", id="git-sidebar-more", compact=True,
                         tooltip="Branches, remotes, discard, pull requests and terminal · Alt+G")
        yield Button("Initialize Git…", id="git-sidebar-init", compact=True, variant="primary")
        yield Static("", id="git-sidebar-result", markup=False)
        with Horizontal(id="git-working-header", classes="git-section"):
            yield Static("", id="git-working-count", markup=False)
            yield Button("Saved diff", id="review-diff", compact=True,
                         tooltip="Changes only · index → saved working tree, excluding staged changes and unsaved drafts")
            yield Button("Stage all", id="git-sidebar-add-all", compact=True,
                         tooltip="Stage saved project files only; skip unsaved drafts and private paths")
        yield self.working
        with Horizontal(id="git-ready-header", classes="git-section"):
            yield Static("", id="git-ready-count", markup=False)
            yield Button("Review staged", id="git-sidebar-staged-diff", compact=True)
            yield Button("Unstage all", id="git-sidebar-unstage-all", compact=True,
                         tooltip="Unstage all project files without undoing edits")
        yield self.ready
        yield self.path_bar
        yield Static("", id="git-sidebar-hint", markup=False)
        yield self.message
        with Horizontal(id="git-sidebar-submit"):
            yield self.commit
        with Horizontal(id="git-sidebar-sync"):
            yield Static("", id="git-sidebar-upstream", markup=False)
            yield Button("Pull", id="git-sidebar-pull", compact=True)
            yield Button("Push", id="git-sidebar-push", compact=True, variant="primary")

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.height < 20, "compact")
        self.query_one("#review-diff", Button).label = "Diff" if event.size.width < 34 else "Saved diff"
        self.query_one("#git-sidebar-unstage-all", Button).label = "− All" if event.size.width < 38 else "Unstage all"
        self.query_one("#git-sidebar-unstage-all").display = event.size.width >= 29

    def reset(self) -> None:
        self._target = self.status = None
        self._items = ()
        self.message.value = ""
        self._notice("")

    def _notice(self, text: str, *, error: bool = False) -> None:
        result = self.query_one("#git-sidebar-result", Static)
        result.display = bool(text)
        result.set_class(error, "warning")
        result.update(text)
        result.tooltip = Content(text) if text else None

    def sync(self, target: tuple[str, str], status: GitStatus | None, items: tuple[_Item, ...], error: str) -> None:
        if self._target != target or (self.status and status and
                                     (self.status.ref, self.status.worktree_id) != (status.ref, status.worktree_id)):
            self.reset()
        self._target = target
        badge = self.ide.git_badge
        if status and (items != self._items or self.status is None or status.head != self.status.head):
            staged = tuple(item for item in items if item.change and item.change.staged)
            working = tuple(item for item in items if item.draft or item.change and item.change.unstaged)
            work_paths = {item.change.path for item in working if item.change}
            both = {item.change.path for item in staged if item.change and item.change.path in work_paths}
            names = _short_paths(name for item in items for name in (
                (item.change.path, item.change.original) if item.change else (item.path,)
            ) if name)
            self.working.set_files(working, status, names, both)
            self.ready.set_files(staged, status, names, both)
        self.status, self._items = status, items
        self.disabled = badge.operation_busy
        self.branch.disabled = self.query_one("#git-sidebar-more").disabled = status is None
        composing = bool(status and self.ready.items)
        self.message.display = self.commit.display = self.query_one("#git-sidebar-submit").display = composing
        self.path_bar.display = bool(status and items)
        self.query_one("#git-sidebar-sync").display = status is not None
        self.query_one("#git-ready-header").display = self.ready.display = composing
        self.query_one("#git-working-header").display = self.working.display = bool(status and self.working.items)
        init = self.query_one("#git-sidebar-init", Button)
        init.display = False
        hint = self.query_one("#git-sidebar-hint", Static)
        hint.display = True
        self.branch.label = Content(f"Git · {_display(status.branch)} ▾" if status else "Git")
        if status is None:
            self._can_commit = False
            self.commit.disabled = True
            problem = self.ide.diff_controller.missing_git_problem()
            no_cli = problem and problem[0] == "no_git_cli"
            init.display = bool(badge.status_ready and not error and problem and problem[0] == "no_repo")
            hint.update(error or ("Install Git and restart DataPug." if no_cli else
                                  "No repository in this project." if init.display else "Reading Git status…"))
            return
        self.branch.tooltip = Content(f"{_display(status.branch)} · Switch or create a branch")
        n = len(self.ready.items)
        dirty = any(item.draft for item in items)
        conflicts = any(change.conflict for change in status.changes)
        restricted = any(c.staged and not status.project_file(c) for c in status.changes)
        self._can_commit = bool(n and not conflicts and not restricted and status.ref)
        self.commit.label = _commit_label(n)
        self._message_changed()
        self.query_one("#git-sidebar-staged-diff").disabled = not n
        self.query_one("#git-ready-count", Static).update(f"Staged {n}")
        self.query_one("#git-working-count", Static).update(f"Changes {len(self.working.items)}")
        self.query_one("#git-sidebar-add-all").disabled = conflicts or not self.working.actionable
        self.query_one("#git-sidebar-unstage-all").disabled = conflicts or not self.ready.actionable
        push = self.query_one("#git-sidebar-push", Button)
        pull = self.query_one("#git-sidebar-pull", Button)
        push.label = (f"↑ Push ({status.ahead})" if status.ahead else "↑ Push") if status.upstream else "↑ Publish"
        pull.label = f"↓ Pull ({status.behind})" if status.behind else "↓ Pull"
        push.display = bool(status.ref and status.remotes and status.head != "(initial)"
                            and (not status.upstream or status.ahead != 0))
        pull.display = bool(status.upstream)
        upstream = self.query_one("#git-sidebar-upstream", Static)
        summary = _display(status.upstream or status.remote) or "No remote"
        if status.upstream and status.ahead == status.behind == 0:
            summary += " · up to date"
        elif status.remote and not status.upstream:
            summary += " · unpublished"
        upstream.update(summary)
        upstream.tooltip = Content(summary)
        pull.disabled = not status.ref or not status.upstream or conflicts or dirty
        push.disabled = not push.display or conflicts
        pull.tooltip = Content(f"Fast-forward only · {_display(status.upstream)}" if status.upstream else "No upstream branch")
        push.tooltip = Content(_display(status.upstream or status.remote) or "No remote configured")
        hint.set_class(conflicts or restricted or dirty or not status.ref, "warning")
        if conflicts:
            text = "Resolve merge conflicts first. Use More… → Terminal."
        elif not status.ref:
            text = "Detached HEAD. Choose a branch in More… before committing."
        elif restricted:
            text = "Staged files outside this project or protected. Review in More… before committing."
        elif dirty:
            text = "Unsaved drafts excluded. Save to stage."
        elif not items:
            text = "Working tree clean."
        elif not n:
            text = "Stage saved changes to commit." if self.working.actionable else "No eligible project files. Inspect in More…"
        else:
            text = ""
        hint.display = bool(text)
        hint.update(text)

    @on(Input.Changed, "#git-sidebar-message")
    def _message_changed(self) -> None:
        self.commit.disabled = not self._can_commit or not self.message.value.strip()

    def _current(self) -> bool:
        return (not self.ide._closing and self.ide.session.dbt_enabled
                and self._target == (self.ide._dbt_home, self.ide.session.source_key()))

    def _active(self) -> bool:
        return self._current() and self.display and self.is_on_screen and not self.ide._modal_open()

    def _run(self, label: str, operation: Callable[[], GitOpResult], *,
             message: str = "", reconcile: bool = False) -> None:
        badge, target, status = self.ide.git_badge, self._target, self.status
        if not target or not status or badge.operation_busy or not self._active():
            return
        if status != badge.snapshot_for(*target)[0]:
            self._notice("Git changed. Review the refreshed list.", error=True)
            return
        badge.operation_busy = self.disabled = True
        self._notice(label)

        async def perform() -> None:
            try:
                try:
                    result = await asyncio.to_thread(operation)
                except (DbtError, OSError) as exc:
                    result = GitOpResult(False, str(exc) if isinstance(exc, DbtError) else "Git could not access this repository.")
                if self._current() and target == self._target:
                    if result.ok and message and self.message.value.strip() == message:
                        self.message.value = ""
                    notice = (f"Committed locally · not pushed. {result.message}"
                              if result.ok and message else result.message)
                    if result.needs_interactive:
                        notice += " Use More… → Terminal."
                    self._notice(notice, error=not result.ok)
                    if reconcile:
                        # A failing hook can still have rewritten project files.
                        self.ide.reconcile_workspace(target[0], repo_root=status.root, git_changed=True,
                                                     check_repo_kind=True, refresh_destination=True)
                    await badge.refresh_after_operation(target)
            finally:
                badge.operation_busy = self.disabled = False

        self.run_worker(perform())

    @on(GitPathList.StageRequested)
    def _stage(self, event: GitPathList.StageRequested) -> None:
        event.stop()
        listing = event.listing
        status = self.status
        if not self._active() or status is None or not isinstance(listing, GitFiles) or event.option not in listing.options:
            return
        item = listing.items[listing.options.index(event.option)]
        change = item.change
        if not change or not status.project_file(change):
            return
        home = self.ide._dbt_home
        if listing.staged:
            self._run("Unstaging…", partial(git_unstage_path, home, status, change.path))
        elif not item.draft and item.path not in self.ide._unsaved_dbt_draft_paths():
            self._run("Staging…", partial(git_stage_path, home, status, change.path, project_only=True))

    @on(Button.Pressed, "#git-sidebar-add-all")
    def _add_all(self) -> None:
        if self.status:
            self._run("Staging project files…", partial(git_stage_all, self.ide._dbt_home, self.status,
                                                        drafts=self.ide._unsaved_dbt_draft_paths()))

    @on(Button.Pressed, "#git-sidebar-unstage-all")
    def _unstage_all(self) -> None:
        if self.status:
            self._run("Unstaging project files…", partial(git_unstage_all, self.ide._dbt_home, self.status, project_only=True))

    @on(Button.Pressed, "#git-sidebar-commit")
    @on(Input.Submitted, "#git-sidebar-message")
    def _commit(self, event: Button.Pressed | Input.Submitted) -> None:
        event.stop()
        message = self.message.value.strip()
        if self.status and self._can_commit and message:
            self._run("Committing locally…", partial(git_commit, self.ide._dbt_home, self.status, message),
                      message=message, reconcile=True)

    @on(OptionList.OptionSelected, "#git-ready")
    def _inspect_file(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        selected = self.ready.selected
        if event.option is self.ready.highlighted_option and selected and selected.change:
            self._staged_preview(selected.change.path)

    @on(Button.Pressed, "#git-sidebar-staged-diff")
    def _review_staged(self) -> None:
        self._staged_preview(None)

    def _staged_preview(self, path: str | None) -> None:
        status, home = self.status, self.ide._dbt_home
        selected = self.ready.selected
        if not status or not self._active() or not selected or not selected.change:
            return
        origin = selected.change.path

        def reviewed(result: GitChange | str | None) -> None:
            if not self._active():
                return
            if result is None:
                self.ready.return_to(origin)
            elif self.status != status:
                self._notice("Git changed. Review the refreshed list.", error=True)
            elif result == "message":
                self.message.focus()
            elif isinstance(result, GitChange) and status.project_file(result):
                self.ready.return_to(result.path)
                self._run("Unstaging…", partial(git_unstage_path, home, status, result.path))

        async def preview() -> None:
            try:
                patch = await asyncio.to_thread(staged_patch, home, status, path)
            except (DbtError, OSError) as exc:
                if self._active() and status == self.status:
                    self._notice(str(exc), error=True)
                return
            if self._active() and status == self.status and selected == self.ready.selected:
                self.ide.push_screen(StagedReview(status, path, patch, repository=False), reviewed)

        self.run_worker(preview(), group="staged-preview", exclusive=True)

    @on(Button.Pressed, "#git-sidebar-branch")
    @on(Button.Pressed, "#git-sidebar-more")
    def _more(self) -> None:
        if self._active():
            self.ide.action_git_status()

    @on(Button.Pressed, "#git-sidebar-init")
    def _init(self) -> None:
        if self._active() and not self.status:
            self.ide.diff_controller.open_init_git()

    @on(Button.Pressed, "#git-sidebar-refresh")
    def _refresh(self) -> None:
        self._notice("")
        self.ide.git_badge.request_status()

    @on(Button.Pressed, "#git-sidebar-pull")
    def _pull(self) -> None:
        if self.status and not self.ide._unsaved_dbt_draft_paths():
            self._run("Pulling (fast-forward only)…", partial(git_pull_ff_only, self.ide._dbt_home, self.status),
                      reconcile=True)

    @on(Button.Pressed, "#git-sidebar-push")
    def _push(self) -> None:
        status = self.status
        if self.query_one("#git-sidebar-push").is_disabled:
            return
        if status and not status.upstream and len(status.remotes) > 1:
            self._more()  # Explicit remote choice for the first publish.
        elif status:
            self._run("Pushing…" if status.upstream else "Publishing…", partial(git_push, self.ide._dbt_home, status))
