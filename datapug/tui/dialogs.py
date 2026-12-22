"""Shared themed modal dialog base classes and floating overlay header."""
from __future__ import annotations

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Static

from .editing import DraftTextArea


class ModalDialog(ModalScreen):
    BINDINGS = [Binding("escape", "cancel", "Close")]
    DEFAULT_CSS = """
    ModalDialog {
        align: center middle;
        background: $background 65%;
        .dbt-dialog {
            width: 88; max-width: 98%; height: auto; max-height: 95%;
            border: thick $primary; background: $surface; padding: 1 2;
        }
        Static { height: auto; margin-bottom: 1; }
        .dbt-buttons { height: auto; }
        Button { margin-right: 1; }
        TextArea { height: 8; margin-top: 1; }
        #dbt-diff-text { height: 1fr; min-height: 12; }
        .dbt-dialog.diff { height: 88%; }
        #dbt-message { color: $text-warning; }
    }
    """

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#dbt-close")
    def _close(self) -> None:
        self.dismiss(None)

    def _message(self, text: str) -> None:
        self.query_one("#dbt-message", Static).update(text)


class DiffDialog(ModalDialog):
    def __init__(self, path: str, diff: str) -> None:
        super().__init__()
        self.path, self.diff = path, diff

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog diff"):
            yield Static(f"Git Diff · {self.path}", markup=False)
            yield DraftTextArea(self.diff, read_only=True, soft_wrap=False, id="dbt-diff-text")
            yield Button("Close", id="dbt-close")


class FloatingHeader(Horizontal):
    """Draggable title bar for floating overlays inside #dbt-compile-split."""

    def __init__(self, target_selector: str, *children: Widget, **kwargs) -> None:
        super().__init__(*children, **kwargs)
        self._target_selector = target_selector
        self._drag: tuple[int, int, int, int] | None = None

    def _target(self) -> Widget | None:
        if self.parent is None:
            return None
        try:
            return self.app.query_one(self._target_selector, Widget)
        except Exception:
            return None

    def _cancel_drag(self) -> None:
        if self._drag is not None:
            self._drag = None
            self.release_mouse()

    def on_mount(self) -> None:
        for button in self.query(Button):
            button.active_effect_duration = 0

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button != 1:
            return
        widget = self.screen.get_widget_at(*event.screen_offset)[0]
        if isinstance(widget, Button):
            return
        target = self._target()
        if target is None or target.styles.position != "absolute":
            return
        offset = target.styles.offset
        start_x = int(offset.x.value) if offset else 0
        start_y = int(offset.y.value) if offset else 0
        self._drag = (event.screen_x, event.screen_y, start_x, start_y)
        self.capture_mouse()
        event.stop()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._drag is None:
            return
        target = self._target()
        if target is None or not isinstance(target.parent, Widget) or target.styles.position != "absolute":
            self._cancel_drag()
            return
        origin_x, origin_y, start_x, start_y = self._drag
        bounds = target.parent.content_size
        width = target.outer_size.width or int(target.styles.width.value if target.styles.width else 0)
        height = target.outer_size.height or int(target.styles.height.value if target.styles.height else 0)
        new_x = max(0, min(start_x + event.screen_x - origin_x, max(0, bounds.width - width)))
        new_y = max(0, min(start_y + event.screen_y - origin_y, max(0, bounds.height - height)))
        target.styles.offset = (new_x, new_y)
        setattr(target, "_floating_positioned", True)
        event.stop()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._drag is not None and event.button == 1:
            self._cancel_drag()
            event.stop()

    def on_mouse_release(self) -> None:
        self._cancel_drag()

    def on_hide(self) -> None:
        self._cancel_drag()

    def on_unmount(self) -> None:
        self._cancel_drag()
