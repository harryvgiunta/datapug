"""Git Sync & Publish dialog and background repository status badge."""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import ClassVar

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.message import Message
from textual.strip import Strip
from textual.widgets import Button, Input, OptionList, Select, Static, Switch
from textual.widgets.option_list import Option

from datapug.fs import ProjectError as DbtError
from datapug.git import (
    GitBranch,
    GitChange,
    GitStatus,
    create_git_branch,
    create_pull_request,
    detect_pr_host_cli,
    format_fetch_freshness,
    git_change_diff,
    git_commit,
    git_discard_path,
    git_fetch,
    git_pull_ff_only,
    git_push,
    git_remote_urls,
    git_stage_all,
    git_stage_path,
    git_staged_diff,
    git_status,
    git_unstage_all,
    git_unstage_path,
    list_git_branches,
    pr_check_status,
    switch_git_branch,
)
from .dialogs import DiffDialog as DbtDiffScreen, ModalDialog as DbtDialog
from .editing import DraftTextArea


_KINDS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "copied", "T": "type changed"}
_STAGED_TITLE = "GIT · STAGED · HEAD → index"
_PATH_HINT = "Space: Stage / Unstage"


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
    elif change.conflict:
        state = f"Conflict ({xy})"
    else:
        state = " · ".join(f"{side}: {_KINDS.get(code, code)}" for side, code in zip(("Staged", "Working tree"), xy)
                           if code != " ")
    return f"{state}  {path}"


def _short_paths(paths: Iterable[str]) -> dict[str, str]:
    """Shortest unique suffix across both lists. A split file counts only once."""
    distinct = set(paths)
    counts: Counter[str] = Counter()
    for path in distinct:
        counts[path] += 1
        for i, char in enumerate(path):
            if char == "/":
                counts[path[i + 1:]] += 1
    names = {}
    for path in distinct:
        start = path.rfind("/") + 1
        while start and counts[path[start:]] > 1:
            start = path.rfind("/", 0, start - 1) + 1
        names[path] = _display(path[start:])
    return names


class GitOption(Option):
    """A displayed version, never a pathspec derived from the abbreviated label."""

    def __init__(self, status: GitStatus, change: GitChange | None, names: dict[str, str], *,
                 staged: bool, split: bool, draft: bool = False, draft_path: str = "", repository: bool = False) -> None:
        self.change = change
        path = change.path if change else draft_path
        self.full_path = _display(path)
        eligible = bool(change and status.project_file(change))
        self.actionable = (eligible and (staged or not draft)) or (repository and staged)
        name = names[path]
        if change and change.original:
            self.full_path = f"{_display(change.original)} → {self.full_path}"
            name = f"{names[change.original]} → {name}"
        if change and repository and not eligible and not split:
            # Keep repository-only and protected paths explicit in the full dialog.
            super().__init__(_change_label(change))
            return
        text = Text()
        if change:
            code = change.xy[0 if staged else 1]
            kind = "Conflict" if change.conflict else "New" if code == "?" else code.strip()
            if kind:
                text.append(f"{kind} ", style="bold")
        text.append(name)
        if split:
            text.append(" · Earlier version" if staged else " · Newer edits not staged", style="italic")
        if draft and not staged:
            text.append(" · Unsaved — save to stage", style="italic")
        if change and not eligible and not change.conflict:
            text.append(" · Protected" if status.project_path(path) else " · Outside project", style="dim")
        super().__init__(text)


class GitPathList(OptionList):
    """Reserve a stable action gutter for mouse and keyboard, including wrapped rows."""

    BINDINGS: ClassVar = [Binding("space", "change_stage", "Stage / unstage", show=False)]

    class StageRequested(Message):
        def __init__(self, listing: GitPathList, option: GitOption) -> None:
            super().__init__()
            self.listing, self.option = listing, option

    def __init__(self, id: str, detail: Static, *, staged: bool) -> None:
        super().__init__(id=id, compact=True, markup=False)
        self.detail, self.staged = detail, staged
        self.caption = "Unstage" if staged else "Stage"
        self._pressed: GitOption | None = None
        self.actionable = False

    def populate(self, options: list[GitOption]) -> None:
        selected = self.highlighted_option
        index = self.highlighted or 0
        if isinstance(selected, GitOption):
            index = next((i for i, opt in enumerate(options) if opt.full_path == selected.full_path), index)
        self._mouse_hovering_over = None
        self.tooltip = None
        self.actionable = any(opt.actionable for opt in options)
        self.clear_options().add_options(options)
        self.display = bool(options)
        if options:
            self.highlighted = min(index, len(options) - 1)

    def return_to(self, path: str) -> None:
        for index, option in enumerate(self.options):
            if isinstance(option, GitOption) and option.change and option.change.path == path:
                self.highlighted = index
                self.focus()
                self.scroll_to_highlight()
                return

    @on(OptionList.OptionHighlighted)
    @on(events.Focus)
    def _show_path(self) -> None:
        option = self.highlighted_option
        # Focus is delivered before Widget._on_focus updates has_focus.
        if self.screen.focused is self and isinstance(option, GitOption):
            self.detail.update(option.full_path)
            self.detail.tooltip = Content(option.full_path)

    def on_blur(self) -> None:
        if not isinstance(self.screen.focused, GitPathList):
            self.detail.update(_PATH_HINT)
            self.detail.tooltip = None

    def on_mouse_move(self, event: events.MouseMove) -> None:
        index = event.style.meta.get("option")
        if index != self._mouse_hovering_over:
            option = self.options[index] if index is not None and 0 <= index < self.option_count else None
            self.tooltip = Content(option.full_path) if isinstance(option, GitOption) else None

    def _get_left_gutter_width(self) -> int:
        # OptionList deducts this width before wrapping; draw the gutter on the right.
        return len(self.caption) + 1

    def render_line(self, y: int) -> Strip:
        row = super().render_line(y)
        line = self.scroll_offset.y + y
        if line >= len(self._lines):
            return row
        index, offset = self._lines[line]
        option = self.options[index]
        reveal = self._mouse_hovering_over == index or (self.has_focus and self.highlighted == index)
        if offset or not reveal or not isinstance(option, GitOption) or not option.actionable or self.is_disabled:
            style = Style(meta={"option": index, "git_gutter": True})
            return row.extend_cell_length(self.scrollable_content_region.width, style)
        style = Style(bold=True, underline=True, color="yellow" if self.staged else "green",
                      meta={"option": index, "stage_file": id(option)})
        return row + Strip([Segment(" " + self.caption, style)])

    def _action_at(self, event: events.MouseEvent) -> GitOption | None:
        index = event.style.meta.get("option")
        if not self.is_disabled and event.button == 1 and index is not None and 0 <= index < self.option_count:
            option = self.options[index]
            if isinstance(option, GitOption) and option.actionable and event.style.meta.get("stage_file") == id(option):
                return option
        return None

    def on_mouse_down(self, event: events.MouseDown) -> None:
        self._pressed = self._action_at(event)

    def on_click(self, event: events.Click) -> None:
        pressed, self._pressed = self._pressed, None
        if pressed is not None or "stage_file" in event.style.meta or "git_gutter" in event.style.meta:
            event.prevent_default()
            event.stop()
            # Keep the original option alive through refresh; never act on its replacement.
            if pressed is not None and pressed is self._action_at(event):
                self.post_message(self.StageRequested(self, pressed))

    def action_change_stage(self) -> None:
        option = self.highlighted_option
        if not self.is_disabled and isinstance(option, GitOption) and option.actionable:
            self.post_message(self.StageRequested(self, option))


def _commit_label(count: int) -> str:
    return f"Commit {count} file{'s' if count != 1 else ''} locally"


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


class StagedDiffText(DraftTextArea):
    """Style visible patch lines without putting markup or ANSI escapes in copied text."""

    COMPONENT_CLASSES = {"patch--file", "patch--meta", "patch--hunk", "patch--added", "patch--removed"}
    DEFAULT_CSS = """
    StagedDiffText {
        & .patch--file { text-style: bold; }
        & .patch--meta { color: $text-muted; }
        & .patch--hunk { color: $text-primary; text-style: bold; background: $primary 12%; }
        & .patch--added { color: $text-success; background: $success 12%; }
        & .patch--removed { color: $text-error; background: $error 12%; }
    }
    """

    def get_line(self, line_index: int) -> Text:
        line = super().get_line(line_index)
        text = line.plain
        if not text or text.startswith(" "):
            return line
        if text.startswith(("diff --git ", "Staged · ")):
            kind = "file"
        elif text.startswith("@@ "):
            kind = "hunk"
        elif text.startswith(("+", "-")):
            kind = "added" if text[0] == "+" else "removed"
            # A removed SQL comment also begins with '--- '. Only the pair
            # immediately after Git's index line names the old and new files.
            if text.startswith(("--- ", "+++ ")):
                index = line_index - (1 if text[0] == "-" else 2)
                if index >= 0 and self.document[index].startswith("index "):
                    kind = "file"
        else:
            kind = "meta"
        line.stylize(self.get_component_rich_style(f"patch--{kind}"))
        return line


class StagedReview(DbtDialog):
    """Read-only HEAD → index. Return the captured file, never a mutable selection."""

    AUTO_FOCUS = "#dbt-diff-text"
    DEFAULT_CSS = """
    StagedReview .dbt-dialog.diff { width: 104; max-width: 100%; height: 95%; padding: 0 1; }
    StagedReview Static { margin: 0; }
    StagedReview #staged-scope { color: $success; text-style: bold; max-height: 3; overflow-y: auto; }
    StagedReview #dbt-diff-text { margin: 0; min-height: 2; }
    StagedReview #staged-actions { height: 1; }
    StagedReview Button { width: auto; min-width: 0; padding: 0; }
    """

    def __init__(self, status: GitStatus, path: str | None, patch: str, *, repository: bool) -> None:
        super().__init__()
        staged = tuple(c for c in status.changes if c.staged)
        self.files = tuple(c for c in staged if path is None or c.path == path)
        self.patch = patch
        self.count = len(staged)
        self.eligible = {c.path: c for c in self.files if repository or status.project_file(c)}
        self.can_commit = bool(status.ref and all(status.project_file(c) for c in staged)
                               and not any(c.conflict for c in status.changes))

    def compose(self) -> ComposeResult:
        single = len(self.files) == 1
        scope = _display(self.files[0].path) if single else f"All {self.count} files"
        with Vertical(classes="dbt-dialog diff"):
            yield Static(f"{_STAGED_TITLE} · {scope}", id="staged-scope", markup=False)
            yield Static(f"Next local commit · {self.count} file{'s' if self.count != 1 else ''}. "
                         "Newer working edits stay out." if self.can_commit else
                         "Commit blocked. Return to Git to review restrictions.")
            yield StagedDiffText(self.patch, read_only=True, soft_wrap=False, highlight_cursor_line=False,
                                 id="dbt-diff-text")
            if not single and self.eligible:
                yield Select([(Text(_display(path)), path) for path in self.eligible],
                             prompt="Choose a file to unstage…", id="staged-file", compact=True)
            with Horizontal(id="staged-actions"):
                yield Button("Continue to message", id="staged-continue", variant="primary", compact=True,
                             disabled=not self.can_commit)
                yield Button("Unstage file", id="staged-unstage", compact=True,
                             tooltip="Remove only this file from the index; keep working edits",
                             disabled=not single or not self.eligible)
                yield Button("Back", id="staged-back", compact=True)

    @on(Select.Changed, "#staged-file")
    def _selection(self, event: Select.Changed) -> None:
        self.query_one("#staged-unstage").disabled = event.value not in self.eligible

    @on(Button.Pressed, "#staged-unstage")
    def _unstage(self) -> None:
        path = self.files[0].path if len(self.files) == 1 else self.query_one("#staged-file", Select).value
        if isinstance(path, str) and path in self.eligible:
            self.dismiss(self.eligible[path])

    @on(Button.Pressed, "#staged-continue")
    def _continue(self) -> None:
        if self.can_commit:
            self.dismiss("message")

    @on(Button.Pressed, "#staged-back")
    def _back(self) -> None:
        self.action_cancel()


def staged_patch(home: str, status: GitStatus, path: str | None) -> str:
    # git_staged_diff reads the live index. Don't pair a refreshed preview with
    # an old list, file count or unstage target.
    patch = git_staged_diff(home, status, path)
    live = git_status(home)
    if (not live or (live.root, live.worktree_id, live.ref, live.head) !=
            (status.root, status.worktree_id, status.ref, status.head)
            or tuple(c for c in live.changes if c.staged or c.conflict) !=
            tuple(c for c in status.changes if c.staged or c.conflict)):
        raise DbtError("Staged files changed. Refresh and review the updated selection.")
    return patch


def working_patch(home: str, status: GitStatus, change: GitChange) -> str:
    """Keep the existing protected-path and captured-blob checks for saved edits."""
    diff = git_change_diff(home, status, change)
    if diff.startswith("Staged\n"):
        _, separator, diff = diff.partition("\n\nWorking tree\n")
        if not separator:
            raise DbtError("No saved unstaged edits. Select the file in Staged instead.")
    return "GIT · UNSTAGED · index → working tree\n" + diff.removeprefix("Working tree\n")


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


class GitDiscardConfirmScreen(DbtDialog):
    """Explicit confirmation before reverting working-tree edits on a tracked file."""

    AUTO_FOCUS = "#dbt-close"
    DEFAULT_CSS = """
    GitDiscardConfirmScreen .dbt-dialog { width: 76; max-width: 100%; }
    GitDiscardConfirmScreen .discard-detail { color: $text-muted; margin-bottom: 1; }
    """

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static(f"Discard working-tree changes to {_display(self._path)}?", markup=False)
            yield Static(
                "This restores the file on disk to the staged index (or HEAD) copy. "
                "Local unstaged edits on disk cannot be recovered via Git.",
                classes="discard-detail",
                markup=False,
            )
            with Horizontal(classes="dbt-buttons"):
                yield Button("Discard changes", id="git-discard-confirm", variant="error", compact=True)
                yield Button("Cancel", id="dbt-close", compact=True)

    @on(Button.Pressed, "#git-discard-confirm")
    def _confirm(self) -> None:
        self.dismiss(True)


class GitStatusScreen(DbtDialog):
    BINDINGS = [
        Binding("f5", "refresh_status", "Refresh"),
        Binding("s", "stage_selected", "Stage", show=False),
        Binding("u", "unstage_selected", "Unstage", show=False),
    ]
    AUTO_FOCUS = "#git-changes"
    DEFAULT_CSS = """
    GitStatusScreen {
        .dbt-dialog { width: 104; max-width: 100%; height: 92%; padding: 0 1; overflow-y: auto; }
        #git-summary, .git-group { text-style: bold; margin-bottom: 0; }
        .git-group { width: 1fr; text-wrap: nowrap; text-overflow: ellipsis; }
        #git-path { height: auto; max-height: 3; overflow-y: auto; color: $text-muted; margin-bottom: 0; }
        #git-meta { color: $text-muted; margin-bottom: 0; }
        #git-draft-warning { color: $warning; display: none; margin-bottom: 0; }
        #git-remote-row { height: auto; display: none; margin-top: 0; }
        #git-remote-label { width: auto; padding: 0 1 0 0; color: $text-muted; }
        #git-remote-select { width: 28; }
        Horizontal { height: auto; margin-top: 0; overflow-x: auto; scrollbar-size-horizontal: 1; }
        #git-stage-row, #git-staged-row { background: $panel; }
        GitPathList { height: 1fr; min-height: 2; }
        #git-branch-select { width: 1fr; }
        #git-branch-name, #git-commit-message { width: 1fr; }
        #dbt-message { margin-bottom: 0; }
        Button { width: auto; min-width: 5; padding: 0; margin-right: 1; }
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
        unsaved_drafts: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        super().__init__()
        self.home, self._root = home, status.root
        self.status: GitStatus | None = status
        self._is_current, self._publish = current, publish
        self._reconcile = reconcile
        self._open_terminal = open_terminal
        self._unsaved_drafts = unsaved_drafts
        self._branches: tuple[GitBranch, ...] = ()
        self._remote_urls: dict[str, str] = {}
        self._host_kind: str = ""
        self._suggested_terminal_cmd: str = ""
        self._busy = self._creating = False
        self._restricted = False
        self._path = Static(_PATH_HINT, id="git-path", markup=False)
        self._working = GitPathList("git-changes", self._path, staged=False)
        self._staged = GitPathList("git-staged", self._path, staged=True)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static(id="git-summary", markup=False)
            with Horizontal(id="git-stage-row"):
                yield Static(id="git-change-count", classes="git-group")
                yield Button("Stage all", id="git-stage-all", compact=True,
                             tooltip="Stage saved project files on disk, never editor drafts")
                yield Button("Discard…", id="git-discard", variant="warning", compact=True)
                yield Button("Refresh", id="git-refresh", compact=True)
            yield self._working
            with Horizontal(id="git-staged-row"):
                yield Static(id="git-staged-count", classes="git-group")
                yield Button("Review staged", id="git-staged-diff", compact=True)
                yield Button("Unstage all", id="git-unstage-all", compact=True, tooltip="Repository-wide")
            yield self._staged
            yield self._path
            yield Static("", id="git-draft-warning", markup=False)
            with Horizontal(id="git-commit-row"):
                yield Input(placeholder="Commit message", id="git-commit-message", compact=True, select_on_focus=False)
                yield Button("Commit locally", id="git-commit", variant="success", compact=True)
            yield Static(id="git-meta", markup=False)
            with Horizontal(id="git-remote-row"):
                yield Static("Remote:", id="git-remote-label", markup=False)
                yield Select([], prompt="Select remote…", allow_blank=True, id="git-remote-select", compact=True)
            with Horizontal(id="git-sync-row"):
                yield Button("Fetch", id="git-fetch", compact=True)
                yield Button("Pull (--ff-only)", id="git-pull", compact=True)
                yield Button("Push", id="git-push", variant="primary", compact=True)
            with Horizontal(id="git-branch-row"):
                yield Select([], prompt="Switch branch…", allow_blank=True, id="git-branch-select", compact=True)
                yield Button("Switch", id="git-switch-branch", compact=True)
                yield Input(placeholder="New branch name", id="git-branch-name", compact=True)
                yield Button("Create and switch", id="git-create-branch", variant="primary", compact=True)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Create PR…", id="git-pr-create", compact=True)
                yield Button("PR Checks", id="git-pr-checks", compact=True)
                yield Button("Terminal…", id="git-terminal", compact=True)
                yield Button("Close", id="git-close", compact=True)
            yield Static(id="dbt-message", markup=False)

    def on_mount(self) -> None:
        self._show_status(self.status)
        if not self._working.display and self._staged.display:
            self._staged.focus()
        self.call_after_refresh(self.action_refresh_status)

    def _selected_remote(self) -> str:
        status = self.status
        if status is None or not status.remotes:
            return ""
        if len(status.remotes) == 1:
            return status.remote or status.remotes[0]
        try:
            raw = self.query_one("#git-remote-select", Select).value
            if isinstance(raw, str) and raw in status.remotes:
                return raw
        except Exception:
            pass
        return status.remote or status.remotes[0]

    def _update_remote_select(self) -> None:
        status = self.status
        row = self.query_one("#git-remote-row", Horizontal)
        remotes = status.remotes if status is not None else ()
        if len(remotes) <= 1:
            row.display = False
            return
        row.display = True
        picker = self.query_one("#git-remote-select", Select)
        current_val = picker.value if isinstance(picker.value, str) and picker.value in remotes else None
        preferred = current_val or (status.remote if status and status.remote in remotes else remotes[0])
        with picker.prevent(Select.Changed):
            picker.set_options([(r, r) for r in remotes])
            picker.value = preferred

    @on(Select.Changed, "#git-remote-select")
    def _remote_changed(self) -> None:
        if self.status is not None:
            self._update_meta_line(self.status)

    def _update_meta_line(self, status: GitStatus) -> None:
        meta = f"Repo: {_display(status.root.name)} · {_sync_summary_suffix(status)}"
        selected_remote = self._selected_remote()
        remote_url = self._remote_urls.get(selected_remote, "") if selected_remote else ""
        if remote_url:
            short_url = remote_url if len(remote_url) <= 64 else remote_url[:61] + "…"
            meta += f" · {selected_remote}: {_display(short_url)}"
        if self._host_kind:
            meta += f" · CLI: {self._host_kind}"
        else:
            meta += " · PR CLI: install gh or glab"
        meta_widget = self.query_one("#git-meta", Static)
        meta_widget.update(meta)
        meta_widget.tooltip = remote_url or _display(str(status.root))

    def _update_draft_warning(self, drafts: tuple[str, ...]) -> None:
        banner = self.query_one("#git-draft-warning", Static)
        notices = []
        if drafts:
            preview = ", ".join(_display(p) for p in drafts[:3])
            extra = f" (+{len(drafts) - 3} more)" if len(drafts) > 3 else ""
            notices.append(f"Unsaved drafts excluded. Stage all uses saved files on disk: {preview}{extra}")
        if self._restricted:
            notices.append("Protected or outside-project files staged. Review and unstage them before committing.")
        if self.status and not self.status.ref:
            notices.append("Detached HEAD. Switch to a branch before committing.")
        banner.update("\n".join(notices))
        banner.display = bool(notices)

    def _set_controls_enabled(self) -> None:
        status = self.status
        busy = self._busy
        unavailable = busy or status is None
        changes = status.changes if status else ()
        staged_count = self._staged.option_count
        conflicts = any(c.conflict for c in changes)
        can_stage_all = status and not conflicts and any(c.unstaged and status.project_file(c) for c in changes)
        selected = self._selected_change()
        can_commit = bool(status and status.ref and staged_count and not conflicts and not self._restricted)
        can_discard = bool(
            selected is not None
            and selected.xy != "??"
            and not selected.conflict
            and len(selected.xy) == 2
            and selected.xy[1] != " "
        )
        has_remote = bool(status and (status.remote or status.remotes))
        has_upstream = bool(status and status.upstream)
        for btn_id, disabled in (
            ("#git-create-branch", unavailable),
            ("#git-switch-branch", unavailable or not self._branches),
            ("#git-refresh", busy),
            ("#git-close", self._creating),
            ("#git-fetch", unavailable or not has_remote),
            ("#git-pull", unavailable or not has_upstream or not (status and status.ref) or conflicts),
            ("#git-push", unavailable or not has_remote or not (status and status.ref) or conflicts),
            ("#git-stage-all", unavailable or not can_stage_all),
            ("#git-unstage-all", unavailable or not staged_count or conflicts),
            ("#git-discard", unavailable or not can_discard),
            ("#git-staged-diff", unavailable or not staged_count),
            ("#git-commit", unavailable or not can_commit),
            ("#git-pr-create", unavailable or not self._host_kind or not (status and status.ref)),
            ("#git-pr-checks", unavailable or not self._host_kind or not (status and status.ref)),
            ("#git-terminal", busy or self._open_terminal is None),
        ):
            try:
                self.query_one(btn_id, Button).disabled = disabled
            except Exception:
                pass
        push_btn = self.query_one("#git-push", Button)
        push_btn.display = bool(status and status.ref and status.head != "(initial)" and has_remote
                                and (not has_upstream or status.ahead != 0))
        push_btn.label = (f"Push ({status.ahead})" if status and status.ahead else "Push") if has_upstream else "Publish"
        try:
            pr_tip = (
                f"Create PR/MR via {self._host_kind}"
                if self._host_kind
                else "Install GitHub CLI (gh) or GitLab CLI (glab) on PATH to create PRs here."
            )
            chk_tip = (
                f"View PR/MR checks via {self._host_kind}"
                if self._host_kind
                else "Install GitHub CLI (gh) or GitLab CLI (glab) on PATH to view PR checks here."
            )
            self.query_one("#git-pr-create", Button).tooltip = pr_tip
            self.query_one("#git-pr-checks", Button).tooltip = chk_tip
            term_btn = self.query_one("#git-terminal", Button)
            term_btn.tooltip = (
                f"Open terminal prefilled with: {self._suggested_terminal_cmd}"
                if self._suggested_terminal_cmd
                else "Open interactive terminal in repository root"
            )
        except Exception:
            pass

    def _show_status(self, status: GitStatus | None) -> None:
        if self.status and status and (self.status.ref, self.status.worktree_id) != (status.ref, status.worktree_id):
            self.query_one("#git-commit-message", Input).value = ""
        self.status = status
        changes = status.changes if status else ()
        names = _short_paths(name for c in changes for name in (c.path, c.original) if name)
        draft_paths = self._unsaved_drafts() if self._unsaved_drafts else ()
        drafts = set(draft_paths)
        self._restricted = any(c.staged and not status.project_file(c) for c in changes) if status else False
        working = {c.path for c in changes if c.unstaged}
        both = {c.path for c in changes if c.staged and c.path in working}
        for listing in (self._working, self._staged):
            listing.populate([
                GitOption(status, c, names, staged=listing.staged, split=c.path in both, repository=True,
                          draft=bool(drafts and status.project_path(c.path) in drafts))
                for c in changes if status and (c.staged if listing.staged else c.unstaged)
            ])
        staged = self._staged.option_count
        self.query_one("#git-change-count", Static).update(f"Changes {self._working.option_count}")
        self.query_one("#git-staged-count", Static).update(f"Staged {staged}")
        self.query_one("#git-staged-row").display = self.query_one("#git-commit-row").display = bool(staged)
        self.query_one("#git-commit", Button).label = _commit_label(staged)
        self._path.display = bool(changes)
        if status is None:
            summary = "Git · Status unavailable"
            self.query_one("#git-meta", Static).update("")
        else:
            n = len(status.changes)
            if self._working.has_focus and not self._working.display and staged:
                self._staged.focus()
            elif self._staged.has_focus and not staged and self._working.display:
                self._working.focus()
            conflicts = sum(c.conflict for c in status.changes)
            if conflicts:
                state = f"Conflicts · {conflicts} unmerged path{'s' if conflicts != 1 else ''}"
                if not self._suggested_terminal_cmd:
                    self._suggested_terminal_cmd = "git status"
            elif n:
                state = f"Dirty · {n} changed path{'s' if n != 1 else ''}" + (f" ({staged} staged)" if staged else "")
            else:
                state = "Clean · No changes"
            summary = f"Git · {_display(status.branch)} · {state}"
        self.query_one("#git-summary", Static).update(summary)
        self._update_draft_warning(draft_paths)
        self._update_remote_select()
        if status is not None:
            self._update_meta_line(status)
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

    def _start(
        self,
        message: str,
        job: Callable[[], Awaitable[None]],
        *,
        creating: bool = False,
        reconcile_on_error: bool = False,
    ) -> None:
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
                    msg = str(exc) if isinstance(exc, DbtError) else "Git could not access the repository."
                    if self._host_kind and any(tok in msg.lower() for tok in ("auth", "login", "token", "logged in")):
                        self._suggested_terminal_cmd = f"{self._host_kind} auth login"
                        msg += f" (Click Terminal… for `{self._suggested_terminal_cmd}`.)"
                    if reconcile_on_error:
                        await self._reload(msg, trigger_reconcile=True)
                    else:
                        self._message(msg)
                elif reconcile_on_error and self._is_current() and self._reconcile is not None:
                    self._reconcile(self._root, True)
            finally:
                self._busy = self._creating = False
                if self.is_mounted:
                    self._set_controls_enabled()

        self.run_worker(run())

    async def _reload(self, notice: str = "", *, trigger_reconcile: bool = False) -> None:
        error = ""
        branches: tuple[GitBranch, ...] = ()
        remote_urls: dict[str, str] = {}
        host_kind = ""
        try:
            status = await asyncio.to_thread(git_status, self.home)
            if status is None or status.root != self._root:
                raise DbtError("The original Git repository is no longer available here.")

            current_status = status

            def _safe_branches() -> tuple[GitBranch, ...]:
                try:
                    return list_git_branches(self.home, current_status)
                except DbtError:
                    return ()

            def _safe_remotes() -> dict[str, str]:
                try:
                    return git_remote_urls(self.home, current_status)
                except DbtError:
                    return {}

            def _safe_host() -> str:
                try:
                    host = detect_pr_host_cli(self.home, current_status)
                    return host.kind if host is not None else ""
                except DbtError:
                    return ""

            branches, remote_urls, host_kind = await asyncio.gather(
                asyncio.to_thread(_safe_branches),
                asyncio.to_thread(_safe_remotes),
                asyncio.to_thread(_safe_host),
            )
        except (DbtError, OSError) as exc:
            status = None
            error = str(exc) if isinstance(exc, DbtError) else "Git could not access the repository."
            notice = f"{notice} {error}".strip()
        if self._active():
            self._branches = branches
            self._remote_urls = remote_urls
            self._host_kind = host_kind
            self._show_status(status)
            if not notice and status is not None and any(c.conflict for c in status.changes):
                notice = "Merge conflicts detected. Click Terminal… (`git status`) to resolve and complete the merge."
            self._message(notice)
            self._publish(status, error)
            if trigger_reconcile and status is not None and self._reconcile is not None:
                self._reconcile(status.root, True)

    def _selected_change(self, *, staged: bool = False) -> GitChange | None:
        option = (self._staged if staged else self._working).highlighted_option
        return option.change if isinstance(option, GitOption) else None

    @on(Button.Pressed, "#git-refresh")
    def action_refresh_status(self) -> None:
        self._start("Reading Git status…", self._reload)

    @on(OptionList.OptionSelected, "#git-changes")
    @on(OptionList.OptionSelected, "#git-staged")
    def _preview(self, event: OptionList.OptionSelected) -> None:
        status = self.status
        option = event.option
        if (status is None or option is not event.option_list.highlighted_option
                or not isinstance(option, GitOption) or not option.change):
            return
        change = option.change
        staged = event.option_list is self._staged

        async def show_diff() -> None:
            diff = await asyncio.to_thread(working_patch, self.home, status, change)
            if self._active() and option is self._working.highlighted_option:
                self._message("")
                self.app.push_screen(DbtDiffScreen(_display(change.path), diff))

        if staged:
            self._open_staged(change.path)
        else:
            self._start("Reading saved changes…", show_diff)

    @on(OptionList.OptionHighlighted, "#git-changes")
    @on(OptionList.OptionHighlighted, "#git-staged")
    def _change_highlighted(self) -> None:
        self._set_controls_enabled()

    @on(GitPathList.StageRequested)
    def _stage_requested(self, event: GitPathList.StageRequested) -> None:
        event.stop()
        listing = event.listing
        if self._busy or event.option not in listing.options:
            return
        listing.highlighted = listing.options.index(event.option)
        if listing.staged:
            self.action_unstage_selected()
        else:
            self.action_stage_selected()

    def action_stage_selected(self) -> None:
        status = self.status
        option = self._working.highlighted_option
        change = self._selected_change()
        if (status is None or change is None or self._busy or not self._active()
                or not isinstance(option, GitOption) or not option.actionable
                or self._staged.has_focus
                or (self._unsaved_drafts and status.project_path(change.path) in self._unsaved_drafts())):
            return

        async def do_stage() -> None:
            result = await asyncio.to_thread(git_stage_path, self.home, status, change.path, project_only=True)
            if self._active():
                await self._reload(result.message, trigger_reconcile=result.ok)

        self._start(f"Staging {_display(change.path)}…", do_stage)

    @on(Button.Pressed, "#git-stage-all")
    def _stage_all(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return

        async def do_stage_all() -> None:
            result = await asyncio.to_thread(git_stage_all, self.home, status)
            if self._active():
                await self._reload(result.message, trigger_reconcile=result.ok)

        self._start("Staging saved project changes…", do_stage_all)

    def action_unstage_selected(self) -> None:
        status = self.status
        change = self._selected_change(staged=True)
        if (status is None or change is None or self._busy or not self._active()
                or self._working.has_focus):
            return
        self._unstage_file(status, change)

    def _unstage_file(self, status: GitStatus, change: GitChange) -> None:
        async def do_unstage() -> None:
            result = await asyncio.to_thread(git_unstage_path, self.home, status, change.path)
            if self._active():
                await self._reload(result.message, trigger_reconcile=result.ok)

        self._start(f"Unstaging {_display(change.path)}…", do_unstage)

    @on(Button.Pressed, "#git-unstage-all")
    def _unstage_all(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return

        async def do_unstage_all() -> None:
            result = await asyncio.to_thread(git_unstage_all, self.home, status)
            if self._active():
                await self._reload(result.message, trigger_reconcile=result.ok)

        self._start("Unstaging all changes…", do_unstage_all)

    @on(Button.Pressed, "#git-discard")
    def _discard_selected(self) -> None:
        status = self.status
        change = self._selected_change()
        if status is None or change is None or self._busy or not self._active():
            return

        def confirmed(ok: bool | None) -> None:
            if not ok or not self._active():
                return

            async def do_discard() -> None:
                result = await asyncio.to_thread(git_discard_path, self.home, status, change.path, xy=change.xy)
                if self._active():
                    await self._reload(result.message, trigger_reconcile=result.ok)

            self._start(f"Discarding {_display(change.path)}…", do_discard, creating=True, reconcile_on_error=True)

        self.app.push_screen(GitDiscardConfirmScreen(change.path), confirmed)

    @on(Button.Pressed, "#git-staged-diff")
    def _inspect_staged_diff(self) -> None:
        self._open_staged(None)

    def _open_staged(self, path: str | None) -> None:
        status = self.status
        selected = self._selected_change(staged=True)
        if status is None or not selected or self._busy or not self._active():
            return

        def reviewed(result: GitChange | str | None) -> None:
            if not self._active() or self.status is not status:
                return
            if result == "message":
                self.query_one("#git-commit-message").focus()
            else:
                self._staged.return_to(selected.path)
                if isinstance(result, GitChange):
                    self._unstage_file(status, result)

        async def show_staged() -> None:
            patch = await asyncio.to_thread(staged_patch, self.home, status, path)
            if self._active():
                self._message("")
                if selected == self._selected_change(staged=True):
                    self.app.push_screen(StagedReview(status, path, patch, repository=True), reviewed)

        self._start("Reading staged diff…", show_staged)

    @on(Input.Submitted, "#git-commit-message")
    @on(Button.Pressed, "#git-commit")
    def _commit(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active() or self.query_one("#git-commit", Button).disabled:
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
                    self._suggested_terminal_cmd = ""
                notice = f"Committed locally · not pushed. {result.message}" if result.ok else result.message
                if not result.ok and result.needs_interactive:
                    self._suggested_terminal_cmd = "git commit"
                    notice += " (Click Terminal… to run `git commit` interactively.)"
                # Always reconcile after git commit (even on non-zero exit), because
                # pre-commit hooks frequently reformat staged/working-tree files before failing.
                await self._reload(notice, trigger_reconcile=True)

        self._start("Committing locally…", do_commit, creating=True, reconcile_on_error=True)

    @on(Button.Pressed, "#git-fetch")
    def _fetch(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return
        remote = self._selected_remote()

        async def do_fetch() -> None:
            result = await asyncio.to_thread(git_fetch, self.home, status, remote=remote)
            if self._active():
                notice = result.message
                if result.ok:
                    self._suggested_terminal_cmd = ""
                elif result.needs_interactive:
                    self._suggested_terminal_cmd = f"git fetch --prune {remote}".strip()
                    notice += f" (Click Terminal… to run `{self._suggested_terminal_cmd}` interactively.)"
                await self._reload(notice)

        self._start(f"Fetching from {remote or 'remote'}…", do_fetch)

    @on(Button.Pressed, "#git-pull")
    def _pull(self) -> None:
        status = self.status
        if status is None or self._busy or not self._active():
            return

        async def do_pull() -> None:
            result = await asyncio.to_thread(git_pull_ff_only, self.home, status)
            if self._active():
                notice = result.message
                if result.ok:
                    self._suggested_terminal_cmd = ""
                elif result.diverged:
                    self._suggested_terminal_cmd = "git pull --rebase"
                    notice += " (Click Terminal… for `git pull --rebase`.)"
                elif result.needs_interactive:
                    self._suggested_terminal_cmd = "git pull"
                    notice += " (Click Terminal… to resolve interactively.)"
                await self._reload(notice, trigger_reconcile=True)

        self._start("Pulling (--ff-only)…", do_pull, creating=True, reconcile_on_error=True)

    @on(Button.Pressed, "#git-push")
    def _push(self) -> None:
        status = self.status
        button = self.query_one("#git-push", Button)
        if status is None or self._busy or not self._active() or not button.display or button.disabled:
            return
        remote = self._selected_remote()

        async def do_push() -> None:
            result = await asyncio.to_thread(git_push, self.home, status, remote=remote)
            if self._active():
                notice = result.message
                if result.ok:
                    self._suggested_terminal_cmd = ""
                elif result.diverged:
                    self._suggested_terminal_cmd = "git pull --rebase"
                    notice += " (Click Terminal… for `git pull --rebase`.)"
                elif result.needs_interactive:
                    self._suggested_terminal_cmd = (
                        f"git push -u {remote} {status.ref}".strip()
                        if (not status.upstream and remote and status.ref)
                        else "git push"
                    )
                    notice += f" (Click Terminal… to run `{self._suggested_terminal_cmd}` interactively.)"
                await self._reload(notice, trigger_reconcile=True)

        self._start("Pushing branch…" if status.upstream else "Publishing branch…", do_push,
                    creating=True, reconcile_on_error=True)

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
                await self._reload(result.message, trigger_reconcile=True)

        self._start(f"Switching to {_display(branch_name)}…", do_switch, creating=True, reconcile_on_error=True)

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

        self._start("Creating branch…", create, creating=True, reconcile_on_error=True)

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
                self._suggested_terminal_cmd = "gh pr checks --watch" if report.host == "gh" else "glab mr view"
                text = report.summary + (f"\n\nURL: {report.url}" if report.url else "")
                self.app.push_screen(DbtDiffScreen(f"PR Checks ({report.host})", text))

        self._start(f"Loading PR checks via {self._host_kind}…", load_checks)

    @on(Button.Pressed, "#git-terminal")
    def _terminal_handoff(self) -> None:
        if self._busy or not self._active() or self._open_terminal is None:
            return
        root = self._root
        cmd = self._suggested_terminal_cmd
        if not cmd and self.status is not None and not (self.status.remote or self.status.remotes):
            cmd = "git remote -v"
        self.dismiss(None)
        self._open_terminal(root, cmd)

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
        self.operation_busy = False
        self.status_ready = False
        self._refreshed = asyncio.Event()
        self._pending_open: tuple[
            tuple[str, str],
            Callable[[Path, bool], object] | None,
            Callable[[Path, str], None] | None,
            Callable[[], tuple[str, ...]] | None,
        ] | None = None

    def on_mount(self) -> None:
        self.set_interval(15, self.request_status)
        self.request_status()

    def set_project(self, home: str, workspace: str) -> None:
        target = (home, workspace) if home else None
        if target != self._target:
            self._target = target
            self._publish(None, "", project_switch=True)
            self.request_status()

    def snapshot_for(self, home: str, workspace: str) -> tuple[GitStatus | None, str]:
        return self._snapshot if self._target == (home, workspace) else (None, "")

    def request_status(self) -> None:
        if self._target is None or not self.is_mounted:
            return
        self._pending = True
        self._refreshed.clear()
        if not self._reading:
            self._reading = True
            self.run_worker(self._read_status())

    async def refresh_after_operation(self, target: tuple[str, str]) -> None:
        """Keep actions disabled until the shared status reader has caught up."""
        if self.is_mounted and target == self._target:
            self.request_status()
            await self._refreshed.wait()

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
            self._refreshed.set()

    def _publish(self, status: GitStatus | None, error: str, *, project_switch: bool = False) -> None:
        if project_switch:
            self._pending_open = None
        previous, previous_error = self._snapshot
        first_read = not self.status_ready and not project_switch
        self.status_ready = not project_switch
        if ((previous.root, previous.worktree_id, previous.head) if previous else None) != (
            (status.root, status.worktree_id, status.head) if status else None
        ):
            self.post_message(self.HeadChanged(initial=(previous is None or project_switch)))
        self._snapshot = status, error
        if first_read or status != previous or error != previous_error:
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
        if not project_switch and self._pending_open is not None:
            pending, self._pending_open = self._pending_open, None
            target, reconcile, open_terminal, unsaved_drafts = pending
            if (self.is_mounted and target is self._target and not self.operation_busy
                    and self.app.screen is self.screen):
                if status is not None:
                    self.app.push_screen(GitStatusScreen(
                        target[0], status,
                        publish=self._publish,
                        current=lambda: self.is_mounted and target is self._target,
                        reconcile=reconcile,
                        open_terminal=open_terminal,
                        unsaved_drafts=unsaved_drafts,
                    ))
                elif error:
                    self.notify(error, title="Git status", severity="warning")

    def open_status(
        self,
        *,
        reconcile: Callable[[Path, bool], object] | None = None,
        open_terminal: Callable[[Path, str], None] | None = None,
        unsaved_drafts: Callable[[], tuple[str, ...]] | None = None,
    ) -> None:
        if self.operation_busy:
            self.notify("Wait for the current Git operation to finish.", title="Git")
            return
        target = self._target
        status, error = self._snapshot
        if target is None:
            return
        if status is None:
            if error:
                self.notify(error, title="Git status", severity="warning")
                self.request_status()
            elif not self.status_ready:
                self._pending_open = (target, reconcile, open_terminal, unsaved_drafts)
                if not self._reading:
                    self.request_status()
            else:
                self.request_status()
            return
        self.app.push_screen(GitStatusScreen(
            target[0], status,
            publish=self._publish,
            current=lambda: self.is_mounted and target is self._target,
            reconcile=reconcile,
            open_terminal=open_terminal,
            unsaved_drafts=unsaved_drafts,
        ))
