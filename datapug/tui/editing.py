"""Input conventions shared by the workspace's multiline draft editors."""
from dataclasses import dataclass
import re
from weakref import WeakKeyDictionary

from textual import events
from textual.actions import SkipAction
from textual.binding import Binding
from textual.geometry import Offset, Region
from textual.screen import Screen
from textual.selection import SelectEnd, SelectStart, SelectState
from textual.widget import Widget
from textual.widgets import Input, Static, TextArea
from textual.widgets.input import Selection as InputSelection
from textual.widgets.text_area import Document, Edit, EditResult, Location, Selection

from datapug.formatting import FormattingProfile
from datapug.keybindings import key_identity


_LEADING_INDENT = re.compile(r"[ \t]+")


@dataclass
class _IndentEdit(Edit):
    selection_after: Selection

    def do(self, text_area: TextArea, record_selection: bool = True) -> EditResult:
        result = super().do(text_area, record_selection)
        # Redo invokes do() again; undo restores Edit's original selection.
        self._updated_selection = self.selection_after
        return result


def shift_select_input(widget: Input, event: events.MouseDown, region: Region) -> bool:
    if not widget.has_focus or widget.loading or widget.disabled:
        return False
    offset_x = int(event.screen_x) - region.x - widget.gutter.left
    widget._pause_blink(visible=True)
    widget.selection = InputSelection(widget.selection.start, widget._cell_offset_to_index(offset_x))
    widget._selecting = True
    widget.capture_mouse()
    return True


def shift_select_text_area(widget: "DraftTextArea", event: events.MouseDown, region: Region) -> bool:
    if widget.loading or widget.disabled:
        return False
    return widget.shift_select_mouse_down(event._apply_offset(-region.x, -region.y))


@dataclass(frozen=True, slots=True)
class _ScreenAnchor:
    screen_offset: Offset
    start: SelectStart


class ScreenShiftSelect:
    """Track click anchors so Shift+Click extends Screen selections on Static text surfaces."""

    def __init__(self) -> None:
        self._anchors: WeakKeyDictionary[Screen, _ScreenAnchor] = WeakKeyDictionary()

    def clear(self, screen: Screen) -> None:
        self._anchors.pop(screen, None)

    @staticmethod
    def _selectable(screen: Screen, widget: Widget | None) -> bool:
        return bool(
            widget is not None
            and widget.allow_select
            and screen.allow_select
            and screen.app.ALLOW_SELECT
            and not widget.has_class("-textual-system")
            and not isinstance(widget, (TextArea, Input))
        )

    @staticmethod
    def _anchor(container: Widget, event: events.MouseDown, widget: Widget, offset: Offset) -> _ScreenAnchor:
        return _ScreenAnchor(
            event.screen_offset,
            SelectStart(
                container,
                event.screen_offset - container.region.offset,
                container.region.offset,
                container.scroll_offset,
                content_widget=widget,
                content_offset=offset,
            ),
        )

    def record_plain_down(self, screen: Screen, event: events.MouseDown) -> None:
        select_widget, select_offset = screen.get_widget_and_offset_at(event.x, event.y)
        if select_widget is not None and select_widget.has_class("-textual-system"):
            return  # Preserve anchor across scrollbar drags between click and Shift+Click.
        if (
            self._selectable(screen, select_widget)
            and select_offset is not None
            and select_widget is not None
            and isinstance(select_widget.parent, Widget)
        ):
            self._anchors[screen] = self._anchor(select_widget.parent, event, select_widget, select_offset)
        else:
            self._anchors.pop(screen, None)

    def extend_shift_down(self, screen: Screen, event: events.MouseDown) -> bool:
        select_widget, select_offset = screen.get_widget_and_offset_at(event.x, event.y)
        if not self._selectable(screen, select_widget) or select_widget is None:
            return False
        if select_offset is not None and isinstance(select_widget.parent, Widget):
            end_container = select_widget.parent
            end_widget: Widget | None = select_widget
            end_offset: Offset | None = select_offset
        else:
            end_container = select_widget
            end_widget = None
            end_offset = None
        anchor = self._anchors.get(screen)
        anchor_widget = anchor.start.content_widget if anchor is not None else None
        same_surface = (
            anchor is not None
            and anchor.start.container.is_attached
            and anchor_widget is not None
            and anchor_widget.is_attached
            and (
                end_widget is anchor_widget
                or (end_container is anchor.start.container and not isinstance(end_container, Screen))
            )
        )
        if not same_surface or anchor is None:
            if end_widget is not None and end_offset is not None:
                self._anchors[screen] = self._anchor(end_container, event, end_widget, end_offset)
            else:
                self._anchors.pop(screen, None)
            return False
        state = SelectState(anchor.screen_offset, start=anchor.start).update_end(
            event.screen_offset,
            SelectEnd(end_container, end_widget, end_offset),
        )
        screen._mouse_down_offset = None
        screen._select_state = state
        return True


def _next_indent(column: int, profile: FormattingProfile, tab_width: int) -> str:
    target = column + profile.indent_size - column % profile.indent_size
    if profile.use_tabs and (tabs := target // tab_width - column // tab_width):
        return '\t' * tabs + ' ' * (target % tab_width)
    return ' ' * (target - column)


def adjust_sql_indent(editor: TextArea, profile: FormattingProfile, *, dedent: bool = False) -> None:
    """Tab inserts at the caret; block indent and dedent preserve the logical selection."""
    if editor.read_only:
        return
    doc = editor.document
    anchor, caret = editor.selection
    tab_width = editor.indent_width
    if anchor == caret and not dedent:
        padding = _next_indent(editor.get_column_width(*caret), profile, tab_width)
        editor.history.checkpoint()
        editor.insert(padding, caret, maintain_selection_offset=False)
        editor.history.checkpoint()
        return
    (first, _), (last, last_column) = sorted((anchor, caret))
    if last > first and not last_column:
        last -= 1  # A selection ending at the next line's start excludes that line.
    start: Location | None = None
    end: Location | None = None
    chunks: list[str] = []
    for row in range(first, last + 1):
        match = _LEADING_INDENT.match(doc.get_line(row))
        prefix = match[0] if match else ''
        width = len(prefix.expandtabs(tab_width))
        if dedent:
            if not width:
                continue
            target = (width - 1) // profile.indent_size * profile.indent_size
            keep, padding = target, ''
            if '\t' in prefix:
                column = 0
                for keep, char in enumerate(prefix):
                    following = column + (tab_width - column % tab_width if char == '\t' else 1)
                    if following > target:
                        padding = ' ' * (target - column)  # The requested stop may split a tab.
                        break
                    column = following
        else:
            keep, padding = len(prefix), _next_indent(width, profile, tab_width)
        if end is None:
            start = (row, keep)
        else:
            chunks.append(doc.get_text_range(end, (row, keep)))
        if padding:
            chunks.append(padding)
        end = (row, len(prefix))
        # Keep a column-zero selection boundary at the start of the line.
        first_shifted = keep + 1 if dedent else max(1, keep)
        if anchor[0] == row and anchor[1] >= first_shifted:
            anchor = (row, keep + len(padding) + max(0, anchor[1] - len(prefix)))
        if caret[0] == row and caret[1] >= first_shifted:
            caret = (row, keep + len(padding) + max(0, caret[1] - len(prefix)))
    if start is not None and end is not None:
        editor.history.checkpoint()
        editor.edit(_IndentEdit(''.join(chunks), start, end, False, Selection(anchor, caret)))
        editor.history.checkpoint()


class CursorPosition(Static):
    _line_key: tuple[object, int] | None = None
    _line_start = 0

    def show_editor(self, editor: TextArea, *, edited: bool) -> None:
        row, column = editor.cursor_location
        doc = editor.document
        assert isinstance(doc, Document)
        # Moving within a long line need not rescan every preceding line.
        if edited or self._line_key != (doc, row):
            self._line_start = doc.get_index_from_location((row, 0))
            self._line_key = (doc, row)
        line = doc.get_line(row)
        char = repr(line[column]) if column < len(line) else (
            repr(doc.newline) if row + 1 < doc.line_count else "EOF")
        self.update(f"Char {self._line_start + column + 1} {char} · Ln {row + 1} Col {column + 1}")


@dataclass
class _Snippet:
    fields: list[tuple[int, int]]
    exit: int
    index: int = 0


class DraftTextArea(TextArea):
    # Editors manage their own selection, drag, Shift+Click and copy; disable Textual's
    # Screen-level overlay selection so double Shift+Click cannot select-all at Screen level.
    ALLOW_SELECT = False
    _snippet: _Snippet | None = None

    BINDINGS = [
        Binding("ctrl+a", "select_all", "Select all text", show=False),
        # Some macOS terminals send Esc-b / Esc-f for Option+Left / Right.
        Binding("alt+left,alt+b", "cursor_word_left", "Previous word", show=False, priority=True),
        Binding("alt+right,alt+f", "cursor_word_right", "Next word", show=False, priority=True),
        Binding("alt+up", "cursor_page_up", "Page up", show=False),
        Binding("alt+down", "cursor_page_down", "Page down", show=False),
    ]

    def _doc(self) -> Document:
        assert isinstance(self.document, Document)
        return self.document

    def start_snippet(self, start: int, length: int, stops: tuple[int, ...]) -> None:
        self._snippet = _Snippet([(start + n, start + n) for n in stops], start + length)
        self.move_cursor(self._doc().get_location_from_index(start + stops[0]))

    def cancel_snippet(self) -> None:
        self._snippet = None

    def check_snippet_selection(self) -> None:
        if snippet := self._snippet:
            start, end = snippet.fields[snippet.index]
            offset = self._doc().get_index_from_location
            if not all(start <= offset(point) <= end for point in self.selection):
                self.cancel_snippet()

    def owns_snippet_key(self, key: str) -> bool:
        return self._snippet is not None and key_identity(key) in {"tab", "shift+tab", "escape"}

    def check_consume_key(self, key: str, character: str | None = None) -> bool:
        return self.owns_snippet_key(key) or super().check_consume_key(key, character)

    def _step_snippet(self, key: str) -> None:
        snippet = self._snippet
        assert snippet is not None
        if key == "escape":
            self.cancel_snippet()
            return
        snippet.index = max(0, snippet.index + (1 if key == "tab" else -1))
        if snippet.index == len(snippet.fields):
            self.cancel_snippet()
            self.move_cursor(self._doc().get_location_from_index(snippet.exit))
        else:
            start, end = snippet.fields[snippet.index]
            location = self._doc().get_location_from_index
            self.selection = Selection(location(start), location(end))
            self.record_cursor_width()

    def edit(self, edit: Edit) -> EditResult:
        snippet = self._snippet
        if snippet is None:
            return super().edit(edit)
        offset = self._doc().get_index_from_location
        start, end = snippet.fields[snippet.index]
        bottom = offset(edit.bottom)
        if not start <= offset(edit.top) <= bottom <= end:
            self.cancel_snippet()
            return super().edit(edit)
        result = super().edit(edit)
        delta = offset(result.end_location) - bottom
        snippet.fields[snippet.index] = (start, end + delta)
        for i in range(snippet.index + 1, len(snippet.fields)):
            left, right = snippet.fields[i]
            snippet.fields[i] = (left + delta, right + delta)
        snippet.exit += delta
        return result

    def load_text(self, text: str) -> None:
        self.cancel_snippet()
        super().load_text(text)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if self.read_only and action in {"undo", "redo"}:
            return False
        return super().check_action(action, parameters)

    def undo(self) -> None:
        self.cancel_snippet()
        super().undo()

    def redo(self) -> None:
        self.cancel_snippet()
        super().redo()

    def on_blur(self, event: events.Blur) -> None:
        self.cancel_snippet()

    def _ends_with_statement_terminator(self, row: int, column: int) -> bool:
        return False

    def on_key(self, event: events.Key) -> None:
        if self.owns_snippet_key(event.key):
            event.stop()
            event.prevent_default()
            self._step_snippet(key_identity(event.key))
            return
        if event.key == "enter" and not self.read_only:
            row, column = min(self.selection)
            if indent := _LEADING_INDENT.match(self.document[row], 0, column):
                if not self._ends_with_statement_terminator(row, column):
                    event.stop()
                    event.prevent_default()
                    self._replace_via_keyboard("\n" + indent[0], *self.selection)

    def action_copy(self) -> None:
        if self.screen.selections:
            # A Screen selection on a Static text surface is strictly newer than any
            # TextArea selection (which clears Screen selections on change).
            raise SkipAction()
        super().action_copy()

    def shift_select_mouse_down(self, event: events.MouseEvent) -> bool:
        target = self.get_target_document_location(event)
        self._selecting = True
        self.selection = Selection(self.selection.start, target)
        self.check_snippet_selection()
        self.capture_mouse()
        self._pause_blink(visible=False)
        self.history.checkpoint()
        return True

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button != 1 or not event.shift or event.ctrl or event.meta:
            return
        event.prevent_default()
        self.shift_select_mouse_down(event)

    def on_click(self, event: events.Click) -> None:
        if event.button != 1 or event.chain not in (2, 3) or event.shift or event.ctrl or event.meta:
            return
        offset = event.get_content_offset(self)
        if offset is None or offset.x < self.gutter_width or offset.y + self.scroll_offset.y >= self.wrapped_document.height:
            return
        event.prevent_default()
        event.stop()
        if not self.selection.is_empty:
            return  # A release after a drag is also a Click; keep the dragged range.

        # TextArea's mouse-down already mapped the clicked cell through tabs,
        # wrapping, scrolling and folds to this document location.
        row, column = self.cursor_location
        if event.chain == 3:
            self.select_line(row)
            return
        line = self.document[row]
        if column == len(line) or line[column].isspace():
            return
        start, end = column, column + 1
        while start and not line[start - 1].isspace():
            start -= 1
        while end < len(line) and not line[end].isspace():
            end += 1
        self.selection = Selection((row, start), (row, end))
        self.record_cursor_width()
