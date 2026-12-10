"""Unified three-mode diff state machine (AI_REVIEW, GIT_DIFF, BRANCH_COMPARE).

Coordinates the strict two-phase AI edit lifecycle (locked AI_REVIEW -> immediate
unlocked GIT_DIFF on Accept) and isolated read-only BRANCH_COMPARE without
overlapping diff layers.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from functools import wraps
from pathlib import Path
from threading import RLock
from typing import Any, Callable, TypeVar, cast

from datapug.dbt_git import InlineChanges
from datapug.shadow_git import (
    DiffHunk,
    FileDiff,
    OrphanedReview,
    RefComparison,
    ShadowGit,
    ShadowGitError,
    _normalize_rel_path,
    build_text_file_diff,
)


class DiffMode(str, Enum):
    AI_REVIEW = "AI_REVIEW"
    GIT_DIFF = "GIT_DIFF"
    BRANCH_COMPARE = "BRANCH_COMPARE"


@dataclass(frozen=True, slots=True)
class HunkFollowUp:
    path: str
    hunk_index: int
    header: str
    removed_lines: tuple[str, ...]
    added_lines: tuple[str, ...]
    original_prompt: str
    formatted_prompt: str


@dataclass(frozen=True, slots=True)
class DiffTransition:
    mode: DiffMode
    path: str
    unlocked: bool
    transitioned_to_git_diff: bool
    file_diff: FileDiff | None
    reloaded_paths: tuple[str, ...] = ()
    message: str = ""


def file_diff_to_inline_changes(file_diff: FileDiff | None) -> InlineChanges | None:
    """Project a FileDiff onto QueryTextArea's native inline red/green diff overlay."""
    if file_diff is None or file_diff.binary or not file_diff.hunks:
        return None
    added: set[int] = set()
    removed: dict[int, tuple[str, ...]] = {}
    for hunk in file_diff.hunks:
        pending_removed: list[str] = []
        # Default insertion anchor for pure deletions at the top of a hunk.
        next_new_row = max(0, (hunk.new_start - 1) if hunk.new_start > 0 else 0)
        for line in hunk.lines:
            if line.kind == "removed":
                pending_removed.append(line.text)
            elif line.kind == "added":
                assert line.new_lineno is not None
                row = line.new_lineno - 1
                if pending_removed:
                    removed[row] = removed.get(row, ()) + tuple(pending_removed)
                    pending_removed.clear()
                added.add(row)
                next_new_row = row + 1
            else:
                assert line.new_lineno is not None
                row = line.new_lineno - 1
                if pending_removed:
                    removed[row] = removed.get(row, ()) + tuple(pending_removed)
                    pending_removed.clear()
                next_new_row = row + 1
        if pending_removed:
            removed[next_new_row] = removed.get(next_new_row, ()) + tuple(pending_removed)
    if not added and not removed:
        return None
    return InlineChanges(frozenset(added), removed)


_F = TypeVar("_F", bound=Callable[..., Any])


def _locked(fn: _F) -> _F:
    @wraps(fn)
    def wrapper(self: DiffStateManager, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return fn(self, *args, **kwargs)
    return cast(_F, wrapper)


class DiffStateManager:
    """Single source of truth for active diff mode, locks, hunks, and transitions."""

    def __init__(self, workspace: str | Path, *, cache_dir: str | Path | None = None) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.shadow = ShadowGit(self.workspace, cache_dir=cache_dir)
        self._lock = RLock()
        self.mode: DiffMode = DiffMode.GIT_DIFF
        self.comparison: RefComparison | None = None
        self._diffs: dict[str, FileDiff] = {}
        self._external_warnings: dict[str, str] = {}
        self._orphaned: OrphanedReview | None = None

    @property
    def is_real_git(self) -> bool:
        return self.shadow.is_real_git

    @property
    def external_warnings(self) -> dict[str, str]:
        with self._lock:
            return dict(self._external_warnings)

    @_locked
    def locked_ai_paths(self) -> frozenset[str]:
        if self.mode != DiffMode.AI_REVIEW and not self.shadow.has_active_ai_review():
            return frozenset()
        if self.mode == DiffMode.AI_REVIEW:
            return frozenset(self._diffs.keys())
        return frozenset(d.path for d in self.shadow.diff_ai_review())

    @_locked
    def is_locked(self, path: str) -> bool:
        if self.mode == DiffMode.BRANCH_COMPARE:
            return True
        if not path:
            return False
        try:
            norm = _normalize_rel_path(path)
        except ShadowGitError:
            return False
        return norm in self.locked_ai_paths()

    def is_editable(self, path: str) -> bool:
        return not self.is_locked(path)

    @_locked
    def lock_reason(self, path: str) -> str:
        if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
            return (
                f"Read-only Branch Compare ({self.comparison.label}) — "
                "switch back to Local mode before editing."
            )
        if self.is_locked(path):
            return (
                "File locked in AI Review — Accept or Revert pending AI changes "
                "(or send Follow Up) before editing."
            )
        return ""

    @_locked
    def mode_badge(self) -> str:
        if self.mode == DiffMode.AI_REVIEW:
            count = len(self._diffs)
            return f"AI REVIEW · refs/ide/ai-base → working tree · {count} file{'s' if count != 1 else ''} locked"
        if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
            return f"BRANCH COMPARE · {self.comparison.label} · Read-only"
        if self.shadow.is_real_git:
            return "GIT DIFF · HEAD → working tree"
        return "SHADOW DIFF (no .git) · baseline → working tree"

    @_locked
    def baseline_label(self) -> tuple[str, str]:
        if self.mode == DiffMode.AI_REVIEW:
            return "refs/ide/ai-base", "working tree"
        if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
            return self.comparison.base_ref, self.comparison.target_ref
        return ("HEAD" if self.shadow.is_real_git else "shadow-base"), "working tree"

    def begin_ai_turn(
        self,
        paths: list[str] | tuple[str, ...],
        *,
        prompt: str = "",
        turn_id: str = "",
    ) -> str:
        """Snapshot pre-AI state for target paths into ``refs/ide/ai-base``."""
        return self.shadow.snapshot_before_ai(paths, prompt=prompt, turn_id=turn_id)

    @_locked
    def finish_ai_turn(self, written_paths: list[str] | tuple[str, ...]) -> dict[str, FileDiff]:
        """Record post-AI disk fingerprints and enter ``AI_REVIEW``."""
        self.shadow.record_after_ai(written_paths)
        self.comparison = None
        self.mode = DiffMode.AI_REVIEW
        diffs = self.refresh()
        if not diffs:
            # AI produced a no-op write: clean up shadow baseline and drop to GIT_DIFF.
            self.shadow.accept_all()
            self.mode = DiffMode.GIT_DIFF
            return self.refresh()
        return diffs

    @_locked
    def refresh(self, *, drafts: dict[str, str] | None = None) -> dict[str, FileDiff]:
        """Recompute diffs for the active mode (detecting external edits in AI_REVIEW)."""
        self._external_warnings.clear()
        if self.mode == DiffMode.AI_REVIEW:
            items = self.shadow.diff_ai_review()
            self._diffs = {item.path: item for item in items}
            for item in items:
                if item.externally_modified:
                    self._external_warnings[item.path] = (
                        f"{item.path} was modified externally during AI Review. "
                        "Diffs have been refreshed against refs/ide/ai-base."
                    )
            if not self._diffs and not self.shadow.has_active_ai_review():
                self.mode = DiffMode.GIT_DIFF
                return self.refresh(drafts=drafts)
            return dict(self._diffs)
        if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
            self._diffs = {item.path: item for item in self.comparison.files}
            return dict(self._diffs)
        items = self.shadow.diff_working_tree_with_drafts(drafts=drafts)
        self._diffs = {item.path: item for item in items}
        return dict(self._diffs)

    @_locked
    def update_live_draft(self, path: str, live_text: str, head_text: str | None) -> FileDiff | None:
        """Fast in-memory update of one file's GIT_DIFF against cached HEAD / shadow baseline text."""
        if self.mode != DiffMode.GIT_DIFF:
            return self.file_diff(path)
        norm = _normalize_rel_path(path)
        repo_rel = self.shadow._to_repo_path(norm)
        fdiff = build_text_file_diff(norm, head_text, live_text, repo_path=repo_rel)
        if fdiff is None:
            self._diffs.pop(norm, None)
        else:
            self._diffs[norm] = fdiff
        return fdiff

    @_locked
    def check_external_edits(self) -> dict[str, FileDiff]:
        """Re-check mtime/sha256 on locked AI_REVIEW files and re-diff if altered."""
        if self.mode != DiffMode.AI_REVIEW:
            return {}
        self.refresh()
        return {path: diff for path, diff in self._diffs.items() if diff.externally_modified}

    @_locked
    def all_diffs(self) -> dict[str, FileDiff]:
        return dict(self._diffs)

    @_locked
    def file_diff(self, path: str) -> FileDiff | None:
        if not path:
            return None
        try:
            norm = _normalize_rel_path(path)
        except ShadowGitError:
            return None
        return self._diffs.get(norm)

    @_locked
    def accept_hunk(self, path: str, hunk_index: int) -> DiffTransition:
        if self.mode != DiffMode.AI_REVIEW:
            raise ShadowGitError("Accept Hunk is only available during AI Review.")
        norm = _normalize_rel_path(path)
        file_unlocked = self.shadow.accept_hunk(norm, hunk_index)
        transitioned = not self.shadow.has_active_ai_review()
        if transitioned:
            self.mode = DiffMode.GIT_DIFF
        self.refresh()
        current_diff = self._diffs.get(norm)
        if not file_unlocked and current_diff is None:
            file_unlocked = True
        msg = (
            f"Accepted all AI edits — switched to Git Diff ({norm} unlocked)."
            if transitioned
            else f"Accepted AI hunk in {norm} — file unlocked."
            if file_unlocked
            else f"Accepted AI hunk {hunk_index + 1} in {norm}."
        )
        return DiffTransition(
            mode=self.mode,
            path=norm,
            unlocked=file_unlocked or transitioned,
            transitioned_to_git_diff=transitioned,
            file_diff=current_diff,
            message=msg,
        )

    @_locked
    def accept_file(self, path: str) -> DiffTransition:
        if self.mode != DiffMode.AI_REVIEW:
            raise ShadowGitError("Accept File is only available during AI Review.")
        norm = _normalize_rel_path(path)
        self.shadow.accept_file(norm)
        transitioned = not self.shadow.has_active_ai_review()
        if transitioned:
            self.mode = DiffMode.GIT_DIFF
        self.refresh()
        msg = (
            f"Accepted {norm} — AI Review complete, now showing Git Diff."
            if transitioned
            else f"Accepted {norm} — file unlocked for editing."
        )
        return DiffTransition(
            mode=self.mode,
            path=norm,
            unlocked=True,
            transitioned_to_git_diff=transitioned,
            file_diff=self._diffs.get(norm),
            message=msg,
        )

    @_locked
    def accept_all(self) -> DiffTransition:
        self.shadow.accept_all()
        self.comparison = None
        self.mode = DiffMode.GIT_DIFF
        self.refresh()
        return DiffTransition(
            mode=self.mode,
            path="",
            unlocked=True,
            transitioned_to_git_diff=True,
            file_diff=None,
            message="Accepted all AI edits — unlocked and switched to Git Diff.",
        )

    @_locked
    def revert_hunk(self, path: str, hunk_index: int) -> DiffTransition:
        if self.mode != DiffMode.AI_REVIEW:
            raise ShadowGitError("Revert Hunk is only available during AI Review.")
        norm = _normalize_rel_path(path)
        file_unlocked = self.shadow.revert_hunk(norm, hunk_index)
        transitioned = not self.shadow.has_active_ai_review()
        if transitioned:
            self.mode = DiffMode.GIT_DIFF
        self.refresh()
        msg = (
            f"Reverted AI hunk in {norm} — AI Review complete."
            if transitioned
            else f"Reverted AI hunk in {norm} — file unlocked."
            if file_unlocked
            else f"Reverted AI hunk {hunk_index + 1} in {norm}."
        )
        return DiffTransition(
            mode=self.mode,
            path=norm,
            unlocked=file_unlocked or transitioned,
            transitioned_to_git_diff=transitioned,
            file_diff=self._diffs.get(norm),
            reloaded_paths=(norm,),
            message=msg,
        )

    @_locked
    def revert_file(self, path: str) -> DiffTransition:
        if self.mode != DiffMode.AI_REVIEW:
            raise ShadowGitError("Revert File is only available during AI Review.")
        norm = _normalize_rel_path(path)
        self.shadow.revert_file(norm)
        transitioned = not self.shadow.has_active_ai_review()
        if transitioned:
            self.mode = DiffMode.GIT_DIFF
        self.refresh()
        return DiffTransition(
            mode=self.mode,
            path=norm,
            unlocked=True,
            transitioned_to_git_diff=transitioned,
            file_diff=self._diffs.get(norm),
            reloaded_paths=(norm,),
            message=f"Reverted {norm} to pre-AI baseline.",
        )

    @_locked
    def revert_all(self) -> DiffTransition:
        reverted = self.shadow.revert_all()
        self.comparison = None
        self.mode = DiffMode.GIT_DIFF
        self.refresh()
        return DiffTransition(
            mode=self.mode,
            path="",
            unlocked=True,
            transitioned_to_git_diff=True,
            file_diff=None,
            reloaded_paths=reverted,
            message=f"Reverted all {len(reverted)} AI-modified file{'s' if len(reverted) != 1 else ''}.",
        )

    @_locked
    def revert_git_hunk(self, path: str, hunk_index: int) -> DiffTransition:
        if self.mode != DiffMode.GIT_DIFF:
            raise ShadowGitError("Revert Git Hunk is only available in Git Diff mode.")
        norm = _normalize_rel_path(path)
        self.shadow.revert_git_hunk(norm, hunk_index)
        self.refresh()
        return DiffTransition(
            mode=self.mode,
            path=norm,
            unlocked=True,
            transitioned_to_git_diff=False,
            file_diff=self._diffs.get(norm),
            reloaded_paths=(norm,),
            message=f"Reverted Git hunk {hunk_index + 1} in {norm}.",
        )

    @_locked
    def follow_up_context(self, path: str, hunk_index: int, *, instruction: str = "") -> HunkFollowUp:
        """Build targeted prompt + hunk context for an AI Follow Up turn."""
        norm = _normalize_rel_path(path)
        file_diff = self.file_diff(norm)
        if file_diff is None:
            raise ShadowGitError(f"No pending diff found for {norm}.")
        hunk: DiffHunk | None = (
            file_diff.hunks[hunk_index]
            if 0 <= hunk_index < len(file_diff.hunks)
            else (file_diff.hunks[0] if file_diff.hunks else None)
        )
        removed = tuple(line.text for line in hunk.lines if line.kind == "removed") if hunk else ()
        added = tuple(line.text for line in hunk.lines if line.kind == "added") if hunk else ()
        header = hunk.header if hunk else f"file: {norm} ({file_diff.status})"
        turn = self.shadow.turn_metadata(norm)
        diff_snippet = "\n".join(
            f"{'-' if ln.kind == 'removed' else '+' if ln.kind == 'added' else ' '}{ln.text}"
            for ln in (hunk.lines if hunk else ())
        )
        parts = [f"Follow up on `{norm}` ({header}):"]
        if turn.prompt:
            parts.append(f"Original request: {turn.prompt}")
        if diff_snippet:
            parts.append(f"```diff\n{diff_snippet}\n```")
        if instruction.strip():
            parts.append(instruction.strip())
        else:
            parts.append("Please revise this specific change:")
        return HunkFollowUp(
            path=norm,
            hunk_index=hunk.index if hunk else 0,
            header=header,
            removed_lines=removed,
            added_lines=added,
            original_prompt=turn.prompt,
            formatted_prompt="\n\n".join(parts),
        )

    @_locked
    def enter_branch_compare(
        self,
        base_ref: str,
        target_ref: str = "HEAD",
        *,
        three_dot: bool = True,
    ) -> RefComparison:
        """Enter read-only Branch/PR Compare isolated from local working-tree state."""
        comp = self.shadow.diff_refs(base_ref, target_ref, three_dot=three_dot)
        self.comparison = comp
        self.mode = DiffMode.BRANCH_COMPARE
        self._diffs = {item.path: item for item in comp.files}
        self._external_warnings.clear()
        return comp

    @_locked
    def exit_branch_compare(self) -> DiffMode:
        self.comparison = None
        self.mode = DiffMode.AI_REVIEW if self.shadow.has_active_ai_review() else DiffMode.GIT_DIFF
        self.refresh()
        return self.mode

    @_locked
    def detect_orphaned_review(self) -> OrphanedReview | None:
        self._orphaned = self.shadow.detect_orphaned_review()
        return self._orphaned

    @_locked
    def resume_orphaned_review(self) -> dict[str, FileDiff]:
        self._orphaned = None
        self.comparison = None
        self.mode = DiffMode.AI_REVIEW
        return self.refresh()

    @_locked
    def discard_orphaned_review(self) -> None:
        self._orphaned = None
        self.shadow.accept_all()
        self.mode = DiffMode.GIT_DIFF
        self.refresh()

    def cleanup(self) -> None:
        self.shadow.cleanup_temp_files()
