"""Debounced HEAD-to-editor comparison, scoped to the active linked file."""
from __future__ import annotations

import asyncio
from collections.abc import Callable

from textual.timer import Timer

from datapug.fs import ProjectError as DbtError
from datapug.git import inline_changes, inline_git_baseline
from .query_editor import QueryTextArea


Target = tuple[str, str, str, str]  # source, page, project, relative path
_DELAY = 0.32  # Match Problems (dbt_authoring._DELAY) debounce while typing.


class InlineGit:
    def __init__(self, editor: QueryTextArea, *, target: Callable[[], Target | None],
                 draft: Callable[[], str], status: Callable[[str], None], delay: float = _DELAY) -> None:
        self.editor = editor
        self._target, self._draft, self._status = target, draft, status
        self._delay = delay
        self.enabled = False
        self._active: Target | None = None
        self._epoch = 0
        self._loaded = self._failed = self._pending = self._busy = False
        self._announce = False
        self._before: str | None = None
        self._timer: Timer | None = None
        self._timer_seq = 0

    def toggle(self) -> None:
        if not self.enabled and self._target() is None:
            self._status("Inline Git diff requires a linked editable project file.")
            return
        self.enabled = not self.enabled
        self.sync(force=True)
        if not self.enabled:
            self._status("Inline Git diff off.")

    def sync(self, *, force: bool = False) -> None:
        active = self._target() if self.enabled else None
        if not force and self._active == active:
            return
        self._active = active
        self._epoch += 1
        self._before = None
        self._loaded = self._failed = self._pending = False
        self._announce = True
        self._stop_timer()
        self.editor.set_inline_diff(None)
        if active is not None:
            self._request()

    def _stop_timer(self) -> None:
        self._timer_seq += 1
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def changed(self) -> None:
        self.sync()
        if self._active is None or self._failed:
            return
        self._stop_timer()
        seq = self._timer_seq
        self._timer = self.editor.set_timer(self._delay, lambda: self._request(seq))

    def _request(self, seq: int | None = None) -> None:
        if seq is not None and seq != self._timer_seq:
            return
        self._timer = None
        self._pending = True
        if not self._busy:
            self._busy = True
            self.editor.run_worker(self._update())

    def _current(self, epoch: int, target: Target) -> bool:
        return self.editor.is_mounted and self.enabled and epoch == self._epoch and target == self._target()

    async def _update(self) -> None:
        try:
            while self._pending and self._active is not None:
                self._pending = False
                epoch, target = self._epoch, self._active
                revision: int | None = None
                try:
                    if not self._loaded:
                        before = await asyncio.to_thread(inline_git_baseline, target[2], target[3])
                        if not self._current(epoch, target):
                            continue
                        self._before, self._loaded = before, True
                    # The file read may have outlasted several edits; capture only now.
                    self._stop_timer()
                    self._pending = False
                    revision = self.editor.draft_revision
                    patch = await asyncio.to_thread(inline_changes, self._before, self._draft())
                except (DbtError, OSError) as exc:
                    if self._current(epoch, target) and (not self._loaded or revision == self.editor.draft_revision):
                        self._failed = not self._loaded  # Retain baseline for a shorter/valid subsequent draft.
                        self._pending = self._pending and not self._failed
                        self._announce = True
                        self.editor.set_inline_diff(None)
                        self._status(f"Inline Git diff unavailable: {exc}")
                    continue
                if self._current(epoch, target) and revision == self.editor.draft_revision:
                    self.editor.set_inline_diff(patch if patch.added or patch.removed else None)
                    if self._announce:
                        self._announce = False
                        label = "new file (not in HEAD)" if self._before is None else "HEAD vs draft"
                        count = sum(map(len, patch.removed.values()))
                        self._status(f"Inline Git diff: {label} (+{len(patch.added)}, -{count}).")
        finally:
            self._busy = False
