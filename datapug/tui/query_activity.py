"""Local, clock-driven faces for the native query runner's activity surfaces."""
from __future__ import annotations

from time import monotonic

from textual.color import Color
from textual.content import Content, Span
from textual.geometry import Size
from textual.style import Style
from textual.widget import Widget
from textual.widgets import Button, Static


_FPS = 8
_ORBIT = "⠋⠙⠹⠸⠴⠦⠇⠏"
_RIPPLE = ("⠤⠤⠤⠤⠤⠤⠒⠤⠤⠤⠤⠤⠤", "⠤⠤⠤⠤⠤⠔⠤⠢⠤⠤⠤⠤⠤", "⠤⠤⠤⠤⠔⠊⠤⠑⠢⠤⠤⠤⠤",
           "⠤⠤⠤⠔⠊⠢⠤⠔⠑⠢⠤⠤⠤", "⠤⠤⠔⠊⠢⠤⠤⠤⠔⠑⠢⠤⠤", "⠤⠔⠊⠢⠤⠤⠤⠤⠤⠔⠑⠢⠤",
           "⠔⠒⠢⠤⠤⠤⠤⠤⠤⠤⠔⠒⠢", "⠒⠢⠤⠤⠤⠤⠤⠤⠤⠤⠤⠔⠒", "⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤⠤")


class _QueryActivity(Widget):
    _started: float | None = None
    _still_interval: float | None = None

    def set_activity(self, started: float | None) -> None:
        if self._started != started:
            self._started = started
            self._sync_timer()
            self.refresh()

    @property
    def _motion(self) -> bool:
        return self.app.animation_level != "none"

    def _sync_timer(self) -> None:
        interval = None
        if self._started is not None and self.is_on_screen and self.screen.is_current:
            interval = 1 / _FPS if self._motion else self._still_interval
        if interval != self.auto_refresh:
            self.auto_refresh = interval

    def on_mount(self) -> None:
        self.app.screen_change_signal.subscribe(self, lambda _: self._sync_timer())

    def on_show(self) -> None:
        self._sync_timer()
        if self.auto_refresh is not None:
            self.refresh()

    def on_hide(self) -> None:
        self.auto_refresh = None

    def on_unmount(self) -> None:
        self.app.screen_change_signal.unsubscribe(self)
        self.auto_refresh = None

    def _frame(self) -> int:
        assert self._started is not None
        return int(max(0.0, monotonic() - self._started) * _FPS) if self._motion else 0


class QueryRunButton(Button, _QueryActivity):
    """The busy face never replaces the command label or changes its enabled state."""

    DEFAULT_CSS = "QueryRunButton { line-pad: initial; }"

    def watch_label(self, old: Content, new: Content) -> None:
        if old.cell_length != new.cell_length:
            self.refresh(layout=True)

    def get_content_width(self, container: Size, viewport: Size) -> int:
        return max(len("⠋ Busy"), super().get_content_width(container, viewport))

    def render(self):
        if self._started is None:
            return super().render()
        orbit = _ORBIT[self._frame() % len(_ORBIT)]
        width = self.size.width
        return Content(f"{orbit} Busy" if width >= 6 else "Busy" if width >= 4 else orbit)


class OrbitMark(Static, _QueryActivity):
    def render(self):
        if self._started is None:
            return super().render()
        return Content(_ORBIT[self._frame() % len(_ORBIT)])


class ActivityOutput(Static, _QueryActivity):
    DEFAULT_CSS = "ActivityOutput { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }"

    def get_content_width(self, container: Size, viewport: Size) -> int:
        # GUARD: Only reserve ripple cells while actively running so an idle title
        # never crowds #output-splitter-grip on narrow/medium workbenches.
        base = len(str(self.content)) + 2
        return base + len(_RIPPLE[0]) if self._started is not None else base

    def render(self):
        if self._started is None:
            return super().render()
        echo = _RIPPLE[self._frame() // 2 % len(_RIPPLE)] if self._motion else "Busy"
        return Content.assemble(str(self.content), "  ", (echo, "$primary"))


class QueryStatus(Static, _QueryActivity):
    """Render elapsed time and phase as a prefix, without overwriting the app's detail."""

    DEFAULT_CSS = "QueryStatus { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }"
    _still_interval = 1.0
    _cancelling = False

    @property
    def _motion(self) -> bool:
        return not self._cancelling and super()._motion

    def set_activity(self, started: float | None, *, cancelling: bool = False) -> None:
        if self._cancelling != cancelling:
            self._cancelling = cancelling
            if self._started == started:
                self._sync_timer()
                self.refresh()
        super().set_activity(started)

    def render(self):
        if self._started is None:
            return super().render()
        elapsed = max(0.0, monotonic() - self._started)
        minutes, seconds = divmod(int(elapsed), 60)
        label = "Cancelling query" if self._cancelling else "Running query"
        detail = str(self.content)
        text = f"{label} {minutes}:{seconds:02d}" + (f" · {detail}" if detail else "")
        if not self._motion:
            return Content(text)

        radius = 3
        peak = int(elapsed * _FPS) % (len(label) + 2 * radius) - radius
        base = self.visual_style.foreground
        if base is None:
            return Content(text)
        accent = Color.parse(self.app.theme_variables["accent"])
        return Content(text, [
            Span(i, i + 1, Style(foreground=base.blend(accent, 1 - abs(i - peak) / radius)))
            for i in range(max(0, peak - radius + 1), min(len(label), peak + radius))
        ])
