"""Git Sync & Publish dialog and background repository status badge."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.message import Message
from textual.widgets import Button, Input, OptionList, Select, Static, Switch

from datapug.dbt import DbtError
from datapug.dbt_git import (
    GitBranch,
    GitChange,
    GitStatus,
    create_git_branch,
    create_pull_request,
    detect_pr_host_cli,
    format_fetch_freshness,
    git_change_diff,
    git_commit,
    git_fetch,
    git_pull_ff_only,
    git_push,
    git_stage_path,
    git_staged_diff,
    git_status,
    git_unstage_path,
    list_git_branches,
    pr_check_status,
    switch_git_branch,
)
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


def _sync_summary_suffix(status: GitStatus) -> str:
    parts: list[str] = []
    if status.upstream:
        ab = ""
        if status.ahead is not None and status.behind is not None:
            ab = f" (↑{status.ahead} ↓{status.behind})"
        parts.append(f"{status.upstream}{ab}")
    elif status.remote:
        parts.append(f"remote: {status.remote} (unpublished)")
    else:
        parts.append("no remote")
    parts.append(format_fetch_freshness(status.fetch_freshness))
    return " · ".join(parts)


class GitCreatePrScreen(DbtDialog):
    """Create a PR/MR through the repository's installed host CLI (gh or glab)."""

    AUTO_FOCUS = "#pr-title"
    DEFAULT_CSS = """
    GitCreatePrScreen .dbt-dialog { width: 82; }
    GitCreatePrScreen #pr-draft-row { height: 1; margin-bottom: 1; }
    GitCreatePrScreen #pr-draft-label { width: auto; padding: 0 1; color: $text-muted; }
    """

    def __init__(self, host_kind: str, branch: str, default_base: str = "") -> None:
        super().__init__()
        self.host_kind = host_kind
        self.branch = branch
        self.default_base = default_base

    def compose(self) -> ComposeResult:
        label = "Pull Request (gh)" if self.host_kind == "gh" else "Merge Request (glab)"
        with Vertical(classes="dbt-dialog"):
            yield Static(f"Create {label} from {self.branch}", markup=False)
            yield Input(placeholder="PR title", id="pr-title", compact=True)
            yield Input(value=self.default_base, placeholder="Base branch (leave empty for default)", id="pr-base", compact=True)
            yield Input(placeholder="Short summary / body (optional)", id="pr-body", compact=True)
            with Horizontal(id="pr-draft-row"):
                yield Switch(value=False, id="pr-draft")
                yield Static("Open as draft", id="pr-draft-label", markup=False)
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Create", id="pr-create", variant="primary", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    @on(Input.Submitted, "#pr-title")
    @on(Button.Pressed, "#pr-create")
    def _submit(self) -> None:
        title = self.query_one("#pr-title", Input).value.strip()
        if not title:
            self._message("Enter a pull request title.")
            return
        base = self.query_one("#pr-base", Input).value.strip()
        body = self.query_one("#pr-body", Input).value
        draft = bool(self.query_one("#pr-draft", Switch).value)
        self.dismiss((title, body, base, draft))


class GitStatusScreen(DbtDialog):
    BINDINGS = [
        Binding("f5", "refresh_status", "Refresh"),
        Binding("s", "stage_selected", "Stage", show=False),
        Binding("u", "unstage_selected", "Unstage", show=False),
    ]
    AUTO_FOCUS = "#git-changes"
    DEFAULT_CSS = """
    GitStatusScreen {
        .dbt-dialog { width: 96; height: 92%; padding: 0 1; }
        #git-summary { text-style: bold; margin-bottom: 0; }
        #git-meta { color: $text-muted; margin-bottom: 0; }
        #git-sync-row, #git-stage-row, #git-branch-row, #git-commit-row { height: auto; margin-top: 0; }
        #git-changes { height: 1fr; min-height: 4; }
        #git-branch-select { width: 1fr; }
        #git-branch-name, #git-commit-message { width: 1fr; }
        #dbt-message { margin-bottom: 0; }
        .dbt-buttons Button, #git-sync-row Button, #git-stage-row Button, #git-branch-row Button, #git-commit-row Button {
            width: auto; min-width: 6; margin-right: 1;
        }
    }
    """

    def __init__(
        self,
        home: str,
        status: GitStatus,
        *,
        current: Callable[[], bool],
        publish: Callable[[GitStatus | None, str], None],
        reconcile: Callable[[Path, bool], object] | None = None,
        open_terminal: Callable[[Path, str], None] | None = None,
    ) -> None:
        super().__init__()
        self.home, self._root = home, status.root
        self.status: GitStatus | None = status
        self._is_current, self._publish = current, publish
        self._reconcile = reconcile
        self._open_terminal = open_terminal
        self._branches: tuple[GitBranch, ...] = ()
        self._host_kind: str = ""
        self._busy = self._creating = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static(id="git-summary", markup=False)
            yield Static(id="git-meta", markup=False)
            with Horizontal(id="git-sync-row"):
                yield Button("Fetch", id="git-fetch", compact=True)
                yield Button("Pull (--ff-only)", id="git-pull", compact=True)
                yield Button("Push", id="git-push", variant="primary", compact=True)
                yield Button("Create PR…", id="git-pr-create", compact=True)
                yield Button("PR Checks", id="git-pr-checks", compact=True)
                yield Button("Terminal…", id="git-terminal", compact=True)
            changes = OptionList(id="git-changes", markup=False)
            changes.border_title = "Repository changes (Enter: diff · s: stage · u: unstage)"
            changes.tooltip = _display(str(self._root))
            yield changes
            with Horizontal(id="git-stage-row"):
                yield Button("Stage", id="git-stage", compact=True)
                yield Button("Unstage", id="git-unstage", compact=True)
                yield Button("Staged Diff", id="git-staged-diff", compact=True)
                yield Button("Refresh", id="git-refresh", compact=True)
            with Horizontal(id="git-commit-row"):
                yield Input(placeholder="Commit message (preserves real Git hooks & signing)", id="git-commit-message", compact=True)
                yield Button("Commit", id="git-commit", variant="success", compact=True)
            with Horizontal(id="git-branch-row"):
                yield Select([], prompt="Switch branch…", allow_blank=True, id="git-branch-select", compact=True)
                yield Button("Switch", id="git-switch-branch", compact=True)
                yield Input(placeholder="New branch name", id="git-branch-name", compact=True)
                yield Button("Create and switch", id="git-create-branch", variant="primary", compact=True)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Close", id="git-close", compact=True)
            yield Static(id="dbt-message", markup=False)

    def on_mount(self) -> None:
        self._show_status(self.status)
        self.call_after_refresh(self.action_refresh_status)

    def _set_controls_enabled(self) -> None:
        status = self.status
        busy = self._busy
        unavailable = busy or status is None
        staged_count = sum(1 for c in (status.changes if status else ()) if c.xy != "??" and c.xy[0] != " ")
        has_remote = bool(status and (status.remote or status.remotes))
        has_upstream = bool(status and status.upstream)
        for btn_id, disabled in (
            ("#git-create-branch", unavailable),
            ("#git-switch-branch", unavailable or not self._branches),
            ("#git-refresh", busy),
            ("#git-close", self._creating),
            ("#git-fetch", unavailable or not has_remote),
            ("#git-pull", unavailable or not has_upstream or not (status and status.ref)),
            ("#git-push", unavailable or not has_remote or not (status and status.ref)),
            ("#git-stage", unavailable or not (status and status.changes)),
            ("#git-unstage", unavailable or not staged_count),
            ("#git-staged-diff", unavailable or not staged_count),
            ("#git-commit", unavailable or not staged_count),
            ("#git-pr-create", unavailable or not self._host_kind or not (status and status.ref)),
            ("#git-pr-checks", unavailable or not self._host_kind or not (status and status.ref)),
            ("#git-terminal", busy or self._open_terminal is None),
        ):
            try:
                self.query_one(btn_id, Button).disabled = disabled
            except Exception:
                pass
        try:
            push_btn = self.query_one("#git-push", Button)
            push_btn.label = "Publish" if (status is not None and not status.upstream) else "Push"
        except Exception:
            pass

    def _show_status(self, status: GitStatus | None) -> None:
        self.status = status
        changes = self.query_one("#git-changes", OptionList)
        prev_index = changes.highlighted
        changes.clear_options()
        if status is None:
            summary = "Git · Status unavailable"
            meta = ""
        else:
            n = len(status.changes)
            staged = sum(1 for c in status.changes if c.xy != "??" and c.xy[0] != " ")
            state = f"Dirty · {n} changed path{'s' if n != 1 else ''}" + (f" ({staged} staged)" if staged else "") if n else "Clean · No changes"
            summary = f"Git · {status.branch} · {state}"
            meta = f"Repo: {_display(status.root.name)} · {_sync_summary_suffix(status)}"
            if self._host_kind:
                meta += f" · CLI: {self._host_kind}"
            changes.add_options(_change_label(change) for change in status.changes)
            if changes.option_count:
                changes.highlighted = min(prev_index or 0, changes.option_count - 1)
        self.query_one("#git-summary", Static).update(summary)
        self.query_one("#git-meta", Static).update(meta)
        self._update_branch_select()
        self._set_controls_enabled()

    def _update_branch_select(self) -> None:
        picker = self.query_one("#git-branch-select", Select)
        options = []
        for branch in self._branches:
            tag = "current" if branch.current else ("remote" if branch.remote else "local")
            label = f"{_display(branch.name)} ({tag})"
            value = ("remote:" if branch.remote else "local:") + branch.name
            options.append((label, value))
        with picker.prevent(Select.Changed):
            picker.set_options(options)
            current = next((b for b in self._branches if b.current), None)
            picker.value = ("local:" + current.name) if current is not None else Select.NULL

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
        self._set_controls_enabled()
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
                    self._set_controls_enabled()

        self.run_worker(run())

    async def _reload(self, notice: str = "", *, trigger_reconcile: bool = False) -> None:
        error = ""
        branches: tuple[GitBranch, ...] = ()
        host_kind = ""
        try:
            status = await asyncio.to_thread(git_status, self.home)
            if status is None or status.root != self._root:
                raise DbtError("The original Git repository is no longer available here.")
            try:
                branches = await asyncio.to_thread(list_git_branches, self.home, status)
            except DbtError:
                branches = ()
            try:
                host = await asyncio.to_thread(detect_pr_host_cli, self.home, status)
                host_kind = host.kind if host is not None else ""
            except DbtError:
                host_kind = ""
        except (DbtError, OSError) as exc:
            status = None
            error = str(exc) if isinstance(exc, DbtError) else "Git could not access the repository."
            notice = f"{notice} {error}".strip()
        if self._active():
            self._branches = branches
            self._host_kind = host_kind
            self._show_status(status)
            self._message(notice)
            self._publish(status, error)
            if trigger_reconcile and status is not None and self._reconcile is not None:
                self._reconcile(status.root, True)

    def _selected_change(self) -> GitChange | None:
        status = self.status
        changes = self.query_one("#git-changes", OptionList)
        idx = changes.highlighted
        if status is None or idx is None or not 0 <= idx < len(status.changes):
            return None
        return status.changes[idx]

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

    @on(Button.Pressed, "#git-stage")
    def action_stage_selected(self) -> None:
        status = self.status
        change = self._selected_change()
        if status is None or change is None or self._busy or not self._active():
            return

        async def do_stage() -> None:
            result = await asyncio.to_thread(git_stage_path, self.home, status, change.path)
            if self._active():
                await self._reload(result.message, trigger_reconcile=result.ok)

        self._start(f"Staging {_display(change.path)}…", do_stage)

    @on(Button.Pressed, "#git-unstage")
    def action_unstage_selected(self) -> None:
        status = self.status
        change = self._selected_change()
        if status is None or change is None or self._busy or not self._active():
            return

        async def do_unstage() -> None:
            result = await asyncio.to_thread(git_unstage_path, self.home, status, change.path)
            if self._active():
                await self._reload(result.message, trigger_reconcile=result.ok)

        self._start(f"Unstaging {_display(change.path)}…", do_unstage)

    @on(Button.Pressed, "#git-staged-diff")
    def _inspect_staged_diff(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return

        async def show_staged() -> None:
            patch = await asyncio.to_thread(git_staged_diff, self.home, status)
            if self._active():
                self._message("")
                self.app.push_screen(DbtDiffScreen("Staged diff", patch))

        self._start("Reading staged diff…", show_staged)

    @on(Input.Submitted, "#git-commit-message")
    @on(Button.Pressed, "#git-commit")
    def _commit(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return
        field = self.query_one("#git-commit-message", Input)
        message = field.value.strip()
        if not message:
            self._message("Enter a commit message.")
            field.focus()
            return

        async def do_commit() -> None:
            result = await asyncio.to_thread(git_commit, self.home, status, message)
            if self._active():
                if result.ok and field.value.strip() == message:
                    field.value = ""
                notice = result.message
                if not result.ok and result.needs_interactive:
                    notice += " (Use Terminal… for interactive signing/hooks.)"
                # Always reconcile after git commit (even on non-zero exit), because
                # pre-commit hooks frequently reformat staged/working-tree files before failing.
                await self._reload(notice, trigger_reconcile=True)

        self._start("Committing staged changes…", do_commit, creating=True)

    @on(Button.Pressed, "#git-fetch")
    def _fetch(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return

        async def do_fetch() -> None:
            result = await asyncio.to_thread(git_fetch, self.home, status)
            if self._active():
                notice = result.message
                if not result.ok and result.needs_interactive:
                    notice += " (Use Terminal… for interactive credentials.)"
                await self._reload(notice)

        self._start("Fetching from remote…", do_fetch)

    @on(Button.Pressed, "#git-pull")
    def _pull(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return

        async def do_pull() -> None:
            result = await asyncio.to_thread(git_pull_ff_only, self.home, status)
            if self._active():
                await self._reload(result.message, trigger_reconcile=result.ok)

        self._start("Pulling (--ff-only)…", do_pull, creating=True)

    @on(Button.Pressed, "#git-push")
    def _push(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return

        async def do_push() -> None:
            result = await asyncio.to_thread(git_push, self.home, status)
            if self._active():
                notice = result.message
                if not result.ok and result.needs_interactive:
                    notice += " (Use Terminal… for interactive credentials.)"
                await self._reload(notice, trigger_reconcile=result.ok)

        self._start("Pushing branch…", do_push, creating=True)

    @on(Button.Pressed, "#git-switch-branch")
    def _switch_branch(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return
        raw = self.query_one("#git-branch-select", Select).value
        if not isinstance(raw, str) or ":" not in raw:
            self._message("Select a branch to switch to.")
            return
        kind, branch_name = raw.split(":", 1)

        async def do_switch() -> None:
            result = await asyncio.to_thread(switch_git_branch, self.home, status, branch_name, track_remote=(kind == "remote"))
            if self._active():
                await self._reload(result.message, trigger_reconcile=result.ok)

        self._start(f"Switching to {_display(branch_name)}…", do_switch, creating=True)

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
                await self._reload(f"Created and switched to {_display(name)}.", trigger_reconcile=True)

        self._start("Creating branch…", create, creating=True)

    @on(Button.Pressed, "#git-pr-create")
    def _create_pr(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active() or not self._host_kind:
            return

        def submitted(payload: tuple[str, str, str, bool] | None) -> None:
            if payload is None or not self._active():
                return
            title, body, base, draft = payload

            async def run_pr() -> None:
                result = await asyncio.to_thread(
                    create_pull_request, self.home, status, title=title, body=body, base=base, draft=draft,
                )
                if self._active():
                    self._message(result.message)

            self._start(f"Creating PR via {self._host_kind}…", run_pr, creating=True)

        self.app.push_screen(GitCreatePrScreen(self._host_kind, status.branch), submitted)

    @on(Button.Pressed, "#git-pr-checks")
    def _pr_checks(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active() or not self._host_kind:
            return

        async def load_checks() -> None:
            report = await asyncio.to_thread(pr_check_status, self.home, status)
            if self._active():
                self._message("")
                text = report.summary + (f"\n\nURL: {report.url}" if report.url else "")
                self.app.push_screen(DbtDiffScreen(f"PR Checks ({report.host})", text))

        self._start(f"Loading PR checks via {self._host_kind}…", load_checks)

    @on(Button.Pressed, "#git-terminal")
    def _terminal_handoff(self) -> None:
        if self._busy or not self._active() or self._open_terminal is None:
            return
        root = self._root
        self.dismiss(None)
        self._open_terminal(root, "")

    @on(Button.Pressed, "#git-close")
    def action_cancel(self) -> None:
        if not self._creating:
            self.dismiss(None)


class GitStatusButton(Button):
    """One background status read at a time, scoped to the active project."""

    class HeadChanged(Message):
        """A different HEAD, worktree, or repository availability was observed."""

        def __init__(self, *, initial: bool = False) -> None:
            super().__init__()
            self.initial = initial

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
            self._publish(None, "", project_switch=True)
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

    def _publish(self, status: GitStatus | None, error: str, *, project_switch: bool = False) -> None:
        previous, _ = self._snapshot
        if ((previous.root, previous.worktree_id, previous.head) if previous else None) != (
            (status.root, status.worktree_id, status.head) if status else None
        ):
            self.post_message(self.HeadChanged(initial=(previous is None or project_switch)))
        self._snapshot = status, error
        if status != previous:
            self.post_message(self.SnapshotChanged())
        self.display = status is not None or bool(error)
        dirty = bool(status and status.changes)
        self.set_class(dirty or bool(error), "git-warning")
        if status is not None:
            ab = ""
            if status.ahead or status.behind:
                parts = []
                if status.ahead:
                    parts.append(f"↑{status.ahead}")
                if status.behind:
                    parts.append(f"↓{status.behind}")
                ab = " " + "".join(parts)
            self.label = Content(f"Git: {'dirty' if dirty else 'clean'} · {_display(status.branch)}{ab}")
        elif error:
            self.label = Content("Git: status unavailable")

    def open_status(
        self,
        *,
        reconcile: Callable[[Path, bool], object] | None = None,
        open_terminal: Callable[[Path, str], None] | None = None,
    ) -> None:
        target = self._target
        status, error = self._snapshot
        if target is None:
            return
        if status is None:
            if error:
                self.notify(error, title="Git status", severity="warning")
            self.request_status()
            return
        self.app.push_screen(GitStatusScreen(
            target[0], status,
            publish=self._publish,
            current=lambda: self.is_mounted and target is self._target,
            reconcile=reconcile,
            open_terminal=open_terminal,
        ))
