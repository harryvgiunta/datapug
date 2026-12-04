"""Input conventions shared by the workspace's multiline draft editors."""
from dataclasses import dataclass
import re

from textual import events
from textual.binding import Binding
from textual.widgets import TextArea
from textual.widgets.text_area import Edit, EditResult, Location, Selection


_LEADING_INDENT = re.compile(r"[ \t]+")


@dataclass
class _DedentEdit(Edit):
    selection_after: Selection

    def do(self, text_area: TextArea, record_selection: bool = True) -> EditResult:
        result = super().do(text_area, record_selection)
        # Redo invokes do() again; undo restores Edit's original selection.
        self._updated_selection = self.selection_after
        return result


def dedent_lines(editor: TextArea, indent_size: int) -> None:
    """Move each touched logical line to the previous visual indent stop."""
    if editor.read_only:
        return
    doc = editor.document
    anchor, caret = editor.selection
    (first, _), (last, last_column) = sorted((anchor, caret))
    if last > first and not last_column:
        last -= 1  # A selection ending at the next line's start excludes that line.
    tab_width = editor.indent_width
    start: Location | None = None
    end: Location | None = None
    chunks: list[str] = []
    for row in range(first, last + 1):
        match = _LEADING_INDENT.match(doc.get_line(row))
        if not match:
            continue
        prefix = match[0]
        target = (len(prefix.expandtabs(tab_width)) - 1) // indent_size * indent_size
        keep = target
        padding = 0
        if '\t' in prefix:
            column = 0
            for keep, char in enumerate(prefix):
                following = column + (tab_width - column % tab_width if char == '\t' else 1)
                if following > target:
                    padding = target - column  # The requested stop may split a tab.
                    break
                column = following
        if end is None:
            start = (row, keep)
        else:
            chunks.append(doc.get_text_range(end, (row, keep)))
        if padding:
            chunks.append(' ' * padding)
        end = (row, len(prefix))
        if anchor[0] == row and anchor[1] > keep:
            anchor = (row, keep + padding + max(0, anchor[1] - len(prefix)))
        if caret[0] == row and caret[1] > keep:
            caret = (row, keep + padding + max(0, caret[1] - len(prefix)))
    if start is not None and end is not None:
        editor.history.checkpoint()
        editor.edit(_DedentEdit(''.join(chunks), start, end, False, Selection(anchor, caret)))
        editor.history.checkpoint()


class DraftTextArea(TextArea):
    BINDINGS = [
        Binding("ctrl+a", "select_all", "Select all text", show=False),
        # Some macOS terminals send Esc-b / Esc-f for Option+Left / Right.
        Binding("alt+left,alt+b", "cursor_word_left", "Previous word", show=False, priority=True),
        Binding("alt+right,alt+f", "cursor_word_right", "Next word", show=False, priority=True),
        Binding("alt+up", "cursor_page_up", "Page up", show=False),
        Binding("alt+down", "cursor_page_down", "Page down", show=False),
    ]

    def on_key(self, event: events.Key) -> None:
        if event.key == "enter" and not self.read_only:
            row, column = min(self.selection)
            if indent := _LEADING_INDENT.match(self.document[row], 0, column):
                event.stop()
                event.prevent_default()
                self._replace_via_keyboard("\n" + indent[0], *self.selection)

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
