"""Shared review button controls requiring click-start/end target stability."""
from __future__ import annotations

from typing import TYPE_CHECKING, Self

from textual import events
from textual.message import Message
from textual.widgets import Button

if TYPE_CHECKING:
    from datapug.line_patch import LinePatch
    from datapug.shadow_git import FileDiff


class ReviewButton[T](Button):
    """A mouse press must end on the same review item it started on."""

    patch: T | None = None
    _mouse_patch: T | None = None

    def _matches_patch(self, pressed: T, current: T | None) -> bool:
        return pressed is current

    def on_mouse_down(self, event: events.MouseDown) -> None:
        self._mouse_patch = self.patch if event.button == 1 else None

    async def _on_click(self, event: events.Click) -> None:
        event.prevent_default()
        event.stop()
        pressed, self._mouse_patch = self._mouse_patch, None
        if pressed is not None and self._matches_patch(pressed, self.patch):
            self.press()


class ApplyFileButton(ReviewButton["LinePatch | FileDiff"]):
    """Confirm keeping/accepting the displayed FileDiff or patch item."""

    class Requested(Message):
        def __init__(self, patch: LinePatch | FileDiff) -> None:
            super().__init__()
            self.patch = patch

    def press(self) -> Self:
        if self.patch is not None and not self.disabled and self.is_on_screen:
            self.post_message(self.Requested(self.patch))
        return self
