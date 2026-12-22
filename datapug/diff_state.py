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
from typing import Any

from datapug.extensions import get_dbt_extension
from datapug.git import InlineChanges
from datapug.shadow_git import (
    AITurnRecord,
    DiffHunk,
    FileDiff,
    OrphanedReview,
    RefComparison,
    RevertConfirmation,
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
    overlay_error: str = ""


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
        self.base_ref: str = "HEAD"
        self.base_three_dot: bool = True
        self._base_used_two_dot_fallback: bool = False
        self.comparison: RefComparison | None = None
        self._diffs: dict[str, FileDiff] = {}
        self._external_warnings: dict[str, str] = {}
        self._ai_locked_paths: frozenset[str] = frozenset()
        self._orphaned: OrphanedReview | None = None
        self._mode_epoch: int = 0
        self._path_epochs: dict[str, int] = {}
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
                return self._ai_locked_paths | frozenset(self._diffs.keys())
            return self._ai_locked_paths

    def is_locked(self, path: str) -> bool:
        """Only read-only Branch Compare locks editors; AI edits stay unlocked."""
        del path
        with self._lock:
            return self.mode == DiffMode.BRANCH_COMPARE

    def is_editable(self, path: str) -> bool:
        return not self.is_locked(path)

    def lock_reason(self, path: str) -> str:
        del path
        with self._lock:
            if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
                return (
                    f"Read-only Branch Compare ({self.comparison.label}) — "
                    "switch back to Local mode before editing."
                )
            return ""

    def working_baseline_label(self) -> str:
        if not self.shadow.is_real_git:
            return "shadow-base → working tree"
        with self._lock:
            ref = self.base_ref
            three_dot = self.base_three_dot
            fallback = self._base_used_two_dot_fallback
        if ref == "HEAD":
            return "HEAD → working tree"
        sep = "..." if (three_dot and not fallback) else ".."
        return f"{ref}{sep}working tree"

    def short_baseline_label(self) -> str:
        with self._lock:
            if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
                return f"Compare: {self.comparison.label}"
            if self.mode == DiffMode.AI_REVIEW:
                return "AI Review"
            ref = self.base_ref
        if not self.shadow.is_real_git:
            return "Base: shadow"
        return f"Base: {ref}"

    def effective_base_commit(self) -> str | None:
        """Resolve the active baseline commit without holding ``_lock`` across Git I/O."""
        with self._lock:
            mode = self.mode
            comparison = self.comparison
            ref = self.base_ref
            three_dot = self.base_three_dot
        if mode == DiffMode.AI_REVIEW:
            return self.shadow.ai_base_commit()
        if mode == DiffMode.BRANCH_COMPARE and comparison is not None:
            return comparison.base_commit
        if not self.shadow.is_real_git:
            return self.shadow.base_commit()
        if ref == "HEAD":
            return self.shadow.head_commit()
        commit, fallback = self.shadow.resolve_baseline_commit(ref, three_dot=three_dot)
        with self._lock:
            if self.base_ref == ref and self.base_three_dot == three_dot:
                self._base_used_two_dot_fallback = fallback
        return commit

    def set_working_baseline(
        self,
        base_ref: str,
        *,
        three_dot: bool = True,
        drafts: dict[str, str] | None = None,
    ) -> str:
        """Set a custom Git baseline ref (e.g. ``main``) for editable working-tree diffs."""
        if not self.shadow.is_real_git:
            raise ShadowGitError("Setting a custom Git baseline requires a Git repository.")
        clean = base_ref.strip() or "HEAD"
        commit, fallback = self.shadow.resolve_baseline_commit(clean, three_dot=three_dot)
        with self._op_lock:
            has_ai = self.shadow.has_active_ai_review()
            with self._lock:
                self.base_ref = clean
                self.base_three_dot = three_dot
                self._base_used_two_dot_fallback = fallback
            if has_ai:
                tracked = self._read_tracked_ai_paths_best_effort()
                self._publish_ai_review_ownership(tracked)
                self._load_and_publish_post_ai_overlay(transitioned=False)
            else:
                self._publish_git_diff_ownership()
                items = self.shadow.diff_working_tree_with_drafts(drafts=drafts, base_commit=commit)
                diffs = {item.path: item for item in items}
                with self._lock:
                    if self.mode == DiffMode.GIT_DIFF and self.base_ref == clean:
                        self._diffs = diffs
                        self._external_warnings.clear()
        return self.working_baseline_label()

    def reset_working_baseline(self) -> None:
        """Restore default working-tree baseline to ``HEAD``."""
        with self._lock:
            changed = self.base_ref != "HEAD" or not self.base_three_dot or self._base_used_two_dot_fallback
            self.base_ref = "HEAD"
            self.base_three_dot = True
            self._base_used_two_dot_fallback = False
            if changed:
                self._mode_epoch += 1
                self._path_epochs.clear()

    def mode_badge(self) -> str:
        with self._lock:
            if self.mode == DiffMode.AI_REVIEW:
                count = len(self._ai_locked_paths | frozenset(self._diffs.keys()))
                return f"AI REVIEW · refs/ide/ai-base → working tree · {count} pending file{'s' if count != 1 else ''}"
            if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
                return f"BRANCH COMPARE · {self.comparison.label} · Read-only"
        if self.shadow.is_real_git:
            return f"GIT DIFF · {self.working_baseline_label()}"
        return "SHADOW DIFF (no .git) · baseline → working tree"

    def baseline_label(self) -> tuple[str, str]:
        with self._lock:
            if self.mode == DiffMode.AI_REVIEW:
                return "refs/ide/ai-base", "working tree"
            if self.mode == DiffMode.BRANCH_COMPARE and self.comparison is not None:
                return self.comparison.base_ref, self.comparison.target_ref
            ref = self.base_ref
        return (ref if self.shadow.is_real_git else "shadow-base"), "working tree"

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

    def _read_tracked_ai_paths_best_effort(
        self,
        fallback_paths: list[str] | tuple[str, ...] = (),
    ) -> frozenset[str]:
        try:
            tracked = self.shadow.tracked_ai_paths()
            if tracked:
                return frozenset(tracked)
        except ShadowGitError:
            pass
        normalized: list[str] = []
        for raw in fallback_paths:
            try:
                normalized.append(_normalize_rel_path(raw))
            except ShadowGitError:
                continue
        return frozenset(normalized)

    def _publish_git_diff_ownership(self, *, clear_orphaned: bool = False) -> None:
        with self._lock:
            if clear_orphaned:
                self._orphaned = None
            self.comparison = None
            self.mode = DiffMode.GIT_DIFF
            self._diffs = {}
            self._external_warnings.clear()
            self._ai_locked_paths = frozenset()
            self._mode_epoch += 1
            self._path_epochs.clear()

    def _publish_ai_review_ownership(
        self,
        locked_paths: frozenset[str],
        *,
        clear_orphaned: bool = False,
    ) -> None:
        with self._lock:
            if clear_orphaned:
                self._orphaned = None
            self.comparison = None
            self.mode = DiffMode.AI_REVIEW
            self._diffs = {}
            self._external_warnings.clear()
            self._ai_locked_paths = locked_paths
            self._mode_epoch += 1
            self._path_epochs.clear()

    def _publish_ai_partial_unlock(self, norm: str) -> None:
        with self._lock:
            self._diffs.pop(norm, None)
            self._external_warnings.pop(norm, None)
            self._ai_locked_paths = self._ai_locked_paths - {norm}
            self._mode_epoch += 1
            self._path_epochs.clear()

    def _merge_git_diffs_locked(
        self,
        new_diffs: dict[str, FileDiff],
        path_epochs_snapshot: dict[str, int],
    ) -> dict[str, FileDiff]:
        """Merge a scanned GIT_DIFF map while keeping fresher live-draft edits (caller holds ``_lock``)."""
        merged = dict(new_diffs)
        for path, current_path_epoch in self._path_epochs.items():
            if current_path_epoch != path_epochs_snapshot.get(path, 0):
                if path in self._diffs:
                    merged[path] = self._diffs[path]
                else:
                    merged.pop(path, None)
        return merged

    def _load_and_publish_post_ai_overlay(
        self,
        *,
        transitioned: bool,
    ) -> tuple[DiffMode, dict[str, FileDiff], bool, str]:
        """Load and publish post-mutation diffs without rolling back completed ownership changes."""
        if not transitioned:
            try:
                items = self.shadow.diff_ai_review()
                has_active = True if items else self.shadow.has_active_ai_review()
            except ShadowGitError as exc:
                return DiffMode.AI_REVIEW, self.all_diffs(), False, str(exc)
            if items or has_active:
                diffs = {item.path: item for item in items}
                warnings = self._build_external_warnings(items)
                with self._lock:
                    self.mode = DiffMode.AI_REVIEW
                    self._diffs = diffs
                    self._external_warnings = warnings
                    self._ai_locked_paths = frozenset(diffs.keys())
                    self._mode_epoch += 1
                    self._path_epochs.clear()
                    return DiffMode.AI_REVIEW, dict(self._diffs), False, ""
            transitioned = True
            self._publish_git_diff_ownership()

        with self._lock:
            self._refresh_gen += 1
            refresh_gen = self._refresh_gen
            mode_epoch = self._mode_epoch
            path_epochs_snapshot = dict(self._path_epochs)
        try:
            base_oid = self.effective_base_commit()
            git_items = self.shadow.diff_working_tree_with_drafts(base_commit=base_oid)
        except ShadowGitError as exc:
            return DiffMode.GIT_DIFF, self.all_diffs(), transitioned, str(exc)
        git_diffs = {item.path: item for item in git_items}
        with self._lock:
            if self._mode_epoch == mode_epoch and self._refresh_gen == refresh_gen and self.mode == DiffMode.GIT_DIFF:
                self._diffs = self._merge_git_diffs_locked(git_diffs, path_epochs_snapshot)
                self._external_warnings.clear()
            return DiffMode.GIT_DIFF, dict(self._diffs), transitioned, ""

    @staticmethod
    def _with_overlay_note(message: str, overlay_error: str) -> str:
        if not overlay_error:
            return message
        return f"{message} (Diff overlay unavailable: {overlay_error})"

    def begin_ai_turn(
        self,
        paths: list[str] | tuple[str, ...],
        *,
        prompt: str = "",
        turn_id: str = "",
    ) -> str:
        """Snapshot pre-AI state for target paths into ``refs/ide/ai-base``."""
        return self.shadow.snapshot_before_ai(paths, prompt=prompt, turn_id=turn_id)

    def begin_omp_turn(self) -> str:
        """Snapshot the whole workspace working tree before an OMP-native turn starts."""
        with self._op_lock:
            return self.shadow.capture_workspace_snapshot()

    def finish_omp_turn(
        self,
        before_commit: str,
        *,
        turn_id: str,
        chat_id: str,
        chat_title: str,
        turn_number: int,
        prompt: str,
        auto_apply: bool,
    ) -> tuple[AITurnRecord | None, dict[str, FileDiff]]:
        """Record an OMP-native turn in ShadowGit turn history and sync single-step diff state."""
        with self._op_lock:
            record = self.shadow.finish_omp_turn(
                before_commit,
                turn_id=turn_id,
                chat_id=chat_id,
                chat_title=chat_title,
                turn_number=turn_number,
                prompt=prompt,
                auto_apply=auto_apply,
            )
            if record is None:
                return None, self.all_diffs()
            if auto_apply:
                has_active = self.shadow.has_active_ai_review()
                if not has_active:
                    self._publish_git_diff_ownership()
                _, diffs, _, _ = self._load_and_publish_post_ai_overlay(transitioned=not has_active)
                return record, diffs
            tracked = self._read_tracked_ai_paths_best_effort(record.paths)
            self._publish_ai_review_ownership(tracked)
            items = self.shadow.diff_ai_review()
            if not items:
                self.shadow.accept_all()
                self.shadow.set_turn_status(turn_id, "applied")
                self._publish_git_diff_ownership()
                _, git_diffs, _, _ = self._load_and_publish_post_ai_overlay(transitioned=True)
                return record, git_diffs
            new_diffs = {item.path: item for item in items}
            new_warnings = self._build_external_warnings(items)
            with self._lock:
                self.comparison = None
                self.mode = DiffMode.AI_REVIEW
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = frozenset(new_diffs.keys())
                self._mode_epoch += 1
                self._path_epochs.clear()
                return record, dict(self._diffs)

    def turn_history(self) -> tuple[AITurnRecord, ...]:
        return self.shadow.list_turn_history()

    def diff_turn(self, turn_id: str) -> list[FileDiff]:
        return self.shadow.diff_turn(turn_id)

    def revert_turn(self, turn_id: str) -> DiffTransition:
        with self._op_lock:
            reverted = self.shadow.revert_turn(turn_id)
            if not self.shadow.has_active_ai_review():
                self._publish_git_diff_ownership()
                new_mode, _, transitioned, overlay_error = self._load_and_publish_post_ai_overlay(transitioned=True)
            else:
                new_mode, _, transitioned, overlay_error = self._load_and_publish_post_ai_overlay(transitioned=False)
            noun = "file" if len(reverted) == 1 else "files"
            base_msg = f"Reverted AI turn ({len(reverted)} {noun} restored to pre-turn ShadowGit baseline)."
            return DiffTransition(
                mode=new_mode,
                path="",
                unlocked=True,
                transitioned_to_git_diff=transitioned,
                file_diff=None,
                reloaded_paths=reverted,
                message=self._with_overlay_note(base_msg, overlay_error),
                overlay_error=overlay_error,
            )

    def finish_ai_turn(self, written_paths: list[str] | tuple[str, ...]) -> dict[str, FileDiff]:
        """Record post-AI disk fingerprints and enter ``AI_REVIEW``."""
        with self._op_lock:
            self.shadow.record_after_ai(written_paths)
            # Publish pending AI-review ownership before fallible diff reads so locks
            # and recovery survive transient diff failures.
            tracked = self._read_tracked_ai_paths_best_effort(written_paths)
            self._publish_ai_review_ownership(tracked)

            items = self.shadow.diff_ai_review()
            if not items:
                # AI produced a no-op write: clean up shadow baseline and drop to GIT_DIFF.
                self.shadow.accept_all()
                self._publish_git_diff_ownership()
                _, git_diffs, _, _ = self._load_and_publish_post_ai_overlay(transitioned=True)
                return git_diffs
            new_diffs = {item.path: item for item in items}
            new_warnings = self._build_external_warnings(items)
            with self._lock:
                self.comparison = None
                self.mode = DiffMode.AI_REVIEW
                self._diffs = new_diffs
                self._external_warnings = new_warnings
                self._ai_locked_paths = frozenset(new_diffs.keys())
                self._mode_epoch += 1
                self._path_epochs.clear()
                return dict(self._diffs)

    def refresh(self, *, drafts: dict[str, str] | None = None) -> dict[str, FileDiff]:
        """Recompute diffs for the active mode outside the UI state lock."""
        while True:
            with self._lock:
                mode_epoch = self._mode_epoch
                path_epochs_snapshot = dict(self._path_epochs)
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
                        self._mode_epoch != mode_epoch
                        or self._refresh_gen != refresh_gen
                        or self.mode != mode
                        or self.comparison is not comparison
                    ):
                        return dict(self._diffs)
                    self._external_warnings = new_warnings
                    self._diffs = new_diffs
                    if not new_diffs and not has_active:
                        self._publish_git_diff_ownership(clear_orphaned=True)
                        continue
                    self._ai_locked_paths = frozenset(new_diffs.keys())
                    return dict(self._diffs)

            base_oid = self.effective_base_commit()
            items = self.shadow.diff_working_tree_with_drafts(drafts=drafts, base_commit=base_oid)
            ai_locked = frozenset(self.shadow.tracked_ai_paths())
            new_diffs = {item.path: item for item in items}
            with self._lock:
                if (
                    self._mode_epoch != mode_epoch
                    or self._refresh_gen != refresh_gen
                    or self.mode != mode
                    or self.comparison is not comparison
                ):
                    return dict(self._diffs)
                # Keep fresher live-draft edits on paths updated mid-scan without
                # discarding newly discovered changes on unrelated paths.
                self._external_warnings.clear()
                self._ai_locked_paths = ai_locked
                self._diffs = self._merge_git_diffs_locked(new_diffs, path_epochs_snapshot)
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
            self._path_epochs[norm] = self._path_epochs.get(norm, 0) + 1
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
            if file_unlocked:
                self._publish_ai_partial_unlock(norm)
            transitioned = not self.shadow.has_active_ai_review()
            if transitioned:
                self.shadow.mark_pending_turns_status("applied")
                self._publish_git_diff_ownership()
            new_mode, diffs, transitioned, overlay_error = self._load_and_publish_post_ai_overlay(
                transitioned=transitioned
            )
            current_diff = diffs.get(norm)
            if not file_unlocked and not overlay_error and current_diff is None:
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
                message=self._with_overlay_note(msg, overlay_error),
                overlay_error=overlay_error,
            )

    def accept_file(self, path: str, *, reviewed: FileDiff | None = None, entry: Any = None) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.AI_REVIEW:
                    raise ShadowGitError("Accept File is only available during AI Review.")
            norm = _normalize_rel_path(path)
            if entry is not None:
                if (reviewed is None or reviewed.path != norm or self.file_diff(norm) != reviewed
                        or not norm.lower().endswith(('.yml', '.yaml'))):
                    raise ShadowGitError('The selected YAML review is no longer current.')
                ext = get_dbt_extension()
                if ext is None:
                    raise ShadowGitError('YAML entry review requires the datapug-dbt extension.')
                unlocked = self.shadow.accept_partial(reviewed, lambda old, new: ext.apply_yaml_review_entry(old, new, entry))
            else:
                unlocked = self.shadow.accept_file(norm)
            if unlocked:
                self._publish_ai_partial_unlock(norm)
            transitioned = not self.shadow.has_active_ai_review()
            if transitioned:
                self.shadow.mark_pending_turns_status("applied")
                self._publish_git_diff_ownership()
            new_mode, diffs, transitioned, overlay_error = self._load_and_publish_post_ai_overlay(
                transitioned=transitioned
            )
            current_diff = diffs.get(norm)
            msg = (
                f"Accepted {norm} — AI Review complete, now showing Git Diff."
                if transitioned
                else f"Accepted {norm} — file unlocked for editing."
                if unlocked or entry is None
                else f"Accepted {entry[2]} in {norm} — other edits still await review."
            )
            return DiffTransition(
                mode=new_mode,
                path=norm,
                unlocked=unlocked or transitioned,
                transitioned_to_git_diff=transitioned,
                file_diff=current_diff,
                message=self._with_overlay_note(msg, overlay_error),
                overlay_error=overlay_error,
            )

    def accept_all(self) -> DiffTransition:
        with self._op_lock:
            self.shadow.accept_all()
            self.shadow.mark_pending_turns_status("applied")
            self._publish_git_diff_ownership()
            _, _, _, overlay_error = self._load_and_publish_post_ai_overlay(transitioned=True)
            return DiffTransition(
                mode=DiffMode.GIT_DIFF,
                path="",
                unlocked=True,
                transitioned_to_git_diff=True,
                file_diff=None,
                message=self._with_overlay_note(
                    "Accepted all AI edits — unlocked and switched to Git Diff.",
                    overlay_error,
                ),
                overlay_error=overlay_error,
            )

    def revert_hunk(self, path: str, hunk_index: int, *, confirmation: RevertConfirmation | None = None) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.AI_REVIEW:
                    raise ShadowGitError("Revert Hunk is only available during AI Review.")
            norm = _normalize_rel_path(path)
            file_unlocked = self.shadow.revert_hunk(norm, hunk_index, confirmation=confirmation)
            if file_unlocked:
                self._publish_ai_partial_unlock(norm)
            transitioned = not self.shadow.has_active_ai_review()
            if transitioned:
                self.shadow.mark_pending_turns_status("applied")
                self._publish_git_diff_ownership()
            new_mode, diffs, transitioned, overlay_error = self._load_and_publish_post_ai_overlay(
                transitioned=transitioned
            )
            current_diff = diffs.get(norm)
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
                message=self._with_overlay_note(msg, overlay_error),
                overlay_error=overlay_error,
            )

    def revert_file(self, path: str, *, confirmation: RevertConfirmation | None = None) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.AI_REVIEW:
                    raise ShadowGitError("Revert File is only available during AI Review.")
            norm = _normalize_rel_path(path)
            self.shadow.revert_file(norm, confirmation=confirmation)
            self._publish_ai_partial_unlock(norm)
            transitioned = not self.shadow.has_active_ai_review()
            if transitioned:
                self.shadow.mark_pending_turns_status("applied")
                self._publish_git_diff_ownership()
            new_mode, diffs, transitioned, overlay_error = self._load_and_publish_post_ai_overlay(
                transitioned=transitioned
            )
            current_diff = diffs.get(norm)
            return DiffTransition(
                mode=new_mode,
                path=norm,
                unlocked=True,
                transitioned_to_git_diff=transitioned,
                file_diff=current_diff,
                reloaded_paths=(norm,),
                message=self._with_overlay_note(f"Reverted {norm} to pre-AI baseline.", overlay_error),
                overlay_error=overlay_error,
            )

    def revert_all(self, *, confirmation: RevertConfirmation | None = None) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.AI_REVIEW:
                    raise ShadowGitError('Revert All is only available during AI Review.')
            reverted = self.shadow.revert_all(confirmation=confirmation)
            self.shadow.mark_pending_turns_status("reverted")
            self._publish_git_diff_ownership()
            _, _, _, overlay_error = self._load_and_publish_post_ai_overlay(transitioned=True)
            base_msg = f"Reverted all {len(reverted)} AI-modified file{'s' if len(reverted) != 1 else ''}."
            return DiffTransition(
                mode=DiffMode.GIT_DIFF,
                path="",
                unlocked=True,
                transitioned_to_git_diff=True,
                file_diff=None,
                reloaded_paths=reverted,
                message=self._with_overlay_note(base_msg, overlay_error),
                overlay_error=overlay_error,
            )

    def revert_git_hunk(self, path: str, hunk_index: int) -> DiffTransition:
        with self._op_lock:
            with self._lock:
                if self.mode != DiffMode.GIT_DIFF:
                    raise ShadowGitError("Revert Git Hunk is only available in Git Diff mode.")
            norm = _normalize_rel_path(path)
            base_oid = self.effective_base_commit()
            self.shadow.revert_git_hunk(norm, hunk_index, base_commit=base_oid)
            with self._lock:
                self._diffs.pop(norm, None)
                self._mode_epoch += 1
                self._path_epochs.clear()
                self._refresh_gen += 1
                refresh_gen = self._refresh_gen
                mode_epoch = self._mode_epoch
                path_epochs_snapshot = dict(self._path_epochs)
            overlay_error = ""
            try:
                git_items = self.shadow.diff_working_tree_with_drafts(base_commit=base_oid)
            except ShadowGitError as exc:
                overlay_error = str(exc)
                current_diff = self.file_diff(norm)
            else:
                git_diffs = {item.path: item for item in git_items}
                with self._lock:
                    if self._mode_epoch == mode_epoch and self._refresh_gen == refresh_gen and self.mode == DiffMode.GIT_DIFF:
                        self._diffs = self._merge_git_diffs_locked(git_diffs, path_epochs_snapshot)
                        self._external_warnings.clear()
                    current_diff = self._diffs.get(norm)
            return DiffTransition(
                mode=DiffMode.GIT_DIFF,
                path=norm,
                unlocked=True,
                transitioned_to_git_diff=False,
                file_diff=current_diff,
                reloaded_paths=(norm,),
                message=self._with_overlay_note(f"Reverted Git hunk {hunk_index + 1} in {norm}.", overlay_error),
                overlay_error=overlay_error,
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
                self._mode_epoch += 1
                self._path_epochs.clear()
            return comp

    def exit_branch_compare(self) -> DiffMode:
        with self._op_lock:
            has_ai = self.shadow.has_active_ai_review()
            if has_ai:
                tracked = self._read_tracked_ai_paths_best_effort()
                self._publish_ai_review_ownership(tracked)
            else:
                self._publish_git_diff_ownership()
            new_mode, _, _, _ = self._load_and_publish_post_ai_overlay(transitioned=not has_ai)
            return new_mode

    def detect_orphaned_review(self) -> OrphanedReview | None:
        orphan = self.shadow.detect_orphaned_review()
        with self._lock:
            self._orphaned = orphan
            self._ai_locked_paths = frozenset(orphan.paths) if orphan else frozenset()
        return orphan

    def resume_orphaned_review(self) -> dict[str, FileDiff]:
        with self._op_lock:
            tracked = self._read_tracked_ai_paths_best_effort()
            self._publish_ai_review_ownership(tracked, clear_orphaned=True)
            _, diffs, _, _ = self._load_and_publish_post_ai_overlay(transitioned=False)
            return diffs

    def discard_orphaned_review(self) -> None:
        with self._op_lock:
            self.shadow.accept_all()
            self._publish_git_diff_ownership(clear_orphaned=True)
            self._load_and_publish_post_ai_overlay(transitioned=True)

    def reconcile_external_change(self, *, drafts: dict[str, str] | None = None):
        """Reconcile enclosing Git repo changes (branch switch, pull, git init, external edits)."""
        with self._op_lock:
            delta = self.shadow.reconcile_repository_state()
            with self._lock:
                self._mode_epoch += 1
                self._path_epochs.clear()
                if self.mode == DiffMode.BRANCH_COMPARE and not delta.is_real_git:
                    self.comparison = None
                    self.mode = DiffMode.GIT_DIFF
                if delta.ai_review_reset or (self.mode == DiffMode.AI_REVIEW and not delta.ai_review_active):
                    self._publish_git_diff_ownership(clear_orphaned=True)
            self.refresh(drafts=drafts)
            return delta

    def cleanup(self) -> None:
        self.shadow.cleanup_temp_files()
