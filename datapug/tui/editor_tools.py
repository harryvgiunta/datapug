"""Local, draft-only TextArea tools. No Session, database or persistence dependencies."""
from __future__ import annotations

from collections.abc import Callable

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static, TextArea
from textual.widgets.text_area import Document, Location, Selection

from datapug.dbt import has_query_jinja
from datapug.formatting import DEFAULT_FORMATTING, FormattingProfile

from .dbt_layout import dbt_layout_edits
from .sql_layout import LayoutEdit, layout_edits


def _mapped(index: int, edits: list[LayoutEdit]) -> int:
    delta = 0
    for edit in edits:
        if index < edit.start:
            break
        if index < edit.end:
            return edit.start + delta + min(index - edit.start, len(edit.replacement))
        delta += len(edit.replacement) - (edit.end - edit.start)
    return index + delta


def format_editor(editor: TextArea, dialect: str, profile: FormattingProfile = DEFAULT_FORMATTING,
                  *, dbt_template: bool = False, strict: bool = False) -> bool:
    """Format the selection (or document) in one undo step, retaining caret/selection."""
    if editor.read_only or getattr(editor, "diff_lock_reason", ""):
        return False
    doc = editor.document
    assert isinstance(doc, Document)
    anchor, caret = (doc.get_index_from_location(loc) for loc in editor.selection)
    text = editor.text
    start, end = sorted((anchor, caret)) if anchor != caret else (0, len(text))
    templated = dbt_template or has_query_jinja(text, dialect=dialect)
    plan = dbt_layout_edits if templated else layout_edits
    edits = list(plan(text, dialect, start, end, profile, strict=strict))
    if not edits:
        return False
    pos = edits[0].start
    chunks: list[str] = []
    for edit in edits:
        chunks.extend((text[pos:edit.start], edit.replacement))
        pos = edit.end
    first = doc.get_location_from_index(edits[0].start)
    last = doc.get_location_from_index(pos)
    editor.history.checkpoint()
    editor.replace("".join(chunks), first, last, maintain_selection_offset=False)
    editor.selection = Selection(*(doc.get_location_from_index(_mapped(i, edits)) for i in (anchor, caret)))
    editor.history.checkpoint()
    return True


Reveal = Callable[[TextArea, Location, Location], None]


class FindBar(Horizontal):
    """Mount once outside the editor pane. The host supplies the active SQL editor.

    Call open(editor) for Ctrl+F, open(editor, from_toolbar=True) for a button,
    and close(restore_focus=False) on document/page/source switches. Optional
    reveal(editor, start, end) must synchronously unfold the hit before navigation.
    """

    BINDINGS = [
        Binding("shift+enter,shift+f3", "previous", "Previous match", show=False, id="find_previous"),
        Binding("f3", "next", "Next match", show=False, id="find_next"),
        Binding("tab", "cycle_control(False)", "Next find control", show=False),
        Binding("shift+tab", "cycle_control(True)", "Previous find control", show=False),
        Binding("escape", "dismiss", "Close find", show=False, priority=True, id="find_close"),
    ]
    DEFAULT_CSS = """
    FindBar { display: none; height: auto; }
    FindBar > Vertical { width: auto; height: auto; }
    FindBar #find-fields { width: 1fr; }
    FindBar Horizontal { width: auto; height: 1; }
    FindBar Input { width: 1fr; height: 1; border: none; padding: 0 1; }
    FindBar Button { width: auto; min-width: 4; height: 1; padding: 0 1; }
    FindBar Static { width: auto; padding: 0 1; }
    """

    _editor: TextArea | None = None
    _reveal: Reveal | None = None
    _anchor = 0

    def compose(self) -> ComposeResult:
        with Vertical(id="find-fields"):
            yield Input(placeholder="Find literal text", id="find-query", compact=True)
            yield Input(placeholder="Replace with", id="find-replacement", compact=True,
                        tooltip="Enter to replace the selected match; leave empty to delete it")
        with Vertical():
            with Horizontal():
                yield Static("", id="find-status")
                yield Button("Prev", id="find-prev", compact=True)
                yield Button("Next", id="find-next", compact=True)
                yield Button("Close", id="find-close", compact=True)
            with Horizontal(id="find-replace-actions"):
                yield Button("Replace", id="find-replace", compact=True)
                yield Button("Replace All", id="find-replace-all", compact=True)

    def _available(self, editor: TextArea) -> bool:
        return (self.is_mounted and editor.is_mounted and self.screen is self.app.screen
                and editor.screen is self.screen and not isinstance(self.screen, ModalScreen)
                and editor.focusable and all(node.display for node in editor.ancestors_with_self))

    def open(self, editor: TextArea, *, reveal: Reveal | None = None, from_toolbar: bool = False) -> bool:
        if not self._available(editor):
            return False
        if not (from_toolbar or self.screen.focused is editor or self.has_focus_within):
            return False  # A priority binding must not pull focus out of another input.
        field = self.query_one("#find-query", Input)
        replacement = self.query_one("#find-replacement", Input)
        if editor is not self._editor:
            replacement.value = ""
        replacement.display = self.query_one("#find-replace-actions").display = not editor.read_only
        if editor is not self._editor or not self.has_focus_within:
            doc = editor.document
            assert isinstance(doc, Document)
            self._anchor = doc.get_index_from_location(min(editor.selection))
            selected = editor.selected_text
            field.value = selected if len(selected) <= 512 and not any(c in selected for c in "\r\n") else ""
        self._editor, self._reveal = editor, reveal
        self.display = True
        self.screen.set_focus(field)
        field.action_select_all()
        self._search(initial=True)
        return True

    def close(self, restore_focus: bool = True) -> None:
        editor = self._editor
        self._editor = self._reveal = None
        self.display = False
        if self.is_mounted:
            self.query_one("#find-query", Input).value = ""
            self.query_one("#find-replacement", Input).value = ""
        if restore_focus and editor is not None and self._available(editor):
            self.screen.set_focus(editor)

    def _search(self, *, previous: bool = False, initial: bool = False, wrap: bool = True) -> None:
        editor = self._editor
        if editor is None or not self._available(editor) or not self.has_focus_within:
            return
        needle = self.query_one("#find-query", Input).value
        status = self.query_one("#find-status", Static)
        if not needle:
            status.update("")
            return
        doc = editor.document
        assert isinstance(doc, Document)
        text = editor.text
        if initial:
            origin = self._anchor
        else:
            location = min(editor.selection) if previous else max(editor.selection)
            origin = doc.get_index_from_location(location)
        hit = text.rfind(needle, 0, origin) if previous else text.find(needle, origin)
        wrapped = hit == -1 and wrap
        if wrapped:
            hit = text.rfind(needle) if previous else text.find(needle)
        if hit == -1:
            status.update("No match" if wrap else "No next match")
            return
        start = doc.get_location_from_index(hit)
        end = doc.get_location_from_index(hit + len(needle))
        if self._reveal is not None:
            self._reveal(editor, start, end)
        editor.selection = Selection(start, end)
        editor.scroll_cursor_visible(center=True, animate=False)
        status.update("Wrapped" if wrapped else "Match")

    def _replace(self, *, replace_all: bool = False) -> None:
        editor = self._editor
        if editor is None or editor.read_only or not self._available(editor) or not self.has_focus_within:
            return
        needle = self.query_one("#find-query", Input).value
        if not needle:
            return
        replacement = self.query_one("#find-replacement", Input).value
        status = self.query_one("#find-status", Static)
        count = 0
        if replace_all:
            text = editor.text
            first = text.find(needle)
            if first < 0:
                status.update("No match")
                return
            if replacement == needle:
                status.update("Unchanged")
                return
            last = text.rfind(needle) + len(needle)
            doc = editor.document
            assert isinstance(doc, Document)
            start, end = doc.get_location_from_index(first), doc.get_location_from_index(last)
            span = text[first:last]
            count = span.count(needle)
            insert = span.replace(needle, replacement)
        else:
            if editor.selected_text != needle:
                return  # The last match may have been replaced or the query changed.
            start, end = sorted(editor.selection)
            insert = replacement

        if replace_all or replacement != needle:
            editor.history.checkpoint()
            editor.replace(insert, start, end, maintain_selection_offset=False)
            editor.history.checkpoint()
        else:
            editor.move_cursor(end)
        if replace_all:
            editor.move_cursor(start)
            status.update(f"Replaced {count}")
        else:
            # Never wrap into inserted text while repeatedly pressing Replace.
            self._search(wrap=False)

    @on(Input.Changed)
    def _changed(self, event: Input.Changed) -> None:
        event.stop()
        if event.input.id == "find-query" and event.value == event.input.value:
            self._search(initial=True)

    @on(Input.Submitted)
    def _submitted(self, event: Input.Submitted) -> None:
        event.stop()
        if event.input.id == "find-replacement":
            self._replace()
        else:
            self.action_next()

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        event.stop()
        if self._editor is None or not self.has_focus_within:
            return
        if event.button.id == "find-close":
            self.close()
        elif event.button.id in {"find-replace", "find-replace-all"}:
            self._replace(replace_all=event.button.id == "find-replace-all")
            self.screen.set_focus(self.query_one("#find-replacement", Input))
        else:
            self._search(previous=event.button.id == "find-prev")
            self.screen.set_focus(self.query_one("#find-query", Input))

    def action_cycle_control(self, previous: bool) -> None:
        move = self.screen.focus_previous if previous else self.screen.focus_next
        move("FindBar Input, FindBar Button")

    def action_next(self) -> None:
        self._search()

    def action_previous(self) -> None:
        self._search(previous=True)

    def action_dismiss(self) -> None:
        self.close()
