"""Terminal decoration for SQL errors, isolated from editor text and cell geometry."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from functools import lru_cache
import os
import sys

from rich.color import ColorSystem
from rich.style import Style
from textual.app import App
from textual.color import Color
from textual.strip import Strip


_MARK = 'datapug.error_underline'


def supports_undercurl(app: App) -> bool:
    """Do not infer support from truecolor, the OS, or the outer terminal of a mux."""
    term = os.environ.get('TERM', '')
    stream = sys.__stdout__ if os.name == 'nt' else sys.__stderr__  # Textual's native driver output.
    if (app.is_headless or app.no_color or 'NO_COLOR' in os.environ or term == 'dumb'
            or stream is None or not stream.isatty()):
        return False
    override = os.environ.get('DATAPUG_UNDERCURL')
    if override in ('0', '1'):
        return override == '1'
    if term.startswith(('tmux', 'screen')) or os.environ.get('TMUX') or os.environ.get('STY'):
        return False
    return term in ('xterm-kitty', 'xterm-ghostty', 'wezterm') or os.environ.get('TERM_PROGRAM') in ('WezTerm', 'ghostty')


@lru_cache(maxsize=32)
def error_span(color: Color) -> Style:
    return Style(underline=True, meta={_MARK: (color.r, color.g, color.b)})


@lru_cache(maxsize=256)
def _underline_sgr(style: Style) -> str:
    if rgb := style.meta.get(_MARK):
        r, g, b = rgb
        return f'\x1b[4:3;58:2::{r}:{g}:{b}m'
    return ''


class _TerminalStrip(Strip):
    """Only Strip.render (the terminal driver path) uses this SGR encoder.

    Rich exports and copying iterate ordinary, undecorated Segment text. Textual's
    compositor can divide/crop a strip after widget rendering when panes overlap.
    """

    @classmethod
    def render_style(cls, style: Style, text: str, color_system: ColorSystem) -> str:
        if text and style.underline and (sgr := _underline_sgr(style)):
            # Standard SGR applies lexical/caret colors first and resets after the glyphs.
            text = sgr + text
        return super().render_style(style, text, color_system)

    def divide(self, cuts: Iterable[int]) -> Sequence[Strip]:
        return [terminal_strip(part) for part in super().divide(cuts)]

    def crop(self, start: int, end: int | None = None) -> Strip:
        return terminal_strip(super().crop(start, end))


def terminal_strip(strip: Strip) -> Strip:
    if not isinstance(strip, _TerminalStrip) and any(
        style and style.underline and _underline_sgr(style) for _, style, _ in strip
    ):
        return _TerminalStrip(strip, strip.cell_length)
    return strip
