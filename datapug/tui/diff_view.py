"""Unified inline diff renderer, action bar, branch compare, and dbt selector UI.

One GitHub-style diff surface powers all three modes without overlapping diff
layers:
  - AI_REVIEW: refs/ide/ai-base -> working tree (unlocked single-step review)
  - GIT_DIFF: HEAD -> working tree (editable + optional Revert Git Hunk)
  - BRANCH_COMPARE: <base>...<target> or <base>..<target> (read-only PR audit)
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, cast

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, DataTable, Input, Select, Static, TabbedContent, TabPane

from datapug.diff_state import DiffMode, DiffStateManager, file_diff_to_inline_changes
from datapug.extensions import get_dbt_extension
from datapug.fs import ProjectError as DbtError, file_revision, open_project_files
from datapug.shadow_git import (
    AITurnRecord,
    DiffHunk,
    ExternalEditConflict,
    FileDiff,
    GitInitResult,
    OrphanedReview,
    RevertConfirmation,
    ShadowGitError,
    initialize_git_repository,
)

from .dialogs import FloatingHeader, ModalDialog as DbtDialog
from .review_controls import ReviewButton

if TYPE_CHECKING:
    from .app import DataPugApp

ColumnDiff = Any
DbtBuildPlan = Any
DbtIndex = Any
DbtTarget = Any
DbtTargetSettings = Any
EntryKey = Any
LineageImpactReport = Any
NodeImpact = Any
ReviewSelection = Any
SelectorScope = Any


def render_file_diff_text(
    file_diff: FileDiff | None,
    *,
    mode: DiffMode,
    active_hunk: int = 0,
    base_label: str = "",
    target_label: str = "",
) -> Text:
    """Render a FileDiff as GitHub-style Rich Text with dual line-number gutters."""
    out = Text()
    if file_diff is None:
        out.append("No text differences for this file in the active comparison.\n", style="dim")
        return out

    status_styles = {
        "added": "bold green",
        "modified": "bold yellow",
        "deleted": "bold red",
        "renamed": "bold cyan",
    }
    badge = f"[{file_diff.status.upper()}]"
    if mode == DiffMode.AI_REVIEW:
        out.append("ON DISK · AI REVIEW  ", style="bold yellow")
    out.append(badge + " ", style=status_styles.get(file_diff.status, "bold"))
    if file_diff.status == "renamed" and file_diff.old_path != file_diff.path:
        out.append(f"{file_diff.old_path} → {file_diff.path}", style="bold")
    else:
        out.append(file_diff.path, style="bold")
    if base_label or target_label:
        out.append(f"   ({base_label} → {target_label})", style="dim")
    if not file_diff.binary:
        out.append(f"   +{file_diff.additions}", style="bold green")
        out.append(" ")
        out.append(f"-{file_diff.deletions}", style="bold red")
    out.append("\n")

    if file_diff.externally_modified:
        out.append(
            "⚠ File changed on disk externally during AI Review — re-diffed against refs/ide/ai-base.\n",
            style="bold black on yellow",
        )

    if file_diff.binary:
        out.append(
            f"Binary file ({file_diff.status}) — inline edits omitted.\n",
            style="italic yellow",
        )
        return out

    if not file_diff.hunks:
        if file_diff.status == "renamed":
            out.append("File renamed with identical contents (100% similarity).\n", style="dim")
        else:
            out.append("Empty file change (0 lines).\n", style="dim")
        return out

    for hunk in file_diff.hunks:
        selected = hunk.index == active_hunk
        hdr_style = "bold white on blue" if selected else "bold cyan on #1e293b"
        marker = "▸ " if selected else "  "
        out.append(f"{marker}Hunk {hunk.index + 1}/{len(file_diff.hunks)}  {hunk.header}\n", style=hdr_style)
        for line in hunk.lines:
            old_no = f"{line.old_lineno:>4}" if line.old_lineno is not None else "    "
            new_no = f"{line.new_lineno:>4}" if line.new_lineno is not None else "    "
            gutter = f"{old_no} {new_no} "
            if line.kind == "removed":
                out.append(gutter, style="dim red")
                out.append(f"- {line.text}\n", style="red on #3b1219")
            elif line.kind == "added":
                out.append(gutter, style="dim green")
                out.append(f"+ {line.text}\n", style="green on #123320")
            else:
                out.append(gutter, style="dim")
                out.append(f"  {line.text}\n")
    return out


class UnifiedDiffRenderer(VerticalScroll):
    """Single reusable GitHub-style inline diff renderer across all 3 modes."""

    DEFAULT_CSS = """
    UnifiedDiffRenderer {
        height: 1fr;
        background: $surface;
        padding: 0 1;
    }
    UnifiedDiffRenderer > #unified-diff-content {
        width: 100%;
        height: auto;
    }
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self.file_diff: FileDiff | None = None
        self.mode: DiffMode = DiffMode.GIT_DIFF
        self.active_hunk: int = 0
        self.base_label = ""
        self.target_label = ""

    def compose(self) -> ComposeResult:
        yield Static("", id="unified-diff-content")

    def show_diff(
        self,
        file_diff: FileDiff | None,
        *,
        mode: DiffMode,
        active_hunk: int = 0,
        base_label: str = "",
        target_label: str = "",
    ) -> None:
        self.file_diff = file_diff
        self.mode = mode
        if file_diff and file_diff.hunks:
            self.active_hunk = max(0, min(active_hunk, len(file_diff.hunks) - 1))
        else:
            self.active_hunk = 0
        self.base_label = base_label
        self.target_label = target_label
        if self.is_mounted:
            rendered = render_file_diff_text(
                file_diff,
                mode=mode,
                active_hunk=self.active_hunk,
                base_label=base_label,
                target_label=target_label,
            )
            self.query_one("#unified-diff-content", Static).update(rendered)


@dataclass(frozen=True, slots=True)
class _Comparison:
    """The comparison, not the widget reused for the next file, owns a press."""

    manager: DiffStateManager
    workspace: str
    mode: DiffMode
    path: str
    file: FileDiff | None
    hunk: int
    revision: int
    badge: str
    files: dict[str, FileDiff]
    locked: frozenset[str]


@dataclass(frozen=True, slots=True)
class _ReviewAction:
    name: str
    comparison: _Comparison

    def matches(self, current: _Comparison) -> bool:
        shown = self.comparison
        if shown == current:
            return True
        if self.name in {"revert-git-hunk", "stage-file"} and shown.mode == DiffMode.GIT_DIFF:
            # The renderer can swap a normalized draft for Git's CRLF patch.
            # Check the *pressed* hunk against disk in _verify_git_revert.
            return replace(current, file=shown.file) == shown
        if self.name not in {"revert-hunk", "revert-all"} or shown.mode != DiffMode.AI_REVIEW:
            return False
        # An external write detected between paint and click must reach the
        # conflict dialog. Never transfer the click to another review or scope.
        return (replace(current, file=shown.file, files=shown.files) == shown
                and current.files.keys() == shown.files.keys()
                and all(diff == shown.files[name] or diff.externally_modified
                        for name, diff in current.files.items()))


class _DiffButton(ReviewButton[_Comparison]):
    def _matches_patch(self, pressed: _Comparison, current: _Comparison | None) -> bool:
        if pressed is current:
            return True
        if current is None or not self.id:
            return False
        return _ReviewAction(self.id.removeprefix("diff-"), pressed).matches(current)

    def press(self) -> Self:
        if self.id and self.patch is not None and self.is_on_screen and not self.disabled:
            action = _ReviewAction(self.id.removeprefix("diff-"), self.patch)
            self.post_message(UnifiedDiffBar.ActionRequested(action))
        return self


class UnifiedDiffBar(Vertical):
    """Mode-aware inline diff action bar docked above the editor."""

    BINDINGS = [Binding("escape", "back", "Back", show=False),
                Binding("tab,right", "step(1)", "Next action", show=False),
                Binding("shift+tab,left", "step(-1)", "Previous action", show=False)]
    comparison: _Comparison | None = None
    _last_state: tuple[_Comparison | None, str, bool] | None = None
    _diff_buttons: tuple[_DiffButton, ...] = ()
    _widgets: dict[str, Any] | None = None

    class ActionRequested(Message):
        def __init__(self, action: _ReviewAction) -> None:
            super().__init__()
            self.action = action

    DEFAULT_CSS = """
    UnifiedDiffBar {
        display: none;
        height: auto;
        background: $panel;
        border-bottom: solid $primary 30%;
    }
    UnifiedDiffBar.mode-ai {
        border-bottom: solid $warning;
    }
    UnifiedDiffBar.mode-branch {
        border-bottom: solid $accent;
    }
    #diff-bar-row, #diff-scope, #diff-bulk-row {
        height: 1;
        width: 100%;
        scrollbar-size-horizontal: 0;
    }
    #diff-mode-badge {
        width: 1fr;
        padding: 0 1;
        text-style: bold;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    UnifiedDiffBar.mode-ai #diff-mode-badge { color: $warning; }
    UnifiedDiffBar.mode-git #diff-mode-badge { color: $success; }
    UnifiedDiffBar.mode-branch #diff-mode-badge { color: $accent; }
    #diff-hunk-label {
        width: auto;
        padding: 0 1;
        color: $text-muted;
    }
    UnifiedDiffBar Button {
        width: auto;
        min-width: 3;
        padding: 0;
        height: 1;
        margin: 0 0 0 1;
    }
    UnifiedDiffBar Button:focus { text-style: bold underline; }
    #diff-keep-hint { height: auto; padding: 0 1; color: $text-muted; }
    #diff-bulk-row { display: none; background: $warning 12%; }
    #diff-external-warning {
        display: none;
        height: auto;
        padding: 0 1;
        background: $warning 25%;
        color: $warning;
        text-style: bold;
    }
    """

    def compose(self) -> ComposeResult:
        with Horizontal(id="diff-scope"):
            yield Static("", id="diff-mode-badge", markup=False)
            yield Static("", id="diff-hunk-label", markup=False)
        yield Static("Keep resolves review. It does not stage the edit.", id="diff-keep-hint")
        with HorizontalScroll(id="diff-bar-row"):
            yield _DiffButton("◀", id="diff-prev-hunk", compact=True, tooltip="Previous edit")
            yield _DiffButton("▶", id="diff-next-hunk", compact=True, tooltip="Next edit")
            yield _DiffButton("Keep edit", id="diff-accept-hunk", variant="success", compact=True,
                              tooltip="Resolve this edit without staging it")
            yield _DiffButton("Keep & Stage", id="diff-accept-stage", variant="success", compact=True,
                              tooltip="Resolve review for this file and stage it in Git")
            yield _DiffButton("Revert edit…", id="diff-revert-hunk", variant="error", compact=True,
                              tooltip="Restore this edit from the pre-AI baseline")
            yield _DiffButton("Follow up", id="diff-follow-up", variant="primary", compact=True,
                              tooltip="Send this edit back to AI while keeping the baseline fixed")
            yield Button("All files ▾", id="diff-bulk", compact=True)
            yield _DiffButton("Stage file", id="diff-stage-file", variant="success", compact=True,
                              tooltip="Stage this saved file in Git")
            yield _DiffButton("Revert Git Hunk", id="diff-revert-git-hunk", variant="warning", compact=True,
                              tooltip="Revert current hunk back to baseline")
            yield _DiffButton("Reset Baseline", id="diff-reset-baseline", compact=True,
                              tooltip="Checkpoint current working tree as the new shadow baseline (no .git created)")
            yield _DiffButton("Init Git", id="diff-init-git", variant="success", compact=True,
                              tooltip="Initialize a Git repository here for full Git history and Branch Compare")
            yield _DiffButton("Switch Refs", id="diff-switch-refs", compact=True,
                              tooltip="Set diff baseline (e.g. main) or compare Git refs")
            yield _DiffButton("dbt Build", id="diff-open-selector", variant="primary", compact=True,
                              tooltip="Generate dbt build --select command")
            yield _DiffButton("Exit Compare", id="diff-exit-compare", compact=True,
                              tooltip="Return to local workspace mode")
        with HorizontalScroll(id="diff-bulk-row"):
            yield _DiffButton("Keep", id="diff-accept-all", compact=True,
                              tooltip="Resolve every on-disk review without staging")
            yield _DiffButton("Keep & Stage", id="diff-accept-stage-all", variant="success", compact=True,
                              tooltip="Resolve every on-disk review and stage all kept files in Git")
            yield _DiffButton("Revert", id="diff-revert-all", variant="error", compact=True,
                              tooltip="Restore every reviewed file to its pre-AI baseline, deleting additions")
            yield Button("Back", id="diff-bulk-back", compact=True)
        yield Static("", id="diff-external-warning", markup=False)

    def on_mount(self) -> None:
        for btn in self.query(Button):
            btn.active_effect_duration = 0
        self._diff_buttons = tuple(self.query(_DiffButton))
        self._widgets = {
            "mode_badge": self.query_one("#diff-mode-badge", Static),
            "hunk_label": self.query_one("#diff-hunk-label", Static),
            "prev_hunk": self.query_one("#diff-prev-hunk"),
            "next_hunk": self.query_one("#diff-next-hunk"),
            "accept_hunk": self.query_one("#diff-accept-hunk", Button),
            "accept_stage": self.query_one("#diff-accept-stage", Button),
            "revert_hunk": self.query_one("#diff-revert-hunk", Button),
            "follow_up": self.query_one("#diff-follow-up"),
            "keep_hint": self.query_one("#diff-keep-hint"),
            "bulk": self.query_one("#diff-bulk", Button),
            "accept_all": self.query_one("#diff-accept-all", Button),
            "accept_stage_all": self.query_one("#diff-accept-stage-all", Button),
            "revert_all": self.query_one("#diff-revert-all", Button),
            "stage_file": self.query_one("#diff-stage-file"),
            "revert_git_hunk": self.query_one("#diff-revert-git-hunk"),
            "reset_baseline": self.query_one("#diff-reset-baseline"),
            "init_git": self.query_one("#diff-init-git"),
            "switch_refs": self.query_one("#diff-switch-refs", Button),
            "open_selector": self.query_one("#diff-open-selector"),
            "exit_compare": self.query_one("#diff-exit-compare"),
            "external_warning": self.query_one("#diff-external-warning", Static),
        }

    def update_state(
        self,
        *,
        comparison: _Comparison | None,
        external_warning: str = "",
        is_real_git: bool = True,
    ) -> None:
        state_key = (comparison, external_warning, is_real_git)
        want_display = comparison is not None
        if self._last_state == state_key and self.display == want_display:
            return
        self._last_state = state_key
        if comparison != self.comparison:
            previous = self.comparison
            self.comparison = comparison
            if not (
                previous is not None
                and comparison is not None
                and _ReviewAction("revert-all", previous).matches(comparison)
            ):
                self.close_group()
            for button in (self._diff_buttons or self.query(_DiffButton)):
                button.patch = comparison
        self.display = want_display
        if comparison is None:
            return
        w = self._widgets
        mode, file_diff, active_hunk = comparison.mode, comparison.file, comparison.hunk
        is_ai = mode == DiffMode.AI_REVIEW
        self.set_class(is_ai, "mode-ai")
        self.set_class(mode == DiffMode.GIT_DIFF, "mode-git")
        self.set_class(mode == DiffMode.BRANCH_COMPARE, "mode-branch")
        badge = "ON DISK · AI REVIEW · Before AI → working tree" if is_ai else comparison.badge
        (w["mode_badge"] if w else self.query_one("#diff-mode-badge", Static)).update(badge)
        hunks = file_diff.hunks if file_diff else ()
        has_hunks = bool(hunks)
        if file_diff and file_diff.binary:
            hunk_text = f"Binary ({file_diff.status})"
        elif has_hunks:
            hunk_text = f"{'Edit' if is_ai else 'Hunk'} {min(active_hunk + 1, len(hunks))}/{len(hunks)}"
        elif file_diff:
            hunk_text = f"({file_diff.status})"
        else:
            hunk_text = ""
        (w["hunk_label"] if w else self.query_one("#diff-hunk-label", Static)).update(hunk_text)

        is_git = mode == DiffMode.GIT_DIFF
        is_branch = mode == DiffMode.BRANCH_COMPARE
        nav_visible = len(hunks) > 1
        (w["prev_hunk"] if w else self.query_one("#diff-prev-hunk")).display = nav_visible
        (w["next_hunk"] if w else self.query_one("#diff-next-hunk")).display = nav_visible

        accept_hunk = w["accept_hunk"] if w else self.query_one("#diff-accept-hunk", Button)
        accept_stage = w["accept_stage"] if w else self.query_one("#diff-accept-stage", Button)
        revert_hunk = w["revert_hunk"] if w else self.query_one("#diff-revert-hunk", Button)
        accept_hunk.display = is_ai and file_diff is not None
        accept_stage.display = is_ai and is_real_git and file_diff is not None
        revert_hunk.display = is_ai and file_diff is not None
        (w["follow_up"] if w else self.query_one("#diff-follow-up")).display = is_ai and file_diff is not None
        (w["keep_hint"] if w else self.query_one("#diff-keep-hint")).display = is_ai
        bulk = w["bulk"] if w else self.query_one("#diff-bulk", Button)
        bulk.display = is_ai
        if is_ai:
            count = len(comparison.locked)
            scope = f"{count} file{'s' if count != 1 else ''}"
            bulk.label = f"All {scope} ▾" if count > 1 else "1 file ▾"
            (w["accept_all"] if w else self.query_one("#diff-accept-all", Button)).label = f"Keep {scope}"
            accept_stage_all = w["accept_stage_all"] if w else self.query_one("#diff-accept-stage-all", Button)
            accept_stage_all.display = is_real_git
            accept_stage_all.label = f"Keep & Stage {scope}"
            (w["revert_all"] if w else self.query_one("#diff-revert-all", Button)).label = f"Revert {scope}…"
            whole_file = file_diff and (file_diff.binary or file_diff.status in {"added", "deleted"})
            accept_hunk.label = "Keep file" if whole_file else "Keep edit"
            revert_hunk.label = "Revert file…" if whole_file else "Revert edit…"

        (w["stage_file"] if w else self.query_one("#diff-stage-file")).display = is_git and is_real_git and file_diff is not None
        (w["revert_git_hunk"] if w else self.query_one("#diff-revert-git-hunk")).display = is_git and file_diff is not None and (has_hunks or file_diff.status in {"added", "deleted"})
        (w["reset_baseline"] if w else self.query_one("#diff-reset-baseline")).display = is_git and not is_real_git and file_diff is not None
        (w["init_git"] if w else self.query_one("#diff-init-git")).display = is_git and not is_real_git and file_diff is not None

        switch_btn = w["switch_refs"] if w else self.query_one("#diff-switch-refs", Button)
        switch_btn.display = is_branch or (is_git and is_real_git)
        switch_btn.label = "Switch Refs" if is_branch else "Baseline / Refs"
        (w["open_selector"] if w else self.query_one("#diff-open-selector")).display = is_branch or (is_git and file_diff is not None)
        (w["exit_compare"] if w else self.query_one("#diff-exit-compare")).display = is_branch

        warn = w["external_warning"] if w else self.query_one("#diff-external-warning", Static)
        warn.display = bool(external_warning)
        if external_warning:
            warn.update("⚠ " + external_warning)

    def action_step(self, direction: int) -> None:
        buttons = [button for button in self.query(Button) if button.is_on_screen and not button.disabled]
        focused = self.app.focused
        if isinstance(focused, Button) and focused in buttons:
            buttons[(buttons.index(focused) + direction) % len(buttons)].focus()

    @on(Button.Pressed, "#diff-bulk")
    def _toggle_bulk(self, event: Button.Pressed) -> None:
        event.stop()
        self.query_one("#diff-bar-row").display = False
        self.query_one("#diff-bulk-row").display = True
        self.query_one("#diff-bulk-back").focus()

    def close_group(self) -> None:
        self.query_one("#diff-bulk-row").display = False
        self.query_one("#diff-bar-row").display = True

    @on(Button.Pressed, "#diff-bulk-back")
    def action_back(self) -> None:
        row = self.query_one("#diff-bulk-row")
        if row.display:
            self.close_group()
            self.query_one("#diff-bulk").focus()
        else:
            cast("DataPugApp", self.app).editor.focus()


class BranchCompareScreen(ModalScreen[tuple[str, str, bool] | tuple[str, str, str, bool] | str | None]):
    """Set a custom Git working-tree baseline (e.g. main) or compare two refs read-only."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    BranchCompareScreen { align: center middle; background: $background 60%; }
    #compare-card {
        width: 82; max-width: 96%; height: auto; max-height: 96%; padding: 1;
        border: round $accent; background: $surface;
    }
    #compare-title { text-style: bold; height: auto; margin-bottom: 1; }
    #compare-notice, #compare-help { color: $text-muted; height: auto; }
    #compare-card .compare-label { height: auto; margin-top: 1; color: $text-muted; }
    #compare-card .compare-row { height: 3; }
    #compare-card .compare-row Input { width: 3fr; }
    #compare-card .compare-row Select { width: 2fr; max-width: 26; margin-left: 1; }
    #compare-three-dot { width: 100%; margin-top: 1; }
    #compare-error { dock: bottom; display: none; height: auto; color: $text-error; background: $surface; }
    #compare-buttons { dock: bottom; height: 2; padding-top: 1; align-horizontal: right; background: $surface; }
    #compare-buttons Button { width: auto; min-width: 0; padding: 0 1; margin-left: 1; }
    BranchCompareScreen.narrow #compare-buttons {
        layout: grid; grid-size: 2; grid-rows: 1; grid-gutter: 0 1; height: 4;
    }
    BranchCompareScreen.narrow #compare-buttons Button { width: 1fr; margin: 0; padding: 0; }
    BranchCompareScreen.narrow #compare-cancel { column-span: 2; }
    """

    def __init__(
        self,
        refs: tuple[str, ...],
        *,
        default_base: str,
        default_target: str = "HEAD",
        three_dot: bool = True,
        dirty_count: int = 0,
        active_baseline: str = "HEAD",
    ) -> None:
        super().__init__()
        self._refs = refs
        self._base = default_base
        self._target = default_target
        self._three_dot = three_dot
        self._dirty_count = dirty_count
        self._active_baseline = active_baseline

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="compare-card"):
            yield Static("Diff Baseline & Branch / PR Compare", id="compare-title", markup=False)
            notice = (
                f"Current baseline: {self._active_baseline}. Set Baseline compares your editable files to Base. "
                "Compare shows Base and Target read-only, without checking out either ref."
            )
            if self._dirty_count:
                notice += f" Your {self._dirty_count} uncommitted local edit(s) stay untouched."
            yield Static(notice, id="compare-notice", markup=False)
            yield Static("Base ref (e.g. main, origin/main, HEAD)", classes="compare-label", markup=False)
            with Horizontal(classes="compare-row"):
                yield Input(value=self._base, placeholder="main", id="compare-base")
                if self._refs:
                    yield Select(
                        [(r, r) for r in self._refs],
                        allow_blank=True,
                        prompt="Pick base…",
                        id="compare-pick-base",
                    )
            yield Static("Target ref for Compare (e.g. HEAD or feature branch)", classes="compare-label", markup=False)
            with Horizontal(classes="compare-row"):
                yield Input(value=self._target, placeholder="HEAD", id="compare-target")
                if self._refs:
                    yield Select(
                        [(r, r) for r in self._refs],
                        allow_blank=True,
                        prompt="Pick target…",
                        id="compare-pick",
                    )
            yield Checkbox("Use merge base (3-dot)", value=self._three_dot, id="compare-three-dot", compact=True)
            yield Static("Compare from the common ancestor, as in a pull request. Uncheck for a direct 2-dot diff.",
                         id="compare-help", markup=False)
            yield Static("", id="compare-error", markup=False)
            with Horizontal(id="compare-buttons"):
                yield Button("Clear Diff", id="compare-clear", compact=True)
                yield Button("Local (HEAD)", id="compare-local", compact=True)
                yield Button("Set Baseline", id="compare-set-baseline", variant="success", compact=True,
                             tooltip="Diff editable working tree against Base ref (e.g. main vs current branch)")
                yield Button("Compare", id="compare-submit", variant="primary", compact=True,
                             tooltip="Read-only branch/tree review between Base and Target refs")
                yield Button("Cancel", id="compare-cancel", compact=True)

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 74, "narrow")

    def on_mount(self) -> None:
        self.query_one("#compare-base", Input).focus()

    @on(Select.Changed, "#compare-pick-base")
    def _picked_base(self, event: Select.Changed) -> None:
        if isinstance(event.value, str) and event.value:
            self.query_one("#compare-base", Input).value = event.value

    @on(Select.Changed, "#compare-pick")
    def _picked(self, event: Select.Changed) -> None:
        if isinstance(event.value, str) and event.value:
            self.query_one("#compare-target", Input).value = event.value

    def _missing_ref(self, message: str, field: str) -> None:
        error = self.query_one("#compare-error", Static)
        error.update(message)
        error.display = True
        self.query_one(field, Input).focus()

    def _submit(self) -> None:
        base = self.query_one("#compare-base", Input).value.strip()
        target = self.query_one("#compare-target", Input).value.strip()
        three_dot = bool(self.query_one("#compare-three-dot", Checkbox).value)
        if not base or not target:
            self._missing_ref("Enter both a base ref and a target ref.", "#compare-target" if base else "#compare-base")
            return
        self.dismiss((base, target, three_dot))

    def _set_baseline(self) -> None:
        base = self.query_one("#compare-base", Input).value.strip()
        three_dot = bool(self.query_one("#compare-three-dot", Checkbox).value)
        if not base:
            self._missing_ref("Enter a base ref (e.g. main or HEAD).", "#compare-base")
            return
        self.dismiss(("baseline", base, "", three_dot))

    @on(Input.Submitted)
    def _input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._submit()

    @on(Button.Pressed, "#compare-set-baseline")
    def _set_baseline_pressed(self) -> None:
        self._set_baseline()

    @on(Button.Pressed, "#compare-submit")
    def _submit_pressed(self) -> None:
        self._submit()

    @on(Button.Pressed, "#compare-local")
    def _local_pressed(self) -> None:
        self.dismiss("local")

    @on(Button.Pressed, "#compare-clear")
    def _clear_pressed(self) -> None:
        self.dismiss("clear")

    @on(Button.Pressed, "#compare-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class DbtBuildSelectorScreen(ModalScreen[DbtBuildPlan | None]):
    """Interactive diff-driven ``dbt build --select ...`` generator with Copy and Run."""

    BINDINGS = [Binding("escape", "cancel", "Close")]
    DEFAULT_CSS = """
    DbtBuildSelectorScreen { align: center middle; background: $background 60%; }
    #selector-card {
        width: 90; max-width: 95%; height: auto; max-height: 90%; padding: 1 2;
        border: round $primary; background: $surface;
    }
    #selector-title { text-style: bold; height: auto; }
    #selector-subtitle { color: $text-muted; height: auto; margin-bottom: 1; }
    #selector-scopes { height: auto; margin-bottom: 1; }
    #selector-card Button { min-width: 0; width: auto; margin-right: 1; padding: 0 1; }
    DbtBuildSelectorScreen.narrow #selector-scopes { layout: vertical; }
    #selector-state-row { height: auto; margin-bottom: 1; }
    #selector-state-path { width: 1fr; height: 3; margin-left: 1; }
    #selector-command {
        height: auto; padding: 1;
        background: $background; border: round $primary 50%;
        text-style: bold; color: $text-success;
    }
    #selector-details { height: auto; max-height: 14; margin-top: 1; }
    #selector-status { height: auto; color: $text-muted; margin-top: 1; }
    #selector-buttons { dock: bottom; height: 2; padding-top: 1; align-horizontal: right; background: $surface; }
    DbtBuildSelectorScreen.narrow #selector-buttons { layout: vertical; height: 4; }
    """

    def __init__(
        self,
        state: DiffStateManager,
        report: LineageImpactReport,
        *,
        index: DbtIndex | None = None,
        default_state_path: str = "",
        can_run: bool = True,
        scope: Any = None,
        preview_reason: str = "",
        target: DbtTarget | None = None,
        target_settings: DbtTargetSettings | None = None,
    ) -> None:
        super().__init__()
        dbt_ext = get_dbt_extension()
        if dbt_ext is None:
            raise DbtError("dbt build selector requires the datapug-dbt extension.")
        sel_mod = dbt_ext.dbt_selector_module()
        lin_mod = dbt_ext.lineage_diff_module()
        self._sel_mod = sel_mod
        self._state = state
        self._report = report
        self._index = index
        self._target = target
        self._target_settings = target_settings
        self._scope = sel_mod.SelectorScope.DOWNSTREAM if scope is None else scope
        self._preview_reason = preview_reason
        self._defer = False
        self._state_path = default_state_path
        self._can_run = can_run and not preview_reason
        proj_file = state.workspace / "dbt_project.yml"
        proj_text = proj_file.read_text(encoding="utf-8", errors="replace") if proj_file.is_file() else None
        self._manifest = (
            lin_mod._load_manifest_json(
                state.workspace,
                proj_text,
                target=target,
                target_settings=target_settings,
            )
            or {}
        )
        self.plan: DbtBuildPlan = sel_mod.generate_dbt_build_plan(
            state, report=report, index=index, scope=self._scope, defer=self._defer, state_path=self._state_path,
            manifest=self._manifest, target=target, target_settings=target_settings,
        )

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="selector-card"):
            yield Static("Diff-Driven dbt Build Selector", id="selector-title", markup=False)
            yield Static(f"{self._report.label} · {self._report.summary_text()}", id="selector-subtitle", markup=False)
            with Horizontal(id="selector-scopes"):
                yield Button("Changed only", id="scope-changed", compact=True)
                yield Button("+ Downstream (m+)", id="scope-downstream", compact=True)
                yield Button("Upstream + downstream (+m+)", id="scope-both", compact=True)
            with Horizontal(id="selector-state-row"):
                yield Checkbox("--defer --state", value=self._defer, id="selector-defer")
                yield Input(value=self._state_path, placeholder="Baseline manifest state dir (optional)", id="selector-state-path")
            yield Static("", id="selector-command", markup=False)
            with VerticalScroll(id="selector-details"):
                yield Static("", id="selector-notes", markup=False)
            yield Static("", id="selector-status", markup=False)
            with Horizontal(id="selector-buttons"):
                yield Button("Copy Command", id="selector-copy", compact=True)
                yield Button("Run dbt Build", id="selector-run", compact=True, variant="success", disabled=not self._can_run)
                yield Button("Close", id="selector-close", compact=True)

    def on_resize(self, event: events.Resize) -> None:
        self.set_class(event.size.width < 80, "narrow")

    def on_mount(self) -> None:
        self._refresh_plan()

    def _refresh_plan(self) -> None:
        SelectorScope = self._sel_mod.SelectorScope
        self.plan = self._sel_mod.generate_dbt_build_plan(
            self._state,
            report=self._report,
            index=self._index,
            scope=self._scope,
            defer=self._defer,
            state_path=self._state_path,
            manifest=self._manifest,
            target=self._target,
            target_settings=self._target_settings,
        )
        for btn_id, sc in (
            ("#scope-changed", SelectorScope.CHANGED_ONLY),
            ("#scope-downstream", SelectorScope.DOWNSTREAM),
            ("#scope-both", SelectorScope.BOTH),
        ):
            self.query_one(btn_id, Button).variant = "primary" if self._scope == sc else "default"

        self.query_one("#selector-command", Static).update(
            self.plan.command if not self.plan.empty else "No dbt resources affected by this diff."
        )
        notes = [self._preview_reason] if self._preview_reason else []
        if self.plan.selectors:
            notes.append(f"Selectors ({len(self.plan.selectors)}): " + " ".join(self.plan.selectors))
        if self.plan.excluded_deleted:
            notes.append("Excluded deleted models: " + ", ".join(self.plan.excluded_deleted))
        if self.plan.pruned_redundant:
            notes.append("Deduplicated (already downstream of another selector): " + ", ".join(self.plan.pruned_redundant))
        for warning in self.plan.warnings:
            notes.append("⚠ " + warning)
        if not notes:
            notes.append("No changed dbt models, sources, seeds, snapshots, or tests detected.")
        self.query_one("#selector-notes", Static).update("\n".join(notes))
        self.query_one("#selector-run", Button).disabled = (not self._can_run) or self.plan.empty
        self.query_one("#selector-copy", Button).disabled = self.plan.empty

    @on(Button.Pressed, "#scope-changed")
    def _set_changed(self) -> None:
        self._scope = self._sel_mod.SelectorScope.CHANGED_ONLY
        self._refresh_plan()

    @on(Button.Pressed, "#scope-downstream")
    def _set_downstream(self) -> None:
        self._scope = self._sel_mod.SelectorScope.DOWNSTREAM
        self._refresh_plan()

    @on(Button.Pressed, "#scope-both")
    def _set_both(self) -> None:
        self._scope = self._sel_mod.SelectorScope.BOTH
        self._refresh_plan()

    @on(Checkbox.Changed, "#selector-defer")
    def _defer_changed(self, event: Checkbox.Changed) -> None:
        self._defer = bool(event.value)
        self._refresh_plan()

    @on(Input.Changed, "#selector-state-path")
    def _state_changed(self, event: Input.Changed) -> None:
        self._state_path = event.value
        self._refresh_plan()

    @on(Button.Pressed, "#selector-copy")
    def _copy(self) -> None:
        self.app.copy_to_clipboard(self.plan.command)
        self.query_one("#selector-status", Static).update("Copied dbt build command to clipboard.")

    @on(Button.Pressed, "#selector-run")
    def _run(self) -> None:
        self.dismiss(self.plan)

    @on(Button.Pressed, "#selector-close")
    def action_cancel(self) -> None:
        self.dismiss(None)


class RevertReviewScreen(DbtDialog):
    """Explain the exact destructive scope before requesting a disk revert."""

    AUTO_FOCUS = "#dbt-close"
    DEFAULT_CSS = "RevertReviewScreen VerticalScroll { height: auto; max-height: 45vh; }"

    def __init__(self, request: _ReviewAction) -> None:
        super().__init__()
        self.request = request

    def compose(self) -> ComposeResult:
        shown = self.request.comparison
        diff = shown.file
        if self.request.name == "revert-all":
            paths = sorted(shown.locked)
            effect = "Restore all listed files to the pre-AI baseline and delete any files added by AI?"
        else:
            paths = [shown.path]
            if diff and diff.status == "added":
                effect = "Delete this AI-added file from disk?"
            elif diff and (diff.binary or diff.status == "deleted"):
                effect = "Restore this entire file to the pre-AI baseline?"
            else:
                effect = f"Discard edit {shown.hunk + 1} on disk and restore its pre-AI text?"
        with Vertical(classes="dbt-dialog"):
            yield Static("ON DISK · AI REVIEW", id="dbt-message")
            yield Static(effect)
            with VerticalScroll():
                yield Static("\n".join(paths), id="revert-paths", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Cancel", id="dbt-close", compact=True)
                yield Button("Revert on disk", id="revert-confirm", variant="error", compact=True)

    @on(Button.Pressed, "#revert-confirm")
    def _confirm(self) -> None:
        self.dismiss(True)


class RevertConflictScreen(DbtDialog):
    """Require a deliberate choice before discarding changes outside AI Review."""

    AUTO_FOCUS = '#dbt-close'
    DEFAULT_CSS = 'RevertConflictScreen VerticalScroll { height: auto; max-height: 45vh; }'

    def __init__(self, plan: RevertConfirmation) -> None:
        super().__init__()
        self._plan = plan

    def compose(self) -> ComposeResult:
        plan = self._plan
        if plan.path is None:
            count = len(plan.revisions)
            effect = (f"Reverting {count} file{'s' if count != 1 else ''} restores the pre-AI baseline "
                      "and deletes files added since then.")
        elif plan.hunk is not None:
            effect = f'Reverting edit {plan.hunk.index + 1} discards the changes shown below.'
        else:
            effect = 'Reverting restores the entire file to its review baseline or deletes it if it was added.'
        with Vertical(classes='dbt-dialog'):
            yield Static('Discard external edits?', id='dbt-message')
            yield Static(effect + ' These files changed outside DataPug or could not be verified:')
            with VerticalScroll():
                yield Static('\n'.join(plan.conflicts), id='revert-conflicts', markup=False)
                if plan.hunk is not None:
                    yield Static(plan.hunk.raw_patch.decode('utf-8', errors='replace'), markup=False)
            with Horizontal(classes='dbt-buttons'):
                yield Button('Cancel', id='dbt-close', compact=True)
                yield Button('Revert Anyway', id='revert-confirm', variant='error', compact=True)

    @on(Button.Pressed, '#revert-confirm')
    def _confirm(self) -> None:
        self.dismiss(True)


class OrphanedReviewScreen(ModalScreen[str]):
    """Prompt user on startup when a leftover ``refs/ide/ai-base`` is detected."""

    AUTO_FOCUS = "#orphan-resume"
    BINDINGS = [Binding("escape", "resume", "Resume")]
    DEFAULT_CSS = """
    OrphanedReviewScreen { align: center middle; background: $background 60%; }
    #orphan-card {
        width: 72; max-width: 92%; height: auto; padding: 1 2;
        border: round $warning; background: $surface;
    }
    #orphan-title { text-style: bold; color: $warning; height: 1; margin-bottom: 1; }
    #orphan-body { height: auto; margin-bottom: 1; }
    #orphan-buttons { height: auto; align-horizontal: right; }
    #orphan-buttons Button { margin-left: 1; }
    """

    def __init__(self, orphan: OrphanedReview) -> None:
        super().__init__()
        self._orphan = orphan

    def compose(self) -> ComposeResult:
        paths = "\n".join(f"  • {p}" for p in self._orphan.paths[:15])
        if len(self._orphan.paths) > 15:
            paths += f"\n  … and {len(self._orphan.paths) - 15} more"
        body = (
            "ON DISK · AI REVIEW\nResume compares the pre-AI baseline with the working tree. "
            "Discarding the baseline keeps the written files and ends review without staging.\n\n"
            f"Files under review ({len(self._orphan.paths)}):\n{paths}"
        )
        if self._orphan.prompt:
            body += f"\n\nLast prompt: {self._orphan.prompt[:200]}"
        with Vertical(id="orphan-card"):
            yield Static("Resume Unfinished AI Review?", id="orphan-title", markup=False)
            yield Static(body, id="orphan-body", markup=False)
            with Horizontal(id="orphan-buttons"):
                yield Button("Discard Baseline", id="orphan-discard", variant="error")
                yield Button("Resume AI Review", id="orphan-resume", variant="primary")

    @on(Button.Pressed, "#orphan-resume")
    def action_resume(self) -> None:
        self.dismiss("resume")

    @on(Button.Pressed, "#orphan-discard")
    def _discard(self) -> None:
        self.dismiss("discard")


class InitGitScreen(ModalScreen[GitInitResult | None]):
    """Explicit opt-in dialog to initialize a real Git repository for the active project."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    InitGitScreen { align: center middle; background: $background 60%; }
    #init-git-card {
        width: 74; max-width: 94%; height: auto; max-height: 96%; padding: 1 2;
        border: round $primary; background: $surface;
    }
    #init-git-title { text-style: bold; color: $primary; height: 1; margin-bottom: 1; }
    #init-git-body { height: auto; margin-bottom: 1; }
    #init-git-path { color: $text-muted; height: auto; margin-bottom: 1; }
    #init-git-card .init-git-label { height: 1; color: $text-muted; }
    #init-git-branch { height: 3; margin-bottom: 1; }
    #init-git-error { display: none; height: auto; color: $text-error; margin-top: 1; }
    #init-git-buttons { dock: bottom; height: 2; padding-top: 1; align-horizontal: right; background: $surface; }
    #init-git-buttons Button { width: 1fr; min-width: 0; padding: 0; }
    """

    def __init__(self, home: str | Path, *, reason: str = "") -> None:
        super().__init__()
        self._home = Path(home).expanduser().resolve()
        self._reason = reason
        self._busy = False

    def compose(self) -> ComposeResult:
        lead = f"{self._reason}\n\n" if self._reason else ""
        body = (
            f"{lead}"
            "Git is optional — local inline diffs, AI Review, and Lineage impact already work via "
            "the invisible shadow baseline without adding a .git folder.\n"
            "Initialize Git to unlock first-class Branch / PR Compare, Git status, and branch creation."
        )
        with VerticalScroll(id="init-git-card"):
            yield Static("Initialize Git Repository", id="init-git-title", markup=False)
            yield Static(body, id="init-git-body", markup=False)
            yield Static(f"Directory: {self._home}", id="init-git-path", markup=False)
            yield Static("Initial branch name", classes="init-git-label", markup=False)
            yield Input(value="main", placeholder="main", id="init-git-branch")
            yield Checkbox(
                "Create dbt .gitignore if missing",
                value=True, compact=True,
                tooltip="Ignore build outputs, packages, logs, .env and profiles.yml",
                id="init-git-gitignore",
            )
            yield Checkbox(
                "Commit eligible project files now",
                value=True, compact=True,
                tooltip="Uncheck to choose files and make your first commit in the Git tab",
                id="init-git-commit",
            )
            yield Static("", id="init-git-error", markup=False)
            with Horizontal(id="init-git-buttons"):
                yield Button("Keep Shadow Diff", id="init-git-cancel", compact=True)
                yield Button("Initialize Git", id="init-git-confirm", variant="primary", compact=True)

    def on_mount(self) -> None:
        self.query_one("#init-git-confirm", Button).focus()

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        for wid in ("#init-git-branch", "#init-git-gitignore", "#init-git-commit", "#init-git-confirm", "#init-git-cancel"):
            self.query_one(wid).disabled = busy

    def _show_error(self, message: str) -> None:
        err = self.query_one("#init-git-error", Static)
        err.display = bool(message)
        err.update(message)

    @on(Button.Pressed, "#init-git-cancel")
    def action_cancel(self) -> None:
        if not self._busy:
            self.dismiss(None)

    @on(Input.Submitted, "#init-git-branch")
    def _branch_submitted(self) -> None:
        self._confirm()

    @on(Button.Pressed, "#init-git-confirm")
    def _confirm(self) -> None:
        if self._busy:
            return
        ide = cast("DataPugApp", self.app)
        key = str(self._home)
        if ide.diff_controller.is_git_init_busy(key):
            return
        existing = ide.diff_controller._managers.get(key)
        if ide.diff_controller._has_pending_ai_review(existing):
            msg = "Accept or Revert pending AI Review changes before initializing Git."
            self._show_error(msg)
            ide._set_status(msg)
            return
        branch = self.query_one("#init-git-branch", Input).value.strip() or "main"
        create_gitignore = self.query_one("#init-git-gitignore", Checkbox).value
        create_commit = self.query_one("#init-git-commit", Checkbox).value
        self._set_busy(True)
        self._show_error("")
        ide.diff_controller._set_git_init_busy(key, True)

        async def run_init() -> None:
            result: GitInitResult | None = None
            try:
                result = await asyncio.to_thread(
                    initialize_git_repository,
                    self._home,
                    initial_branch=branch,
                    create_initial_commit=create_commit,
                    create_gitignore=create_gitignore,
                )
            except (ShadowGitError, DbtError, OSError) as exc:
                msg = str(exc) or "Could not initialize Git repository."
                if self.is_mounted:
                    self._set_busy(False)
                    self._show_error(msg)
                ide._set_status(msg)
                self.app.notify(msg, title="Git Initialization Failed", severity="error", timeout=8)
                return
            finally:
                if result is None:
                    ide.diff_controller._set_git_init_busy(key, False)
            if self.is_mounted:
                self.dismiss(result)
            else:
                ide.diff_controller._set_git_init_busy(key, False)

        self.run_worker(run_init(), exit_on_error=False)


class LineageDiffPopup(Vertical, can_focus=True):
    """Floating Lineage Diff & Impact Inspector powered by UnifiedDiffRenderer."""

    BINDINGS = [Binding("escape", "close", "Close diff view", id="lineage_diff_close")]

    def __init__(self, *, id: str = "lineage-diff-popup") -> None:
        super().__init__(id=id)
        self.node_key = ""
        self.display = False

    def compose(self) -> ComposeResult:
        with FloatingHeader("#lineage-diff-popup", id="lineage-diff-header", classes="lineage-floating-header"):
            yield Static("", id="lineage-diff-title", classes="lineage-floating-title", markup=False)
            yield Static("", id="lineage-diff-mode", classes="lineage-floating-badge", markup=False)
            yield Button("dbt Build", id="lineage-diff-build", variant="primary", compact=True,
                         tooltip="Generate dbt build --select command")
            yield Button(Content("[x]"), id="lineage-diff-close", classes="pane-close", compact=True,
                         tooltip="Close diff view (Esc)")
        with TabbedContent(id="lineage-diff-tabs"):
            with TabPane("Code Diff", id="lineage-diff-tab-code"):
                yield UnifiedDiffRenderer(id="lineage-diff-renderer")
            with TabPane("Columns", id="lineage-diff-tab-columns"):
                yield DataTable(id="lineage-diff-columns-table", zebra_stripes=True)
                yield Static("", id="lineage-diff-columns-empty", markup=False)
            with TabPane("Sources & Impact", id="lineage-diff-tab-impact"):
                with VerticalScroll(id="lineage-diff-impact-scroll"):
                    yield Static("", id="lineage-diff-impact-body", markup=False)

    def on_mount(self) -> None:
        table = self.query_one("#lineage-diff-columns-table", DataTable)
        table.add_columns("Column", "Change", "Type", "Tests / Docs", "Risk")

    def show_impact(
        self,
        report: LineageImpactReport,
        impact: NodeImpact | None,
        *,
        focus_tab: str = "lineage-diff-tab-code",
    ) -> None:
        self.node_key = impact.key if impact else ""
        title_text = (
            f"{impact.badge} {impact.name} · {impact.path}"
            if impact
            else f"Impact Overview · {report.summary_text()}"
        )
        if impact and getattr(impact.status, "value", impact.status) == "unchanged" and impact.file_diff:
            title_text = f"File diff · {impact.path}"
        self.query_one("#lineage-diff-title", Static).update(title_text)
        mode_text = ("ON DISK · AI REVIEW · Before AI → working tree" if report.mode == DiffMode.AI_REVIEW
                     else f"{report.mode.value}: {report.label}")
        self.query_one("#lineage-diff-mode", Static).update(mode_text)

        # 1. Unified code diff tab
        renderer = self.query_one("#lineage-diff-renderer", UnifiedDiffRenderer)
        fdiff = impact.file_diff if impact else next(iter(report.file_diffs.values()), None)
        renderer.show_diff(
            fdiff,
            mode=report.mode,
            base_label=report.base_ref,
            target_label=report.target_ref,
        )

        # 2. Column table diffs tab
        table = self.query_one("#lineage-diff-columns-table", DataTable)
        table.clear()
        empty_note = self.query_one("#lineage-diff-columns-empty", Static)
        cols: tuple[ColumnDiff, ...] = impact.column_diffs if impact else ()
        if not cols and impact is None:
            # Project-wide summary of all changed columns when inspecting overall PR impact.
            gathered: list[tuple[str, ColumnDiff]] = []
            for item in (*report.node_impacts.values(), *report.deleted_nodes):
                for col in item.column_diffs:
                    gathered.append((item.name, col))
            if gathered:
                for node_name, col in gathered:
                    self._add_column_row(table, f"{node_name}.{col.name}", col)
                table.display = True
                empty_note.display = False
            else:
                table.display = False
                empty_note.display = True
                empty_note.update("No column definition changes detected across modified nodes.")
        elif cols:
            for col in cols:
                label = f"{col.old_name} → {col.name}" if col.status == "renamed" else col.name
                self._add_column_row(table, label, col)
            table.display = True
            empty_note.display = False
        else:
            table.display = False
            empty_note.display = True
            empty_note.update("No column changes detected for this node.")

        # 3. Sources & Impact summary tab
        lines: list[str] = [f"Comparison: {report.label} ({report.mode.value})", f"Summary: {report.summary_text()}", ""]
        if impact is not None and impact.impacted_by:
            lines.append("Impacted by upstream change(s): " + ", ".join(impact.impacted_by))
            lines.append("")
        if impact is not None and impact.source_diff is not None:
            sdiff = impact.source_diff
            lines.append(f"Source Diff: {sdiff.full_name} [{sdiff.status.upper()}] ({sdiff.path})")
            for fname, old_v, new_v in sdiff.changed_fields:
                lines.append(f"  • {fname}: {old_v or '(unset)'} → {new_v or '(unset)'}")
            lines.append("")
        if report.source_diffs:
            lines.append(f"Modified Sources ({len(report.source_diffs)}):")
            for sd in report.source_diffs:
                fields = ", ".join(f"{f}: {ov or '∅'}→{nv or '∅'}" for f, ov, nv in sd.changed_fields)
                lines.append(f"  • {sd.full_name} [{sd.status}]" + (f" · {fields}" if fields else ""))
            lines.append("")
        if report.deleted_nodes:
            lines.append(f"Historical Deleted Nodes ({len(report.deleted_nodes)}):")
            for dn in report.deleted_nodes:
                src_note = (
                    "verified from baseline manifest"
                    if dn.baseline_source == "manifest"
                    else "inferred from raw SQL"
                )
                lines.append(f"  • [DEL] {dn.name} ({dn.kind}) — {dn.path} [{src_note}]")
            lines.append("")
        if report.edge_diffs:
            lines.append(f"Topology Changes ({len(report.edge_diffs)} edge(s)):")
            for ed in report.edge_diffs[:60]:
                tag = {"added": "[+EDGE]", "removed": "[-EDGE]", "rewired": "[~REWIRED]"}.get(ed.status, "[EDGE]")
                suffix = f" · {ed.detail}" if ed.detail else ""
                lines.append(f"  • {tag} {ed.source_name} → {ed.target_name}{suffix}")
            lines.append("")
        if report.baseline_notes:
            prefix = "Baseline Notes (Incomplete Baseline):" if report.baseline_incomplete else "Baseline Notes:"
            lines.append(prefix)
            for note in report.baseline_notes:
                lines.append(f"  • {note}")
            lines.append("")
        if report.macro_changes:
            lines.append(f"Modified Macros ({len(report.macro_changes)}):")
            for mc in report.macro_changes:
                callers = ", ".join(mc.caller_names) if mc.caller_names else "callers unresolved (full build advised)"
                lines.append(f"  • {', '.join(mc.macro_names)} ({mc.path}) → {callers}")
            lines.append("")
        downstream = [n for n in report.node_impacts.values() if getattr(n.status, "value", n.status) == "downstream_impacted"]
        if downstream:
            lines.append(f"Downstream Impacted Nodes ({len(downstream)}):")
            for dn in sorted(downstream, key=lambda item: item.name):
                via = ", ".join(dn.impacted_by)
                lines.append(f"  • {dn.name} ({dn.kind})" + (f" ← {via}" if via else ""))
        self.query_one("#lineage-diff-impact-body", Static).update("\n".join(lines))

        tabs = self.query_one("#lineage-diff-tabs", TabbedContent)
        tabs.active = focus_tab
        self.display = True

    @staticmethod
    def _add_column_row(table: DataTable, label: str, col: ColumnDiff) -> None:
        status_labels = {
            "added": Text("+ Added", style="bold green"),
            "removed": Text("- Removed", style="bold red"),
            "renamed": Text("~ Renamed", style="bold red"),
            "type_changed": Text("~ Type", style="bold yellow"),
            "docs_or_tests_changed": Text("~ Docs/Tests", style="cyan"),
        }
        type_str = (
            f"{col.old_type or '?'} → {col.new_type or '?'}"
            if col.old_type != col.new_type
            else (col.new_type or col.old_type or "—")
        )
        notes: list[str] = []
        if col.added_tests:
            notes.append("+" + ",".join(col.added_tests))
        if col.removed_tests:
            notes.append("-" + ",".join(col.removed_tests))
        if col.old_description != col.new_description:
            notes.append("desc changed")
        risk = Text("BREAKING", style="bold red") if col.breaking else Text("Safe", style="dim green")
        table.add_row(label, status_labels.get(col.status, col.status), type_str, "; ".join(notes) or "—", risk)

    def close_popup(self) -> None:
        self.display = False
        self.node_key = ""

    def action_close(self) -> None:
        cast("DataPugApp", self.app).lineage.close_diff_popup()


class DiffController:
    """Coordinates shadow-git AI_REVIEW, GIT_DIFF, and BRANCH_COMPARE across DataPugApp."""

    _DRAFT_DIFF_DELAY = 0.32  # Match Problems (dbt_authoring._DELAY) debounce while typing.

    def __init__(self, ide: DataPugApp) -> None:
        self.ide = ide
        self._managers: dict[str, DiffStateManager] = {}
        self._active_hunks: dict[tuple[str, str], int] = {}
        self._checked_orphans: set[str] = set()
        self._git_diff_dismissed: set[str] = set()
        self._head_cache: dict[tuple[str, str, bool, str], tuple[str | None, str | None]] = {}
        self._draft_timer = None
        self._draft_timer_seq = 0
        self._draft_target: tuple[str, str] | None = None
        self._last_synced_draft: tuple[str, str, int] | None = None
        self._draft_pending = False
        self._draft_busy = False
        self._impact_timer = None
        self._impact_pending = False
        self._impact_busy = False
        self._impact_epoch = 0
        self._refresh_epoch = 0
        self._git_missing_error = ""
        self._notified_missing_git = False
        self._notified_non_git: set[str] = set()
        self._init_git_busy: set[str] = set()
        self._init_git_tokens: dict[str, tuple[str, str]] = {}
        self._init_git_seq: int = 0
        self.impact_report: LineageImpactReport | None = None

    def _cache_dir(self) -> Path:
        return Path(self.ide.session._memory.path.parent) / "cache"

    def manager_for(self, home: str | Path) -> DiffStateManager | None:
        if not home or not str(home).strip():
            return None
        key = str(Path(home).expanduser().resolve())
        mgr = self._managers.get(key)
        if mgr is None:
            try:
                mgr = DiffStateManager(key, cache_dir=self._cache_dir())
                self._git_missing_error = ""
            except ShadowGitError as exc:
                self._git_missing_error = str(exc)
                return None
            self._managers[key] = mgr
        return mgr

    def active_manager(self) -> DiffStateManager | None:
        home = self.ide._dbt_home
        return self.manager_for(home) if home else None

    def cached_manager(self, home: str | Path | None = None) -> DiffStateManager | None:
        """Return an already-initialized manager without spawning Git."""
        target = str(home or self.ide._dbt_home or "").strip()
        if not target:
            return None
        key = str(Path(target).expanduser().resolve())
        return self._managers.get(key)

    def is_git_diff_wanted(self, home: str | Path | None = None) -> bool:
        """Whether inline Git diff is toggled on for the project, without spawning Git."""
        target = str(home or self.ide._dbt_home or "").strip()
        if not target:
            return False
        key = str(Path(target).expanduser().resolve())
        return key not in self._git_diff_dismissed

    def is_real_git_project(self, home: str | Path | None = None) -> bool:
        target = home or self.ide._dbt_home
        if not target:
            return False
        mgr = self.manager_for(target)
        return bool(mgr is not None and mgr.is_real_git)

    def missing_git_problem(self, home: str | Path | None = None) -> tuple[str, str] | None:
        """Return ``(kind, home_key)`` from cached state without spawning Git per keystroke."""
        target = str(home or self.ide._dbt_home or self.ide.session.dbt_project_dir or "").strip()
        if not target:
            return None
        key = str(Path(target).expanduser().resolve())
        mgr = self._managers.get(key)
        if mgr is not None:
            return None if mgr.is_real_git else ("no_repo", key)
        if self._git_missing_error:
            return ("no_git_cli", key)
        return None

    def is_git_init_busy(self, home: str | Path | None = None) -> bool:
        if home is None:
            return bool(self._init_git_busy)
        target = str(home).strip()
        if not target:
            return False
        key = str(Path(target).expanduser().resolve())
        return key in self._init_git_busy

    def _set_git_init_busy(self, key: str, busy: bool) -> None:
        if busy:
            self._init_git_busy.add(key)
        else:
            self._init_git_busy.discard(key)

    @staticmethod
    def _has_pending_ai_review(mgr: DiffStateManager | None) -> bool:
        if mgr is None:
            return False
        if mgr.mode == DiffMode.AI_REVIEW or mgr.locked_ai_paths():
            return True
        try:
            return mgr.shadow.has_active_ai_review()
        except ShadowGitError:
            return False

    def _register_init_git_token(self, home_key: str) -> str:
        self._init_git_seq += 1
        token = f"g{self._init_git_seq}"
        self._init_git_tokens[token] = (self.ide._workspace_key, home_key)
        while len(self._init_git_tokens) > 32:
            oldest = next(iter(self._init_git_tokens))
            self._init_git_tokens.pop(oldest, None)
        return token

    def _notify_badges(self) -> None:
        if not self.ide.is_mounted or self.ide._closing or not self.ide._workspace_ready:
            return
        refresh = getattr(self.ide, "refresh_model_badges", None)
        if callable(refresh):
            refresh()

    def baseline_button_label(self, home: str | Path | None = None) -> str:
        """Compact cached label describing the active diff baseline or comparison (zero Git I/O)."""
        mgr = self.cached_manager(home)
        if mgr is None:
            return "Base: HEAD"
        return mgr.short_baseline_label()

    def _refresh_problems(self) -> None:
        if not self.ide.is_mounted or self.ide._closing:
            return
        from .problems import ProblemsPanel

        try:
            self.ide.query_one(ProblemsPanel).refresh_workspace_problems()
        except Exception:
            pass

    def current_path(self) -> str:
        link = self.ide._dbt_file
        return link["path"] if link else ""

    def _git_diff_active(self, mgr: DiffStateManager) -> bool:
        return str(mgr.workspace) not in self._git_diff_dismissed

    @property
    def git_diff_enabled(self) -> bool:
        mgr = self.active_manager()
        return bool(mgr is not None and self._git_diff_active(mgr))

    def _cancel_draft_timer(self) -> None:
        self._draft_timer_seq += 1
        self._draft_target = None
        if self._draft_timer is not None:
            self._draft_timer.stop()
            self._draft_timer = None

    def _cancel_impact_timer(self) -> None:
        if self._impact_timer is not None:
            self._impact_timer.stop()
            self._impact_timer = None

    def toggle_git_diff(self) -> bool:
        mgr = self.active_manager()
        if mgr is None:
            if self._git_missing_error:
                msg = (
                    "Git is not installed or not on PATH — install Git to enable "
                    "inline diffs, Lineage change tracking, AI Review, and Branch Compare."
                )
                self.ide._set_status(msg)
                self.ide.notify(msg, title="Git Not Found", severity="warning", timeout=8)
            else:
                self.ide._set_status("Inline Git diff requires an open dbt project.")
            return False
        ws = str(mgr.workspace)
        self._last_synced_draft = None
        if ws in self._git_diff_dismissed:
            self._git_diff_dismissed.discard(ws)
            self.schedule_draft_refresh(immediate=True)
            self.request_lineage_impact(immediate=True)
            label = mgr.working_baseline_label()
            self.ide._set_status(f"Inline Git diff on ({label}).")
            self.ide._sync_git_diff_toggle()
            self._notify_badges()
            return True
        self._git_diff_dismissed.add(ws)
        self._cancel_draft_timer()
        self._draft_pending = False
        if mgr.mode == DiffMode.GIT_DIFF:
            self._cancel_impact_timer()
            self._impact_pending = False
            self._impact_epoch += 1
            self.impact_report = None
            self.ide.lineage.set_impact_report(None)
        self.sync_editor()
        self.ide._set_status("Inline Git diff off.")
        self.ide._sync_git_diff_toggle()
        self._notify_badges()
        return False

    def invalidate_head_cache(self, home: str | None = None) -> None:
        self._last_synced_draft = None
        if home is None:
            self._head_cache.clear()
        else:
            ws = str(Path(home).expanduser().resolve())
            self._head_cache = {k: v for k, v in self._head_cache.items() if k[0] != ws}

    def _live_drafts(self, home: str) -> dict[str, str]:
        try:
            return dict(self.ide._dbt_project_drafts(home))
        except Exception:
            return {}

    def begin_omp_turn(self, home: str) -> str | None:
        """Snapshot the workspace working tree into ShadowGit before an OMP turn starts."""
        if not home:
            return None
        if self.is_git_init_busy(home):
            raise DbtError("Git initialization is in progress for this project; wait for it to finish before running AI.")
        mgr = self.manager_for(home)
        if mgr is None:
            if self._git_missing_error and not self._notified_missing_git:
                self._notified_missing_git = True
                msg = (
                    "Git is not installed or not on PATH — install Git to enable "
                    "ShadowGit AI turn history, inline diffs, Lineage tracking, and Branch Compare."
                )
                self.ide._set_status(msg)
                self.ide.notify(msg, title="Git Not Found", severity="warning", timeout=8)
            return None
        try:
            return mgr.begin_omp_turn()
        except ShadowGitError as exc:
            self.ide._set_status(f"ShadowGit baseline unavailable ({exc}).")
            return None

    def finish_omp_turn(
        self,
        home: str,
        before_commit: str | None,
        *,
        turn_id: str,
        chat_id: str,
        chat_title: str,
        turn_number: int,
        prompt: str,
        auto_apply: bool,
    ) -> AITurnRecord | None:
        """Record an OMP turn in ShadowGit turn history and refresh editor/diff/lineage views."""
        if not home or not before_commit or self.is_git_init_busy(home):
            return None
        mgr = self.manager_for(home)
        if mgr is None:
            return None
        try:
            record, _ = mgr.finish_omp_turn(
                before_commit,
                turn_id=turn_id,
                chat_id=chat_id,
                chat_title=chat_title,
                turn_number=turn_number,
                prompt=prompt,
                auto_apply=auto_apply,
            )
        except ShadowGitError as exc:
            self.ide._set_status(f"ShadowGit turn recording unavailable ({exc}).")
            self.sync_editor()
            return None
        if record is None:
            return None
        self._git_diff_dismissed.discard(str(mgr.workspace))
        self._cancel_draft_timer()
        self._last_synced_draft = None
        self.invalidate_head_cache(home)
        self._reload_paths_into_editor(home, record.paths)
        self.sync_editor()
        if self.refresh_lineage_impact(refresh_diffs=False) is None:
            self._notify_badges()
        return record

    def diff_omp_turn(self, home: str, turn_id: str) -> list[FileDiff]:
        """Return ShadowGit FileDiffs for a recorded AI turn."""
        mgr = self.manager_for(home)
        if mgr is None:
            return []
        try:
            return mgr.diff_turn(turn_id)
        except ShadowGitError as exc:
            self.ide._set_status(str(exc))
            return []

    def revert_omp_turn(self, home: str, turn_id: str) -> bool:
        """Restore all files touched by a recorded AI turn back to its pre-turn ShadowGit snapshot."""
        mgr = self.manager_for(home)
        if mgr is None:
            self.ide._set_status("ShadowGit is unavailable for this project.")
            return False
        turn = mgr.shadow.get_turn(turn_id)
        if turn is None:
            self.ide._set_status("AI turn snapshot not found.")
            return False
        try:
            self._protect_drafts(home, frozenset(turn.paths), ai=True)
            tr = mgr.revert_turn(turn_id)
        except (ShadowGitError, DbtError) as exc:
            self.ide._set_status(str(exc))
            return False
        self._reload_paths_into_editor(home, tr.reloaded_paths)
        self._cancel_draft_timer()
        self._last_synced_draft = None
        self.invalidate_head_cache(home)
        self.refresh_lineage_impact(refresh_diffs=True)
        self.sync_editor()
        self._notify_badges()
        self.ide._set_status(tr.message)
        return True

    def check_orphaned_on_open(self, home: str) -> None:
        if not home or self.ide._closing:
            return
        key = str(Path(home).expanduser().resolve())
        if key in self._checked_orphans:
            self._refresh_problems()
            return
        self._checked_orphans.add(key)
        mgr = self.manager_for(home)
        if mgr is None:
            if self._git_missing_error and not self._notified_missing_git:
                self._notified_missing_git = True
                msg = (
                    "Git is not installed or not on PATH — install Git to enable "
                    "inline diffs, Lineage change tracking, AI Review, and Branch Compare."
                )
                self.ide._set_status(msg)
                self.ide.notify(msg, title="Git Not Found", severity="warning", timeout=8)
            self._refresh_problems()
            return
        if not mgr.is_real_git and key not in self._notified_non_git:
            self._notified_non_git.add(key)
            token = self._register_init_git_token(key)
            self.ide.notify(
                "No .git repository detected — tracking local edits and Lineage impact "
                "using an invisible shadow baseline (no .git created). "
                f"[@click=app.init_git_now('{token}')]Initialize Git[/] to run git init with .gitignore & initial commit.",
                title="No Git Repository",
                severity="information",
                timeout=12,
                markup=True,
            )
        self._refresh_problems()
        try:
            orphan = mgr.detect_orphaned_review()
        except ShadowGitError:
            return
        if orphan is None:
            if self._git_diff_active(mgr):
                self.schedule_draft_refresh(immediate=True)
                self.request_lineage_impact(immediate=True)
            return

        def resolved(choice: str | None) -> None:
            if choice == "discard":
                mgr.discard_orphaned_review()
                self.ide._set_status("Discarded orphaned AI Review shadow baseline.")
            else:
                diffs = mgr.resume_orphaned_review()
                self._git_diff_dismissed.discard(key)
                # The project may have changed while the prompt was open. Show
                # the first live review hunk, not an old page or an ordinary Git diff.
                if mgr.mode != DiffMode.AI_REVIEW:
                    self.ide._set_status("No pending AI Review changes remain.")
                elif diffs:
                    first = next(iter(diffs.values()))
                    row = max(0, first.hunks[0].new_start - 1) if first.hunks else 0
                    self.ide.open_dbt_file(home, first.path, row=row)
                    if self.current_path() == first.path:
                        self.ide._set_status(f"Resumed AI Review ({len(diffs)} pending file(s)).")
                else:
                    self.ide._set_status("AI Review is locked but the comparison could not be loaded.")
            self.sync_editor()
            self.refresh_lineage_impact()

        self.ide.push_screen(OrphanedReviewScreen(orphan), resolved)

    def _active_hunk_index(self, mgr: DiffStateManager, path: str, fdiff: FileDiff | None) -> int:
        key = (str(mgr.workspace), path)
        idx = self._active_hunks.get(key, 0)
        if fdiff and fdiff.hunks:
            idx = max(0, min(idx, len(fdiff.hunks) - 1))
        else:
            idx = 0
        self._active_hunks[key] = idx
        return idx

    def _comparison(self, mgr: DiffStateManager, path: str) -> _Comparison:
        ai = mgr.mode == DiffMode.AI_REVIEW
        file = mgr.file_diff(path)
        return _Comparison(mgr, self.ide._workspace_key, mgr.mode, path, file,
                           self._active_hunk_index(mgr, path, file), self.ide.editor.draft_revision,
                           mgr.mode_badge(), mgr.all_diffs() if ai else {},
                           mgr.locked_ai_paths() if ai else frozenset())

    def _apply_editor_overlay(self, mgr: DiffStateManager, path: str) -> None:
        ide = self.ide
        if not ide.is_mounted or ide._closing or not ide._workspace_ready:
            return
        base_screen = ide.screen_stack[0] if ide.screen_stack else ide.screen
        try:
            bar = base_screen.query_one(UnifiedDiffBar)
        except Exception:
            return
        editor = ide.editor
        fdiff = mgr.file_diff(path)
        locked_reason = mgr.lock_reason(path)
        editor.set_diff_lock(locked_reason.replace("Accept or Revert", "Keep or Revert"))

        show_overlay = (
            (mgr.mode == DiffMode.AI_REVIEW and fdiff is not None)
            or mgr.mode == DiffMode.BRANCH_COMPARE
            or (mgr.mode == DiffMode.GIT_DIFF and self._git_diff_active(mgr) and fdiff is not None)
        )
        was_bar_visible = bar.display
        was_warning_visible = bar.query_one("#diff-external-warning", Static).display
        cursor_was_visible = editor.cursor_is_visible()
        external_warning = mgr.external_warnings.get(path, "")
        if show_overlay:
            editor.set_inline_diff(file_diff_to_inline_changes(fdiff))
            bar.update_state(
                comparison=self._comparison(mgr, path),
                external_warning=external_warning,
                is_real_git=mgr.is_real_git,
            )
            bar_grew = (not was_bar_visible and bar.display) or (not was_warning_visible and bool(external_warning))
            if bar_grew and cursor_was_visible and editor.pending_patch is None:
                editor.call_after_refresh(editor.keep_cursor_visible, editor.selection_revision)
        else:
            if not (ide.inline_git and ide.inline_git.enabled):
                editor.set_inline_diff(None)
            bar.update_state(comparison=None)
        ide._sync_git_diff_toggle()

    def sync_editor(self, *, check_external: bool = False, defer_git_diff: bool = False) -> None:
        ide = self.ide
        if not ide.is_mounted or ide._closing or not ide._workspace_ready:
            return
        base_screen = ide.screen_stack[0] if ide.screen_stack else ide.screen
        try:
            bar = base_screen.query_one(UnifiedDiffBar)
        except Exception:
            return
        editor = ide.editor
        home = ide._dbt_home
        path = self.current_path()
        if not home or not path or ide.function_mode:
            self._cancel_draft_timer()
            self._last_synced_draft = None
            editor.set_diff_lock("")
            if not (ide.inline_git and ide.inline_git.enabled):
                editor.set_inline_diff(None)
            bar.update_state(comparison=None)
            ide._sync_git_diff_toggle()
            return
        mgr = self.manager_for(home)
        if mgr is None:
            self._cancel_draft_timer()
            self._last_synced_draft = None
            editor.set_diff_lock("")
            bar.update_state(comparison=None)
            ide._sync_git_diff_toggle()
            return

        if check_external and mgr.mode == DiffMode.AI_REVIEW:
            self._cancel_draft_timer()
            try:
                mgr.check_external_edits()
            except ShadowGitError:
                pass
        elif mgr.mode == DiffMode.GIT_DIFF and self._git_diff_active(mgr):
            if defer_git_diff or (
                (self._draft_timer is not None or self._draft_busy or self._draft_pending)
                and self._draft_target == (home, path)
            ):
                editor.set_diff_lock("")
                if editor.pending_patch is not None or (bar.comparison and bar.comparison.path != path):
                    bar.update_state(comparison=None)
                ide._sync_git_diff_toggle()
                return
            self._cancel_draft_timer()
            cache_key = (str(mgr.workspace), mgr.base_ref, mgr.base_three_dot, path)
            already_synced = (
                self._last_synced_draft == (home, path, editor.draft_revision)
                and cache_key in self._head_cache
            )
            self._last_synced_draft = (home, path, editor.draft_revision)
            if already_synced:
                pass
            elif cache_key in self._head_cache:
                _, head_text = self._head_cache[cache_key]
                try:
                    mgr.update_live_draft(path, ide._page_document(editor.text), head_text)
                except ShadowGitError:
                    pass
            else:
                self.schedule_draft_refresh(immediate=True)
        else:
            self._cancel_draft_timer()

        self._apply_editor_overlay(mgr, path)

    def schedule_draft_refresh(self, *, immediate: bool = False) -> None:
        """Debounced live diff refresh for the active editor buffer (zero keystroke I/O)."""
        ide = self.ide
        if not ide.is_mounted or ide._closing or not ide._workspace_ready:
            return
        home = ide._dbt_home
        path = self.current_path()
        if not home or not path or ide.function_mode:
            self._cancel_draft_timer()
            return
        if not immediate:
            if self._last_synced_draft == (home, path, ide.editor.draft_revision):
                return
            mgr = self.cached_manager(home)
            if mgr is not None and (mgr.mode != DiffMode.GIT_DIFF or not self._git_diff_active(mgr)):
                self._cancel_draft_timer()
                return
            if mgr is None and not self.is_git_diff_wanted(home):
                self._cancel_draft_timer()
                return
        self._cancel_draft_timer()
        seq = self._draft_timer_seq
        self._draft_target = (home, path)
        if immediate:
            ide.call_after_refresh(self._start_draft_refresh, seq)
        else:
            expected_rev = ide.editor.draft_revision
            self._draft_timer = ide.set_timer(
                self._DRAFT_DIFF_DELAY,
                lambda: self._start_draft_refresh(seq, expected_rev=expected_rev),
            )

    def _start_draft_refresh(self, seq: int | None = None, *, expected_rev: int | None = None) -> None:
        if seq is not None and seq != self._draft_timer_seq:
            return
        self._draft_timer = None
        ide = self.ide
        if not ide.is_mounted or ide._closing or not ide._workspace_ready:
            return
        if expected_rev is not None and ide.editor.draft_revision != expected_rev:
            self.schedule_draft_refresh()
            return
        self._draft_pending = True
        if not self._draft_busy:
            self._draft_busy = True
            ide.run_worker(self._run_draft_loop(), exit_on_error=False)

    async def _run_draft_loop(self) -> None:
        try:
            while self._draft_pending:
                self._draft_pending = False
                ide = self.ide
                if not ide.is_mounted or ide._closing or not ide._workspace_ready:
                    return
                home = ide._dbt_home
                path = self.current_path()
                if not home or not path or ide.function_mode:
                    continue
                mgr = self.manager_for(home)
                if mgr is None or mgr.mode != DiffMode.GIT_DIFF or not self._git_diff_active(mgr):
                    continue
                self._refresh_epoch += 1
                epoch = self._refresh_epoch
                rev = ide.editor.draft_revision
                live_text = ide._page_document(ide.editor.text)
                base_ref = mgr.base_ref
                base_three_dot = mgr.base_three_dot
                cache_key = (str(mgr.workspace), base_ref, base_three_dot, path)
                cached = self._head_cache.get(cache_key)
                if cached is None:
                    try:
                        head_oid = await asyncio.to_thread(mgr.effective_base_commit)
                        head_text = (
                            await asyncio.to_thread(mgr.shadow.show_ref_file, head_oid, path)
                            if head_oid
                            else None
                        )
                    except ShadowGitError:
                        continue
                    self._head_cache[cache_key] = (head_oid, head_text)
                else:
                    _, head_text = cached

                if (
                    not ide.is_mounted
                    or ide._closing
                    or epoch != self._refresh_epoch
                    or ide._dbt_home != home
                    or self.current_path() != path
                    or ide.editor.draft_revision != rev
                ):
                    continue
                try:
                    await asyncio.to_thread(mgr.update_live_draft, path, live_text, head_text)
                except ShadowGitError:
                    continue
                if (
                    not ide.is_mounted
                    or ide._closing
                    or epoch != self._refresh_epoch
                    or ide._dbt_home != home
                    or self.current_path() != path
                    or ide.editor.draft_revision != rev
                    or mgr.mode != DiffMode.GIT_DIFF
                    or not self._git_diff_active(mgr)
                ):
                    continue
                self._last_synced_draft = (home, path, rev)
                self._apply_editor_overlay(mgr, path)
                self._notify_badges()
                if ide.lineage.visible or mgr.mode != DiffMode.GIT_DIFF:
                    self.request_lineage_impact()
        finally:
            self._draft_busy = False

    def request_lineage_impact(self, *, immediate: bool = False) -> None:
        """Schedule a background Lineage impact refresh reflecting disk + live editor drafts."""
        ide = self.ide
        if not ide.is_mounted or ide._closing or not ide._workspace_ready:
            return
        if self._impact_timer is not None:
            self._impact_timer.stop()
            self._impact_timer = None
        if immediate:
            ide.call_after_refresh(self._start_lineage_impact)
        else:
            self._impact_timer = ide.set_timer(0.22, self._start_lineage_impact)

    def _start_lineage_impact(self) -> None:
        self._impact_timer = None
        ide = self.ide
        if not ide.is_mounted or ide._closing or not ide._workspace_ready:
            return
        self._impact_pending = True
        if not self._impact_busy:
            self._impact_busy = True
            ide.run_worker(self._run_lineage_impact_loop(), exit_on_error=False)

    async def _run_lineage_impact_loop(self) -> None:
        try:
            while self._impact_pending:
                self._impact_pending = False
                ide = self.ide
                if not ide.is_mounted or ide._closing or not ide._workspace_ready:
                    return
                home = ide._dbt_home
                if not home:
                    self.impact_report = None
                    ide.lineage.set_impact_report(None)
                    continue
                mgr = self.manager_for(home)
                if mgr is None:
                    self.impact_report = None
                    ide.lineage.set_impact_report(None)
                    continue
                if mgr.mode == DiffMode.GIT_DIFF and not self._git_diff_active(mgr):
                    self.impact_report = None
                    ide.lineage.set_impact_report(None)
                    continue
                self._impact_epoch += 1
                impact_epoch = self._impact_epoch
                expected_mode = mgr.mode
                drafts = self._live_drafts(home)
                graph = ide.lineage.graph
                index = graph.index if graph is not None else ide.dbt_authoring._index
                dialect = ide.session.dialect
                target_settings = ide.session.dbt_target_settings(home)

                def compute(manager: DiffStateManager) -> LineageImpactReport | None:
                    dbt_ext = get_dbt_extension()
                    if dbt_ext is None:
                        return None
                    manager.refresh(drafts=drafts)
                    report = dbt_ext.lineage_diff_module().analyze_lineage_diff(
                        manager,
                        index=index,
                        graph=graph,
                        drafts=drafts,
                        dialect=dialect,
                        target_settings=target_settings,
                    )
                    if (
                        manager.mode == DiffMode.GIT_DIFF
                        and not report.file_diffs
                        and not report.node_impacts
                        and not report.deleted_nodes
                    ):
                        return None
                    return report

                try:
                    report = await asyncio.to_thread(compute, mgr)
                except (ShadowGitError, DbtError):
                    continue
                if (
                    not ide.is_mounted
                    or ide._closing
                    or ide._dbt_home != home
                    or impact_epoch != self._impact_epoch
                    or (report is not None and report.mode != mgr.mode)
                ):
                    continue
                if mgr.mode != expected_mode:
                    # Refresh can retire the last deleted AI edit. Recompute
                    # against the new mode before repainting badges and editor.
                    self._impact_pending = True
                    continue
                self.impact_report = report
                ide.lineage.set_impact_report(report)
                self._notify_badges()
                if path := self.current_path():
                    if mgr.mode != DiffMode.GIT_DIFF or (
                        self._draft_timer is None and not self._draft_pending and not self._draft_busy
                    ):
                        self._apply_editor_overlay(mgr, path)
        finally:
            self._impact_busy = False

    def _protect_drafts(self, home: str, paths: frozenset[str], *, ai: bool) -> None:
        """A confirmed disk revert is not consent to overwrite a newer unsaved Page."""
        for _, link, draft in self.ide._dbt_page_drafts(home, all_sources=True):
            path = link["path"]
            if path not in paths or not draft.dirty:
                continue
            # An AI deletion opens a blank placeholder, not an authored empty file.
            if ai and not link["revision"] and not draft.authored and not draft.edited_preview:
                manager = self.cached_manager()
                if manager and (deleted := manager.file_diff(path)) and deleted.status == "deleted":
                    continue
            # TextArea can normalize CRLF at load time when disk matches authored bytes.
            if not draft.edited_preview:
                proj = open_project_files(home, require_project=True)
                assert proj is not None
                disk = proj.read(path, missing=True)
                if disk.revision and disk.text.replace("\r\n", "\n") == draft.authored.replace("\r\n", "\n"):
                    continue
            raise DbtError(f"{path} has an unsaved draft. Resolve it before reverting. Nothing was reverted.")

    def _verify_git_revert(self, mgr: DiffStateManager, path: str, reviewed: FileDiff | None, idx: int) -> None:
        # A draft preview may use difflib. Git's real patch must target the same
        # lines, not merely the same ordinal after a save or a change to HEAD.
        live = mgr.shadow.diff_working_tree(path, base_commit=mgr.effective_base_commit())
        if reviewed and len(live) == 1 and live[0].status == reviewed.status:
            if reviewed.status in {"added", "deleted"} and live[0] == reviewed:
                return
            if reviewed.status == "modified" and idx < min(len(live[0].hunks), len(reviewed.hunks)):
                before, after = reviewed.hunks[idx], live[0].hunks[idx]
                # Git may mark all CRLF lines as replaced while the draft diff
                # normalizes line endings. Require identical old AND new slices.
                def slices(hunk: DiffHunk):
                    return (hunk.old_start, hunk.new_start,
                            [(line.text, line.no_newline) for line in hunk.lines if line.kind != "added"],
                            [(line.text, line.no_newline) for line in hunk.lines if line.kind != "removed"])

                if before == after or slices(before) == slices(after):
                    return
        raise DbtError("The Git comparison changed. Refresh before reverting this edit.")

    def _reload_paths_into_editor(self, home: str, paths: tuple[str, ...]) -> None:
        if not paths:
            return
        ide = self.ide
        project = open_project_files(home, require_project=True)
        assert project is not None
        target_set = set(paths)
        pages = list(ide.session.workspace["pages"])
        updated_pages = False
        for i, page in enumerate(pages):
            link = page.get("dbt_file")
            if not link or link.get("project_dir") != home or link.get("path") not in target_set:
                continue
            rel = link["path"]
            disk_file = project.read(rel, missing=True)
            new_text = disk_file.text if disk_file.revision else ""
            pages[i] = {**page, "dbt_file": {**link, "revision": disk_file.revision}, "document": new_text}
            updated_pages = True
            if page["id"] == ide._document_identity:
                ide._dbt_file = pages[i]["dbt_file"]
                ide.editor.set_diff_lock("")
                ide._replace_dbt_draft(ide.editor, new_text, keep_cursor=True)
                ide._remember_dbt_load(new_text)
        if updated_pages:
            ide._capture_workspace()
            ide.save_workspace(pages=pages, **ide._workspace_snapshot)
            ide.dbt_authoring.invalidate()
            ide.git_badge.request_status()

    def _stage_paths(self, home: str, paths: tuple[str, ...]) -> str:
        """Stage kept AI-edited paths in Git immediately without leaving AI Review blocked."""
        if not paths:
            return ""
        from datapug.git import git_stage_path, git_status

        try:
            status = git_status(home)
            if status is None:
                return ""
            base_dir = status.home or status.root
            staged = 0
            for rel in paths:
                repo_path = (base_dir / rel).relative_to(status.root).as_posix()
                if not any(c.path == repo_path and c.unstaged and not c.conflict for c in status.changes):
                    continue
                result = git_stage_path(home, status, repo_path, project_only=True)
                if not result.ok:
                    return f" ({result.message})"
                staged += 1
                status = git_status(home) or status
        except DbtError as exc:
            return f" (staging failed: {exc})"
        self.ide.git_badge.request_status()
        return f" · staged {staged} file{'s' if staged != 1 else ''} in Git" if staged else ""

    def handle_bar_action(self, action: str | _ReviewAction, *, reviewed: FileDiff | None = None,
                          entry: EntryKey | None = None, confirmation: RevertConfirmation | None = None,
                          revert_confirmed: bool = False) -> None:
        mgr = self.active_manager()
        home = self.ide._dbt_home
        path = reviewed.path if reviewed else self.current_path()
        if mgr is None or not home:
            return
        request = action
        if isinstance(action, _ReviewAction):
            bar = self.ide.screen_stack[0].query_one(UnifiedDiffBar)
            if (not bar.display or self.ide.editor.pending_patch is not None
                    or (confirmation is None and (self.ide._modal_open() or not bar.is_on_screen
                                                   or bar.comparison is None
                                                   or not action.matches(bar.comparison)))
                    or not action.matches(self._comparison(mgr, path))):
                self.ide._set_status("Review changed. Check the current comparison before continuing.")
                return
            action = action.name
            if action in {"accept-all", "accept-stage-all", "revert-all"}:
                bar.close_group()
        if reviewed is None and self.ide.editor.pending_patch is not None:
            return
        fdiff = mgr.file_diff(path) if path else None
        idx = self._active_hunk_index(mgr, path, fdiff) if path else 0
        try:
            if action in {"prev-hunk", "next-hunk"} and fdiff and fdiff.hunks:
                delta = -1 if action == "prev-hunk" else 1
                idx = (idx + delta) % len(fdiff.hunks)
                self._active_hunks[(str(mgr.workspace), path)] = idx
                row = max(0, (fdiff.hunks[idx].new_start or 1) - 1)
                self.ide.editor.move_cursor((min(row, max(0, self.ide.editor.document.line_count - 1)), 0))
                self._apply_editor_overlay(mgr, path)
                return
            if action in {"accept-all", "accept-stage-all", "revert-all", "accept-hunk", "accept-stage", "revert-hunk", "follow-up"}:
                bulk = action in {"accept-all", "accept-stage-all", "revert-all"}
                if mgr.mode != DiffMode.AI_REVIEW or (not bulk and not fdiff):
                    return
                paths = mgr.locked_ai_paths() if bulk else frozenset((path,))
                if bulk and paths != frozenset(mgr.shadow.tracked_ai_paths()):
                    raise ShadowGitError("The files under review changed. Review the current scope first.")
                if action in {"revert-hunk", "revert-all"}:
                    self._protect_drafts(home, paths, ai=True)
                    if isinstance(request, _ReviewAction) and not revert_confirmed and confirmation is None:
                        live = mgr.shadow.diff_ai_review(None if bulk else path)
                        # External edits already require an explicit revision-bound
                        # confirmation below. Don't prompt twice for the same risk.
                        if not any(item.externally_modified for item in live):
                            def approved(ok: bool | None) -> None:
                                if (ok and not self.ide._closing and home == self.ide._dbt_home
                                        and mgr is self.active_manager() and self.current_path() == path):
                                    self.handle_bar_action(request, revert_confirmed=True)

                            self.ide.push_screen(RevertReviewScreen(request), approved)
                            return
                else:
                    live = mgr.shadow.diff_ai_review(None if bulk else path)
                    expected = mgr.all_diffs() if bulk else {path: fdiff}
                    if {item.path: item for item in live} != expected:
                        raise ShadowGitError("The file changed on disk. Review the updated comparison first.")
            if action == "accept-hunk" and path:
                tr = mgr.accept_hunk(path, idx)
                self._git_diff_dismissed.discard(str(mgr.workspace))
                self.ide._set_status(tr.message.replace("Accepted", "Kept").replace("AI hunk", "AI edit"))
            elif action == "accept-stage" and path:
                tr = mgr.accept_file(path)
                self._git_diff_dismissed.discard(str(mgr.workspace))
                staged_note = self._stage_paths(home, (path,))
                self.ide._set_status(f"{tr.message.replace('Accepted', 'Kept')}{staged_note}")
            elif action == "accept-file" and reviewed is not None:
                if (mgr.mode != DiffMode.AI_REVIEW or fdiff != reviewed
                        or (entry is None and mgr.shadow.diff_ai_review(path) != [reviewed])):
                    raise ShadowGitError("AI review changed on disk. Refresh before accepting this file.")
                tr = mgr.accept_file(path, reviewed=reviewed, entry=entry)
                self._git_diff_dismissed.discard(str(mgr.workspace))
                self.ide.lineage.close_diff_popup()
                self.ide.lineage.close_show()
                self.ide._set_status(tr.message)
            elif action == "accept-all":
                tr = mgr.accept_all()
                self._git_diff_dismissed.discard(str(mgr.workspace))
                self.ide._set_status(tr.message.replace("Accepted", "Kept"))
            elif action == "accept-stage-all":
                locked_paths = tuple(sorted(mgr.locked_ai_paths()))
                tr = mgr.accept_all()
                self._git_diff_dismissed.discard(str(mgr.workspace))
                staged_note = self._stage_paths(home, locked_paths)
                self.ide._set_status(f"{tr.message.replace('Accepted', 'Kept')}{staged_note}")
            elif action == "revert-hunk" and path:
                tr = mgr.revert_hunk(path, idx, confirmation=confirmation)
                self._reload_paths_into_editor(home, tr.reloaded_paths)
                self.ide._set_status(tr.message.replace("AI hunk", "AI edit"))
            elif action == "revert-all":
                tr = mgr.revert_all(confirmation=confirmation)
                self._reload_paths_into_editor(home, tr.reloaded_paths)
                self.ide._set_status(tr.message)
            elif action == "stage-file" and path:
                if mgr.mode != DiffMode.GIT_DIFF or not mgr.is_real_git:
                    return
                staged_note = self._stage_paths(home, (path,))
                self.ide._set_status(
                    f"Staged {path} in Git." if staged_note.startswith(" · staged")
                    else staged_note.strip(" ()") or f"{path} is already staged in Git."
                )
            elif action == "revert-git-hunk" and path:
                self.ide._flush_workspace()
                self._protect_drafts(home, frozenset((path,)), ai=False)
                displayed = request.comparison.file if isinstance(request, _ReviewAction) else fdiff
                self._verify_git_revert(mgr, path, displayed, idx)
                tr = mgr.revert_git_hunk(path, idx)
                self._reload_paths_into_editor(home, tr.reloaded_paths)
                self.ide._set_status(tr.message)
            elif action == "reset-baseline" and not mgr.is_real_git:
                self.ide._flush_workspace()
                mgr.shadow.ensure_work_base(force=True)
                self.invalidate_head_cache(home)
                self.ide._set_status("Shadow baseline updated to current working tree (no .git created).")
            elif action == "init-git":
                self.open_init_git(home)
                return
            elif action == "follow-up" and path:
                fu = mgr.follow_up_context(path, idx)
                self.ide.ai_panel.start_follow_up(fu.formatted_prompt)
                self.ide._set_status(f"Follow up loaded for {path} (edit {fu.hunk_index + 1}) — baseline stays fixed.")
                return
            elif action == "switch-refs":
                self.open_branch_compare()
                return
            elif action == "open-selector":
                self.open_dbt_build_selector()
                return
            elif action == "exit-compare":
                mgr.exit_branch_compare()
                self.impact_report = None
                self.ide.lineage.set_impact_report(None)
                self.ide._set_status("Exited Branch Compare — returned to local workspace.")
        except ExternalEditConflict as exc:
            plan = exc.confirmation

            def confirmed(ok: bool | None) -> None:
                if self.ide._closing or home != self.ide._dbt_home or mgr is not self.active_manager():
                    return
                if ok and mgr.mode == DiffMode.AI_REVIEW and self.current_path() == path:
                    self.handle_bar_action(request, confirmation=plan)
                else:
                    self.sync_editor(check_external=True)

            self.ide.push_screen(RevertConflictScreen(plan), confirmed)
            return
        except (ShadowGitError, DbtError) as exc:
            if mgr.mode == DiffMode.AI_REVIEW:
                self.sync_editor(check_external=True)
            self.ide._set_status(str(exc))
            return
        self._cancel_draft_timer()
        self._last_synced_draft = None
        self.refresh_lineage_impact(refresh_diffs=(action == "reset-baseline"))
        self.sync_editor()
        self._notify_badges()

    def refresh_lineage_impact(self, *, refresh_diffs: bool = True) -> LineageImpactReport | None:
        self._cancel_impact_timer()
        self._impact_pending = False
        self._impact_epoch += 1
        mgr = self.active_manager()
        home = self.ide._dbt_home
        if mgr is None or not home:
            self.impact_report = None
            self.ide.lineage.set_impact_report(None)
            return None
        if mgr.mode == DiffMode.GIT_DIFF and not self._git_diff_active(mgr):
            self.impact_report = None
            self.ide.lineage.set_impact_report(None)
            return None
        drafts = self._live_drafts(home)
        graph = self.ide.lineage.graph
        index = graph.index if graph is not None else self.ide.dbt_authoring._index
        target_settings = self.ide.session.dbt_target_settings(home)
        dbt_ext = get_dbt_extension()
        if dbt_ext is None:
            self.impact_report = None
            return None
        try:
            if refresh_diffs or (mgr.mode == DiffMode.GIT_DIFF and drafts):
                mgr.refresh(drafts=drafts)
            report = dbt_ext.lineage_diff_module().analyze_lineage_diff(
                mgr,
                index=index,
                graph=graph,
                drafts=drafts,
                dialect=self.ide.session.dialect,
                target_settings=target_settings,
            )
        except (ShadowGitError, DbtError):
            return None
        if (
            mgr.mode == DiffMode.GIT_DIFF
            and not report.file_diffs
            and not report.node_impacts
            and not report.deleted_nodes
        ):
            self.impact_report = None
            self.ide.lineage.set_impact_report(None)
            self._notify_badges()
            return None
        self.impact_report = report
        self.ide.lineage.set_impact_report(report)
        self._notify_badges()
        return report

    def _finish_git_init(self, key: str, result: GitInitResult) -> None:
        old_mgr = self._managers.pop(key, None)
        if old_mgr is not None:
            try:
                old_mgr.cleanup()
            except Exception:
                pass
        self._git_missing_error = ""
        self._notified_non_git.discard(key)
        self._git_diff_dismissed.discard(key)
        self._cancel_draft_timer()
        self.invalidate_head_cache(key)
        self.manager_for(key)
        self.ide.git_badge.request_status()
        self.sync_editor()
        self.refresh_lineage_impact()
        self._refresh_problems()
        parts = [f"Initialized Git on '{result.branch}'"]
        if result.initial_commit:
            parts.append("with initial commit")
        if result.created_gitignore:
            parts.append("and dbt .gitignore")
        summary = " ".join(parts) + " — full Git Diff, Git status & Branch Compare ready."
        if result.used_fallback_author:
            summary += " (Configure git user.name/email for future commits.)"
        self.ide._set_status(summary)
        self.ide.notify(summary, title="Git Initialized", severity="information", timeout=7)

    def initialize_git_from_toast(self, token: str) -> None:
        """Validate that a toast's Initialize Git link still matches the active workspace."""
        if not token:
            self.ide._set_status("That Git initialization link is no longer active.")
            return
        entry = self._init_git_tokens.pop(token, None)
        if entry is None:
            self.ide._set_status("That Git initialization link is no longer active.")
            return
        expected_workspace, expected_home = entry
        active_project = str(self.ide.session.dbt_project_dir or "").strip()
        active_home = str(self.ide._dbt_home or active_project).strip()
        if (
            not self.ide.session.dbt_enabled
            or self.ide._workspace_key != expected_workspace
            or not active_project
            or str(Path(active_project).expanduser().resolve()) != expected_home
            or str(Path(active_home).expanduser().resolve()) != expected_home
        ):
            self.ide._set_status("The dbt workspace changed; open the target project to initialize Git.")
            return
        self.initialize_git_now(expected_home)

    def initialize_git_now(self, home: str | Path | None = None) -> None:
        """Run ``git init`` with the static robust ``.gitignore`` and initial commit on explicit link click."""
        target = str(home or self.ide._dbt_home or self.ide.session.dbt_project_dir or "").strip()
        if not target:
            self.ide._set_status("Open a dbt project workspace to initialize Git.")
            return
        if not self.ide.is_mounted or self.ide._closing or self.ide._modal_open():
            return
        key = str(Path(target).expanduser().resolve())
        if key in self._init_git_busy:
            return
        existing = self._managers.get(key)
        if self._has_pending_ai_review(existing):
            self.ide._set_status("Accept or Revert pending AI Review changes before initializing Git.")
            return
        if existing is not None and existing.is_real_git:
            self._refresh_problems()
            self.ide._set_status("This project is already a Git repository.")
            return

        self._set_git_init_busy(key, True)
        self.ide._set_status("Initializing Git repository with .gitignore and initial commit…")

        async def run_init() -> None:
            try:
                result = await asyncio.to_thread(
                    initialize_git_repository,
                    target,
                    initial_branch="main",
                    create_initial_commit=True,
                    create_gitignore=True,
                )
                if self.ide.is_mounted and not self.ide._closing:
                    self._finish_git_init(key, result)
            except (ShadowGitError, DbtError, OSError) as exc:
                msg = str(exc) or "Could not initialize Git repository."
                if self.ide.is_mounted and not self.ide._closing:
                    self.ide._set_status(msg)
                    self.ide.notify(msg, title="Git Initialization Failed", severity="error", timeout=8)
                return
            finally:
                self._set_git_init_busy(key, False)

        self.ide.run_worker(run_init(), exit_on_error=False)

    def open_init_git(self, home: str | Path | None = None, *, reason: str = "") -> None:
        """Open the opt-in Initialize Git dialog for the active dbt project."""
        target = str(home or self.ide._dbt_home or self.ide.session.dbt_project_dir or "").strip()
        if not target:
            self.ide._set_status("Open a dbt project workspace to initialize Git.")
            return
        key = str(Path(target).expanduser().resolve())
        if key in self._init_git_busy:
            self.ide._set_status("Git initialization is already in progress for this project.")
            return
        existing = self._managers.get(key)
        if self._has_pending_ai_review(existing):
            self.ide._set_status("Accept or Revert pending AI Review changes before initializing Git.")
            return
        if existing is not None and existing.is_real_git:
            self._refresh_problems()
            self.ide._set_status("This project is already a Git repository.")
            return

        def completed(result: GitInitResult | None) -> None:
            try:
                if result is not None:
                    self._finish_git_init(key, result)
            finally:
                self._set_git_init_busy(key, False)

        self.ide.push_screen(InitGitScreen(target, reason=reason), completed)

    def open_branch_compare(self) -> None:
        mgr = self.active_manager()
        if mgr is None:
            msg = (
                "Git is not installed or not on PATH — install Git to enable diffs and Branch Compare."
                if self._git_missing_error
                else "Open a dbt project workspace to compare branches or diffs."
            )
            self.ide._set_status(msg)
            if self._git_missing_error:
                self.ide.notify(msg, title="Git Not Found", severity="warning", timeout=8)
            return
        if not mgr.is_real_git:
            msg = (
                "No Git repository found — initialize Git to enable Branch Compare, "
                "or keep using Shadow Diff."
            )
            self.ide._set_status(msg)
            self.open_init_git(
                mgr.workspace,
                reason="No Git repository found — Branch / PR Compare requires Git.",
            )
            return
        refs = mgr.shadow.list_refs()
        default_base = (
            mgr.comparison.base_ref
            if mgr.comparison
            else (mgr.base_ref if mgr.base_ref != "HEAD" else mgr.shadow.default_branch())
        )
        default_target = mgr.comparison.target_ref if mgr.comparison else "HEAD"
        three_dot = mgr.comparison.three_dot if mgr.comparison else mgr.base_three_dot
        dirty_count = len(mgr.shadow.diff_working_tree_with_drafts(self._live_drafts(self.ide._dbt_home)))

        def chosen(result: tuple[str, str, bool] | tuple[str, str, str, bool] | str | None) -> None:
            if result is None:
                return
            if result == "clear":
                mgr.exit_branch_compare()
                self._git_diff_dismissed.add(str(mgr.workspace))
                self._cancel_draft_timer()
                self._last_synced_draft = None
                self.impact_report = None
                self.ide.lineage.set_impact_report(None)
                self.sync_editor()
                self._notify_badges()
                self.ide._set_status("Diff overlay cleared.")
                return
            if result == "local":
                mgr.reset_working_baseline()
                mgr.exit_branch_compare()
                self.invalidate_head_cache(str(mgr.workspace))
                self._git_diff_dismissed.discard(str(mgr.workspace))
                self._cancel_draft_timer()
                self._last_synced_draft = None
                report = self.refresh_lineage_impact()
                self.sync_editor()
                self._notify_badges()
                summary = report.summary_text() if report else "No changes"
                self.ide._set_status(f"Local Git Diff active (HEAD → working tree) · {summary}")
                return
            if isinstance(result, tuple) and len(result) == 4 and result[0] == "baseline":
                _, base_ref, _, use_three_dot = result
                try:
                    label = mgr.set_working_baseline(
                        base_ref,
                        three_dot=use_three_dot,
                        drafts=self._live_drafts(self.ide._dbt_home),
                    )
                except ShadowGitError as exc:
                    self.ide._set_status(str(exc))
                    return
                self.invalidate_head_cache(str(mgr.workspace))
                self._git_diff_dismissed.discard(str(mgr.workspace))
                self._cancel_draft_timer()
                self._last_synced_draft = None
                report = self.refresh_lineage_impact()
                self.sync_editor()
                self._notify_badges()
                summary = report.summary_text() if report else "No changes"
                self.ide._set_status(f"Diff baseline set to {label} · {summary}")
                return
            if not isinstance(result, tuple) or len(result) != 3:
                return
            base_ref, target_ref, use_three_dot = result
            try:
                comp = mgr.enter_branch_compare(base_ref, target_ref, three_dot=use_three_dot)
            except ShadowGitError as exc:
                self.ide._set_status(str(exc))
                return
            self._cancel_draft_timer()
            self._last_synced_draft = None
            report = self.refresh_lineage_impact()
            self.sync_editor()
            self._notify_badges()
            summary = report.summary_text() if report else f"{len(comp.files)} changed files"
            self.ide._set_status(f"Branch Compare {comp.label} (read-only) · {summary}")

        self.ide.push_screen(
            BranchCompareScreen(
                refs,
                default_base=default_base,
                default_target=default_target,
                three_dot=three_dot,
                dirty_count=dirty_count,
                active_baseline=mgr.base_ref,
            ),
            chosen,
        )

    def open_dbt_build_selector(self, *, review: ReviewSelection | None = None) -> None:
        dbt_ext = get_dbt_extension()
        if dbt_ext is None:
            self.ide._set_status("dbt build selection requires the datapug-dbt extension.")
            return
        sel_mod = dbt_ext.dbt_selector_module()
        lin_mod = dbt_ext.lineage_diff_module()
        lineage = self.ide.lineage
        if lineage.visible and not lineage.project_action_allowed():
            return
        mgr = self.active_manager()
        home = self.ide._dbt_home
        if mgr is None or not home:
            self.ide._set_status("Open a dbt project to generate a dbt build selector.")
            return
        drafts = self._live_drafts(home)
        graph = self.ide.lineage.graph
        index = graph.index if graph is not None else self.ide.dbt_authoring._index
        target_settings = self.ide.session.dbt_target_settings(home)
        try:
            if review is None:
                mgr.refresh(drafts=drafts)
            report = lin_mod.analyze_lineage_diff(
                mgr,
                index=index,
                graph=graph,
                drafts=drafts,
                dialect=self.ide.session.dialect,
                target_settings=target_settings,
                review=review,
            )
        except (ShadowGitError, DbtError, OSError) as exc:
            self.ide._set_status(str(exc))
            return

        preview_reason = ""
        if review and review.proposals:
            preview_reason = "Preview only. Apply pending proposals before running dbt on these files."
        elif review and drafts.keys() & review.files.keys():
            preview_reason = "Preview only. Save pending drafts before running dbt on these files."

        def run_selected(plan: DbtBuildPlan | None) -> None:
            if plan is None or plan.empty:
                return
            if home != self.ide._dbt_home or home != self.ide.session.dbt_project_dir:
                self.ide._set_status("Open the configured dbt project and review the build selection again.")
                return
            if not self.ide._dbt_action_allowed("Run diff-driven dbt build"):
                return
            settings = self.ide.session.dbt_target_settings(home)
            runtime = self.ide.session.dbt_runtime_path
            self.ide._launch_dbt(
                lambda values: dbt_ext.prepare_dbt_run(
                    home, "", "", settings, "build",
                    select=plan.select_arg,
                    defer=plan.defer,
                    state_path=plan.state_path,
                    runtime_path=runtime,
                    vars_override=values,
                ),
                label=f"Build ({len(plan.selectors)} selectors)",
            )

        self.ide.push_screen(
            DbtBuildSelectorScreen(
                mgr,
                report,
                index=index,
                can_run=self.ide.session.dbt_enabled,
                scope=sel_mod.SelectorScope.CHANGED_ONLY if review else sel_mod.SelectorScope.DOWNSTREAM,
                preview_reason=preview_reason,
                target_settings=target_settings,
            ),
            run_selected,
        )

    def cleanup(self) -> None:
        if self._draft_timer is not None:
            self._draft_timer.stop()
            self._draft_timer = None
        if self._impact_timer is not None:
            self._impact_timer.stop()
            self._impact_timer = None
        for mgr in self._managers.values():
            try:
                mgr.cleanup()
            except Exception:
                pass

    def reconcile_external(
        self,
        home: str | Path | None = None,
        *,
        check_repo_kind: bool = False,
        repo_root: Path | None = None,
    ) -> tuple[bool, int]:
        """Reconcile cached DiffStateManagers after external Git, shell, or cross-file changes.

        Returns ``(repo_kind_changed, externally_modified_ai_count)``.
        """
        ide = self.ide
        if not ide.is_mounted or ide._closing or not ide._workspace_ready:
            return False, 0
        target_keys: list[str] = []
        if home:
            key = str(Path(home).expanduser().resolve())
            if key in self._managers:
                target_keys.append(key)
        if repo_root is not None:
            resolved_repo = repo_root.expanduser().resolve()
            for key in list(self._managers):
                try:
                    if Path(key).is_relative_to(resolved_repo) and key not in target_keys:
                        target_keys.append(key)
                except OSError:
                    continue
        if not target_keys and ide._dbt_home:
            key = str(Path(ide._dbt_home).expanduser().resolve())
            if key in self._managers:
                target_keys.append(key)

        repo_kind_changed = False
        ai_flagged = 0
        for key in target_keys:
            mgr = self._managers.get(key)
            if mgr is None:
                continue
            self.invalidate_head_cache(key)
            try:
                delta = mgr.reconcile_external_change(drafts=self._live_drafts(key))
            except (ShadowGitError, OSError):
                continue
            if delta.repo_kind_changed:
                repo_kind_changed = True
                self._notified_non_git.discard(key)
            ai_flagged += len(delta.externally_modified_ai_paths)

        self._cancel_draft_timer()
        self._last_synced_draft = None
        self.invalidate_head_cache(str(home) if home is not None else None)
        self.sync_editor(check_external=True)
        self.schedule_draft_refresh(immediate=True)
        self.request_lineage_impact(immediate=True)
        self._notify_badges()
        return repo_kind_changed, ai_flagged
