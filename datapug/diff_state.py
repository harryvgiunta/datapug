"""Unified three-mode diff state machine (AI_REVIEW, GIT_DIFF, BRANCH_COMPARE).

Coordinates the strict two-phase AI edit lifecycle (locked AI_REVIEW -> immediate
unlocked GIT_DIFF on Accept) and isolated read-only BRANCH_COMPARE without
overlapping diff layers.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from threading import RLock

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


class DiffStateManager:
    """Single source of truth for active diff mode, locks, hunks, and transitions."""

    def __init__(self, workspace: str | Path, *, cache_dir: str | Path | None = None) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.shadow = ShadowGit(self.workspace, cache_dir=cache_dir)
        # _lock guards only pure in-memory UI-facing state and is never held across Git/disk I/O.
        # _op_lock serializes mutating ShadowGit transitions; lock order is always _op_lock -> _lock.
        self._lock = RLock()
        self._op_lock = RLock()
        self.mode: DiffMode = DiffMode.GIT_DIFF
        self.comparison: RefComparison | None = None
        self._diffs: dict[str, FileDiff] = {}
        self._external_warnings: dict[str, str] = {}
        self._ai_locked_paths: frozenset[str] = frozenset()
        self._orphaned: OrphanedReview | None = None
        self._epoch: int = 0
        self._refresh_gen: int = 0

    @property
    def is_real_git(self) -> bool:
        return self.shadow.is_real_git

    @property
    def external_warnings(self) -> dict[str, str]:
        with self._lock:
            return dict(self._external_warnings)

    def locked_ai_paths(self) -> frozenset[str]:
        with self._lock:
            if self.mode == DiffMode.AI_REVIEW:
                return frozenset(self._diffs.keys())
            return self._ai_locked_paths

    def is_locked(self, path: str) -> bool:
        with self._lock:
            if self.mode == DiffMode.BRANCH_COMPARE:
                return True
            if not path:
                return False
            try:
                norm = _normalize_rel_path(path)
            except ShadowGitError:
                return False
            locked = frozenset(self._diffs.keys()) if self.mode == DiffMode.AI_REVIEW else self._ai_locked_paths
            return norm in locked

    def is_editable(self, path: str) -> bool:
        return not self.is_locked(path)

    def lock_reason(self, path: str) -> str:
        with self._lock:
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

    def mode_badge(self) -> str:
        with self._lock:
            if self.mode == DiffMode.AI_REVIEW:
                count = len(self._diffs)
                return f"AI REVIEW · refs/ide/ai-base → working tree · {count} file{'s' if count != 1 else ''} locked"
            if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
                return f"BRANCH COMPARE · {self.comparison.label} · Read-only"
        if self.shadow.is_real_git:
            return "GIT DIFF · HEAD → working tree"
        return "SHADOW DIFF (no .git) · baseline → working tree"

    def baseline_label(self) -> tuple[str, str]:
        with self._lock:
            if self.mode == DiffMode.AI_REVIEW:
                return "refs/ide/ai-base", "working tree"
            if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
                return self.comparison.base_ref, self.comparison.target_ref
        return ("HEAD" if self.shadow.is_real_git else "shadow-base"), "working tree"

    @staticmethod
    def _build_external_warnings(items: list[FileDiff] | tuple[FileDiff, ...]) -> dict[str, str]:
        return {
            item.path: (
                f"{item.path} was modified externally during AI Review. "
                "Diffs have been refreshed against refs/ide/ai-base."
            )
            for item in items
            if item.externally_modified
        }

    def _compute_post_ai_state(
        self,
        *,
        transitioned: bool,
    ) -> tuple[DiffMode, dict[str, FileDiff], dict[str, str], frozenset[str], bool]:
        """Compute updated diffs after an AI review mutation without holding ``self._lock``."""
        if not transitioned:
            items = self.shadow.diff_ai_review()
            if items or self.shadow.has_active_ai_review():
                diffs = {item.path: item for item in items}
                return (
                    DiffMode.AI_REVIEW,
                    diffs,
                    self._build_external_warnings(items),
                    frozenset(diffs.keys()),
                    False,
                )
            transitioned = True
        git_items = self.shadow.diff_working_tree_with_drafts()
        return (
            DiffMode.GIT_DIFF,
            {item.path: item for item in git_items},
            {},
            frozenset(),
            transitioned,
        )

    def begin_ai_turn(
        self,
        paths: list[str] | tuple[str, ...],
        *,
        prompt: str = "",
        turn_id: str = "",
    ) -> str:
        """Snapshot pre-AI state for target paths into ``refs/ide/ai-base``."""
        return self.shadow.snapshot_before_ai(paths, prompt=prompt, turn_id=turn_id)

    def finish_ai_turn(self, written_paths: list[str] | tuple[str, ...]) -> dict[str, FileDiff]:
        """Record post-AI disk fingerprints and enter ``AI_REVIEW``."""
        with self._op_lock:
            self.shadow.record_after_ai(written_paths)
            items = self.shadow.diff_ai_review()
            if not items:
                # AI produced a no-op write: clean up shadow baseline and drop to GIT_DIFF.
                self.shadow.accept_all()
                git_items = self.shadow.diff_working_tree_with_drafts()
                git_diffs = {item.path: item for item in git_items}
                with self._lock:
                    self.comparison = None
                    self.mode = DiffMode.GIT_DIFF
                    self._diffs = git_diffs
                    self._external_warnings.clear()
                    self._ai_locked_paths = frozenset()
                    self._epoch += 1
                    return dict(self._diffs)
            new_diffs = {item.path: item for item in items}
            new_warnings = self._build_external_warnings(items)
            with self._lock:
                self.comparison = None
                self.mode = DiffMode.AI_REVIEW
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = frozenset(new_diffs.keys())
                self._epoch += 1
                return dict(self._diffs)

    def refresh(self, *, drafts: dict[str, str] | None = None) -> dict[str, FileDiff]:
        """Recompute diffs for the active mode outside the UI state lock."""
        while True:
            with self._lock:
                epoch = self._epoch
                self._refresh_gen += 1
                refresh_gen = self._refresh_gen
                mode = self.mode
                comparison = self.comparison
                if mode == DiffMode.BRANCH_COMPARE and comparison is not None:
                    self._external_warnings.clear()
                    self._diffs = {item.path: item for item in comparison.files}
                    return dict(self._diffs)

            if mode == DiffMode.AI_REVIEW:
                items = self.shadow.diff_ai_review()
                has_active = True if items else self.shadow.has_active_ai_review()
                new_diffs = {item.path: item for item in items}
                new_warnings = self._build_external_warnings(items)
                with self._lock:
                    if (
                        self._epoch != epoch
                        or self._refresh_gen != refresh_gen
                        or self.mode != mode
                        or self.comparison is not comparison
                    ):
                        return dict(self._diffs)
                    self._external_warnings = new_warnings
                    self._diffs = new_diffs
                    if not new_diffs and not has_active:
                        self._ai_locked_paths = frozenset()
                        self.mode = DiffMode.GIT_DIFF
                        self._epoch += 1
                        continue
                    self._ai_locked_paths = frozenset(new_diffs.keys())
                    return dict(self._diffs)

            items = self.shadow.diff_working_tree_with_drafts(drafts=drafts)
            new_diffs = {item.path: item for item in items}
            with self._lock:
                if (
                    self._epoch != epoch
                    or self._refresh_gen != refresh_gen
                    or self.mode != mode
                    or self.comparison is not comparison
                ):
                    return dict(self._diffs)
                self._external_warnings.clear()
                self._diffs = new_diffs
                return dict(self._diffs)

    def update_live_draft(self, path: str, live_text: str, head_text: str | None) -> FileDiff | None:
        """Fast in-memory update of one file's GIT_DIFF against cached HEAD / shadow baseline text."""
        with self._lock:
            if self.mode != DiffMode.GIT_DIFF:
                return self.file_diff(path)
        norm = _normalize_rel_path(path)
        repo_rel = self.shadow._to_repo_path(norm)
        fdiff = build_text_file_diff(norm, head_text, live_text, repo_path=repo_rel)
        with self._lock:
            if self.mode != DiffMode.GIT_DIFF:
                return self.file_diff(norm)
            if fdiff is None:
                self._diffs.pop(norm, None)
            else:
                self._diffs[norm] = fdiff
            self._epoch += 1
        return fdiff

    def check_external_edits(self) -> dict[str, FileDiff]:
        """Re-check mtime/sha256 on locked AI_REVIEW files and re-diff if altered."""
        with self._lock:
            if self.mode != DiffMode.AI_REVIEW:
                return {}
        diffs = self.refresh()
        return {path: diff for path, diff in diffs.items() if diff.externally_modified}

    def all_diffs(self) -> dict[str, FileDiff]:
        with self._lock:
            return dict(self._diffs)

    def file_diff(self, path: str) -> FileDiff | None:
        if not path:
            return None
        try:
            norm = _normalize_rel_path(path)
        except ShadowGitError:
            return None
        with self._lock:
            return self._diffs.get(norm)

    def accept_hunk(self, path: str, hunk_index: int) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.AI_REVIEW:
                    raise ShadowGitError("Accept Hunk is only available during AI Review.")
            norm = _normalize_rel_path(path)
            file_unlocked = self.shadow.accept_hunk(norm, hunk_index)
            transitioned = not self.shadow.has_active_ai_review()
            new_mode, new_diffs, new_warnings, new_locked, transitioned = self._compute_post_ai_state(
                transitioned=transitioned
            )
            with self._lock:
                self.mode = new_mode
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = new_locked
                self._epoch += 1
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
                mode=new_mode,
                path=norm,
                unlocked=file_unlocked or transitioned,
                transitioned_to_git_diff=transitioned,
                file_diff=current_diff,
                message=msg,
            )

    def accept_file(self, path: str) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.AI_REVIEW:
                    raise ShadowGitError("Accept File is only available during AI Review.")
            norm = _normalize_rel_path(path)
            self.shadow.accept_file(norm)
            transitioned = not self.shadow.has_active_ai_review()
            new_mode, new_diffs, new_warnings, new_locked, transitioned = self._compute_post_ai_state(
                transitioned=transitioned
            )
            with self._lock:
                self.mode = new_mode
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = new_locked
                self._epoch += 1
                current_diff = self._diffs.get(norm)
            msg = (
                f"Accepted {norm} — AI Review complete, now showing Git Diff."
                if transitioned
                else f"Accepted {norm} — file unlocked for editing."
            )
            return DiffTransition(
                mode=new_mode,
                path=norm,
                unlocked=True,
                transitioned_to_git_diff=transitioned,
                file_diff=current_diff,
                message=msg,
            )

    def accept_all(self) -> DiffTransition:
        with self._op_lock:
            self.shadow.accept_all()
            git_items = self.shadow.diff_working_tree_with_drafts()
            git_diffs = {item.path: item for item in git_items}
            with self._lock:
                self.comparison = None
                self.mode = DiffMode.GIT_DIFF
                self._diffs = git_diffs
                self._external_warnings.clear()
                self._ai_locked_paths = frozenset()
                self._epoch += 1
            return DiffTransition(
                mode=DiffMode.GIT_DIFF,
                path="",
                unlocked=True,
                transitioned_to_git_diff=True,
                file_diff=None,
                message="Accepted all AI edits — unlocked and switched to Git Diff.",
            )

    def revert_hunk(self, path: str, hunk_index: int) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.AI_REVIEW:
                    raise ShadowGitError("Revert Hunk is only available during AI Review.")
            norm = _normalize_rel_path(path)
            file_unlocked = self.shadow.revert_hunk(norm, hunk_index)
            transitioned = not self.shadow.has_active_ai_review()
            new_mode, new_diffs, new_warnings, new_locked, transitioned = self._compute_post_ai_state(
                transitioned=transitioned
            )
            with self._lock:
                self.mode = new_mode
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = new_locked
                self._epoch += 1
                current_diff = self._diffs.get(norm)
            msg = (
                f"Reverted AI hunk in {norm} — AI Review complete."
                if transitioned
                else f"Reverted AI hunk in {norm} — file unlocked."
                if file_unlocked
                else f"Reverted AI hunk {hunk_index + 1} in {norm}."
            )
            return DiffTransition(
                mode=new_mode,
                path=norm,
                unlocked=file_unlocked or transitioned,
                transitioned_to_git_diff=transitioned,
                file_diff=current_diff,
                reloaded_paths=(norm,),
                message=msg,
            )

    def revert_file(self, path: str) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.AI_REVIEW:
                    raise ShadowGitError("Revert File is only available during AI Review.")
            norm = _normalize_rel_path(path)
            self.shadow.revert_file(norm)
            transitioned = not self.shadow.has_active_ai_review()
            new_mode, new_diffs, new_warnings, new_locked, transitioned = self._compute_post_ai_state(
                transitioned=transitioned
            )
            with self._lock:
                self.mode = new_mode
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = new_locked
                self._epoch += 1
                current_diff = self._diffs.get(norm)
            return DiffTransition(
                mode=new_mode,
                path=norm,
                unlocked=True,
                transitioned_to_git_diff=transitioned,
                file_diff=current_diff,
                reloaded_paths=(norm,),
                message=f"Reverted {norm} to pre-AI baseline.",
            )

    def revert_all(self) -> DiffTransition:
        with self._op_lock:
            reverted = self.shadow.revert_all()
            git_items = self.shadow.diff_working_tree_with_drafts()
            git_diffs = {item.path: item for item in git_items}
            with self._lock:
                self.comparison = None
                self.mode = DiffMode.GIT_DIFF
                self._diffs = git_diffs
                self._external_warnings.clear()
                self._ai_locked_paths = frozenset()
                self._epoch += 1
            return DiffTransition(
                mode=DiffMode.GIT_DIFF,
                path="",
                unlocked=True,
                transitioned_to_git_diff=True,
                file_diff=None,
                reloaded_paths=reverted,
                message=f"Reverted all {len(reverted)} AI-modified file{'s' if len(reverted) != 1 else ''}.",
            )

    def revert_git_hunk(self, path: str, hunk_index: int) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.GIT_DIFF:
                    raise ShadowGitError("Revert Git Hunk is only available in Git Diff mode.")
            norm = _normalize_rel_path(path)
            self.shadow.revert_git_hunk(norm, hunk_index)
            git_items = self.shadow.diff_working_tree_with_drafts()
            git_diffs = {item.path: item for item in git_items}
            with self._lock:
                self._diffs = git_diffs
                self._external_warnings.clear()
                self._epoch += 1
                current_diff = self._diffs.get(norm)
            return DiffTransition(
                mode=DiffMode.GIT_DIFF,
                path=norm,
                unlocked=True,
                transitioned_to_git_diff=False,
                file_diff=current_diff,
                reloaded_paths=(norm,),
                message=f"Reverted Git hunk {hunk_index + 1} in {norm}.",
            )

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

    def enter_branch_compare(
        self,
        base_ref: str,
        target_ref: str = "HEAD",
        *,
        three_dot: bool = True,
    ) -> RefComparison:
        """Enter read-only Branch/PR Compare isolated from local working-tree state."""
        with self._op_lock:
            comp = self.shadow.diff_refs(base_ref, target_ref, three_dot=three_dot)
            with self._lock:
                self.comparison = comp
                self.mode = DiffMode.BRANCH_COMPARE
                self._diffs = {item.path: item for item in comp.files}
                self._external_warnings.clear()
                self._epoch += 1
            return comp

    def exit_branch_compare(self) -> DiffMode:
        with self._op_lock:
            has_ai = self.shadow.has_active_ai_review()
            new_mode, new_diffs, new_warnings, new_locked, _ = self._compute_post_ai_state(
                transitioned=not has_ai
            )
            with self._lock:
                self.comparison = None
                self.mode = new_mode
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = new_locked
                self._epoch += 1
            return new_mode

    def detect_orphaned_review(self) -> OrphanedReview | None:
        orphan = self.shadow.detect_orphaned_review()
        with self._lock:
            self._orphaned = orphan
            if orphan is not None:
                self._ai_locked_paths = frozenset(orphan.paths)
        return orphan

    def resume_orphaned_review(self) -> dict[str, FileDiff]:
        with self._op_lock:
            new_mode, new_diffs, new_warnings, new_locked, _ = self._compute_post_ai_state(
                transitioned=False
            )
            with self._lock:
                self._orphaned = None
                self.comparison = None
                self.mode = new_mode
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = new_locked
                self._epoch += 1
                return dict(self._diffs)

    def discard_orphaned_review(self) -> None:
        with self._op_lock:
            self.shadow.accept_all()
            git_items = self.shadow.diff_working_tree_with_drafts()
            git_diffs = {item.path: item for item in git_items}
            with self._lock:
                self._orphaned = None
                self.comparison = None
                self.mode = DiffMode.GIT_DIFF
                self._diffs = git_diffs
                self._external_warnings.clear()
                self._ai_locked_paths = frozenset()
                self._epoch += 1

    def cleanup(self) -> None:
        self.shadow.cleanup_temp_files()
