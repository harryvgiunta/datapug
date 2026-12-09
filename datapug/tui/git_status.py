"""Inspect saved Git changes and explicitly create a branch for one project."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.message import Message
from textual.widgets import Button, Input, OptionList, Static

from datapug.dbt import DbtError
from datapug.dbt_git import GitChange, GitStatus, create_git_branch, git_change_diff, git_status
from .dbt import DbtDialog, DbtDiffScreen


_KINDS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "copied", "T": "type changed"}
_CONFLICTS = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}


def _display(path: str) -> str:
    # Keep a filename with newlines, terminal controls or undecodable bytes on one safe line.
    return path if path.isprintable() else repr(path)


def _change_label(change: GitChange) -> str:
    xy = change.xy
    path = _display(change.path)
    if change.original:
        path = f"{_display(change.original)} → {path}"
    if xy == "??":
        state = "Untracked"
    elif xy in _CONFLICTS:
        state = f"Conflict ({xy})"
    else:
        state = " · ".join(f"{side}: {_KINDS.get(code, code)}" for side, code in zip(("Staged", "Working tree"), xy)
                           if code != " ")
    return f"{state}  {path}"


class GitStatusScreen(DbtDialog):
    BINDINGS = [Binding("f5", "refresh_status", "Refresh")]
    AUTO_FOCUS = "#git-changes"
    DEFAULT_CSS = """
    GitStatusScreen {
        .dbt-dialog { height: 90%; padding: 0 1; }
        #git-summary { text-style: bold; margin-bottom: 0; }
        #git-changes { height: 1fr; }
        #dbt-message { margin-bottom: 0; }
        .dbt-buttons Button { width: auto; min-width: 7; }
    }
    """

    def __init__(self, home: str, status: GitStatus, *, current: Callable[[], bool],
                 publish: Callable[[GitStatus | None, str], None]) -> None:
        super().__init__()
        self.home, self._root = home, status.root
        self.status: GitStatus | None = status
        self._is_current, self._publish = current, publish
        self._busy = self._creating = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static(id="git-summary", markup=False)
            changes = OptionList(id="git-changes", markup=False)
            changes.border_title = "Repository changes"
            changes.tooltip = _display(str(self._root))
            yield changes
            yield Input(placeholder="New branch name", id="git-branch-name")
            with Horizontal(classes="dbt-buttons"):
                yield Button("Create and switch", id="git-create-branch", variant="primary")
                yield Button("Refresh", id="git-refresh")
                yield Button("Close", id="git-close")
            yield Static(id="dbt-message", markup=False)

    def on_mount(self) -> None:
        self._show_status(self.status)
        self.call_after_refresh(self.action_refresh_status)

    def _show_status(self, status: GitStatus | None) -> None:
        self.status = status
        changes = self.query_one("#git-changes", OptionList)
        changes.clear_options()
        if status is None:
            summary = "Git · Status unavailable"
        else:
            n = len(status.changes)
            state = f"Dirty · {n} changed path{'s' if n != 1 else ''}" if n else "Clean · No changes"
            summary = f"Git · {status.branch} · {state}"
            changes.add_options(_change_label(change) for change in status.changes)
        self.query_one("#git-summary", Static).update(summary)
        self.query_one("#git-create-branch", Button).disabled = self._busy or status is None

    def _active(self) -> bool:
        if not self.is_mounted or self.app.screen is not self:
            return False
        if not self._is_current():
            self._show_status(None)
            self._message("The active project changed. Close this dialog and reopen Git status.")
            return False
        return True

    def _start(self, message: str, job: Callable[[], Awaitable[None]], *, creating: bool = False) -> None:
        if self._busy or not self._active():
            return
        self._busy, self._creating = True, creating
        self.query_one("#git-create-branch", Button).disabled = True
        self.query_one("#git-refresh", Button).disabled = True
        self.query_one("#git-close", Button).disabled = creating
        self._message(message)

        async def run() -> None:
            try:
                if self._active():
                    await job()
            except (DbtError, OSError) as exc:
                if self._active():
                    self._message(str(exc) if isinstance(exc, DbtError) else "Git could not access the repository.")
            finally:
                self._busy = self._creating = False
                if self.is_mounted:
                    self.query_one("#git-create-branch", Button).disabled = self.status is None
                    self.query_one("#git-refresh", Button).disabled = False
                    self.query_one("#git-close", Button).disabled = False

        self.run_worker(run())

    async def _reload(self, notice: str = "") -> None:
        error = ""
        try:
            status = await asyncio.to_thread(git_status, self.home)
            if status is None or status.root != self._root:
                raise DbtError("The original Git repository is no longer available here.")
        except (DbtError, OSError) as exc:
            status = None
            error = str(exc) if isinstance(exc, DbtError) else "Git could not access the repository."
            notice = f"{notice} {error}".strip()
        if self._active():
            self._show_status(status)
            self._message(notice)
            self._publish(status, error)

    @on(Button.Pressed, "#git-refresh")
    def action_refresh_status(self) -> None:
        self._start("Reading Git status…", self._reload)

    @on(OptionList.OptionSelected, "#git-changes")
    def _preview(self, event: OptionList.OptionSelected) -> None:
        status = self.status
        if status is None or not 0 <= event.option_index < len(status.changes):
            return
        change = status.changes[event.option_index]

        async def show_diff() -> None:
            diff = await asyncio.to_thread(git_change_diff, self.home, status, change)
            if self._active():
                self._message("")
                self.app.push_screen(DbtDiffScreen(_display(change.path), diff))

        self._start("Reading saved changes…", show_diff)

    @on(Input.Submitted, "#git-branch-name")
    @on(Button.Pressed, "#git-create-branch")
    def _create(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return
        field = self.query_one("#git-branch-name", Input)
        name = field.value
        if not name:
            self._message("Enter a new branch name.")
            field.focus()
            return

        async def create() -> None:
            await asyncio.to_thread(create_git_branch, self.home, status, name)
            if self._active():
                if field.value == name:
                    field.value = ""
                await self._reload(f"Created and switched to {_display(name)}.")

        self._start("Creating branch…", create, creating=True)

    @on(Button.Pressed, "#git-close")
    def action_cancel(self) -> None:
        if not self._creating:
            self.dismiss(None)


class GitStatusButton(Button):
    """One background status read at a time, scoped to the active project."""

    class HeadChanged(Message):
        """A different HEAD, worktree, or repository availability was observed."""

    class SnapshotChanged(Message):
        """Saved-file changes changed in the existing background status snapshot."""

    def __init__(self, tooltip: str) -> None:
        super().__init__(id="git-status", compact=True, tooltip=tooltip)
        self.display = False
        self._target: tuple[str, str] | None = None
        self._snapshot: tuple[GitStatus | None, str] = (None, "")
        self._reading = self._pending = False

    def on_mount(self) -> None:
        self.set_interval(15, self.request_status)
        self.request_status()

    def set_project(self, home: str, workspace: str) -> None:
        target = (home, workspace) if home else None
        if target != self._target:
            self._target = target
            self._publish(None, "")
            self.request_status()

    def request_status(self) -> None:
        if self._target is None or not self.is_mounted:
            return
        self._pending = True
        if not self._reading:
            self._reading = True
            self.run_worker(self._read_status())

    async def _read_status(self) -> None:
        try:
            while self._pending and self._target is not None:
                self._pending = False
                target, previous = self._target, self._snapshot
                try:
                    status = await asyncio.to_thread(git_status, target[0])
                    error = ""
                except (DbtError, OSError) as exc:
                    status = None
                    error = str(exc) if isinstance(exc, DbtError) else "Git could not access the repository."
                # A retarget, a save, or a fresher dialog read supersedes this result.
                if (self.is_mounted and target is self._target and previous is self._snapshot
                        and not self._pending):
                    self._publish(status, error)
        finally:
            self._reading = False

    def _publish(self, status: GitStatus | None, error: str) -> None:
        previous, _ = self._snapshot
        if ((previous.root, previous.worktree_id, previous.head) if previous else None) != (
            (status.root, status.worktree_id, status.head) if status else None
        ):
            self.post_message(self.HeadChanged())
        self._snapshot = status, error
        if status != previous:
            self.post_message(self.SnapshotChanged())
        self.display = status is not None or bool(error)
        dirty = bool(status and status.changes)
        self.set_class(dirty or bool(error), "git-warning")
        if status is not None:
            self.label = Content(f"Git: {'dirty' if dirty else 'clean'} · {_display(status.branch)}")
        elif error:
            self.label = Content("Git: status unavailable")

    def open_status(self) -> None:
        target = self._target
        status, error = self._snapshot
        if target is None:
            return
        if status is None:
            if error:
                self.notify(error, title="Git status", severity="warning")
            self.request_status()
            return
        self.app.push_screen(GitStatusScreen(target[0], status, publish=self._publish,
                                             current=lambda: self.is_mounted and target is self._target))
