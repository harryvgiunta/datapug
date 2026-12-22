"""Local Find/Replace and formatting TextArea tools."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static, Switch, TextArea
from textual.widgets.option_list import Option
from textual.widgets.text_area import Document, Location, Selection

from datapug.extensions import get_dbt_extension
from datapug.formatting import DEFAULT_FORMATTING, FormattingProfile
from datapug.fs import ProjectError as DbtError
from datapug.sql import has_query_jinja

from .editing import DraftTextArea
from .sql_layout import LayoutEdit, layout_edits

if TYPE_CHECKING:
    from .app import DataPugApp


def compile_search_pattern(query: str, *, regex: bool = False, case_sensitive: bool = True) -> re.Pattern[str]:
    if not query:
        raise DbtError("Enter text or a regular expression to search.")
    flags = 0 if case_sensitive else re.IGNORECASE
    if not regex:
        return re.compile(re.escape(query), flags)
    try:
        return re.compile(query, flags)
    except re.error as exc:
        raise DbtError(f"Invalid regular expression: {exc}") from None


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
    if templated:
        dbt_ext = get_dbt_extension()
        plan = dbt_ext.dbt_layout_edits if dbt_ext is not None else layout_edits
    else:
        plan = layout_edits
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
ProjectSearchTrigger = Callable[[str, str, bool, bool], None]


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
    FindBar Button.active-toggle { background: $primary 35%; text-style: bold; }
    FindBar Static { width: auto; padding: 0 1; }
    """

    _editor: TextArea | None = None
    _reveal: Reveal | None = None
    _project_trigger: ProjectSearchTrigger | None = None
    _anchor = 0
    _regex = False
    _case_sensitive = True

    def compose(self) -> ComposeResult:
        with Vertical(id="find-fields"):
            yield Input(placeholder="Find literal text", id="find-query", compact=True)
            yield Input(placeholder="Replace with", id="find-replacement", compact=True,
                        tooltip="Enter to replace the selected match; leave empty to delete it")
        with Vertical():
            with Horizontal():
                yield Static("", id="find-status")
                yield Button(".*", id="find-regex", compact=True, tooltip="Toggle regular expression search")
                yield Button("Aa", id="find-case", compact=True, classes="active-toggle",
                             tooltip="Toggle case-sensitive search")
                yield Button("Prev", id="find-prev", compact=True)
                yield Button("Next", id="find-next", compact=True)
                project_btn = Button("Project…", id="find-project", compact=True,
                                     tooltip="Search and reviewed replace across the whole project")
                project_btn.display = False
                yield project_btn
                yield Button("Close", id="find-close", compact=True)
            with Horizontal(id="find-replace-actions"):
                yield Button("Replace", id="find-replace", compact=True)
                yield Button("Replace All", id="find-replace-all", compact=True)

    def _available(self, editor: TextArea) -> bool:
        return (self.is_mounted and editor.is_mounted and self.screen is self.app.screen
                and editor.screen is self.screen and not isinstance(self.screen, ModalScreen)
                and editor.focusable and all(node.display for node in editor.ancestors_with_self))

    @staticmethod
    def _is_locked(editor: TextArea) -> bool:
        return bool(editor.read_only or getattr(editor, "diff_lock_reason", ""))

    def _sync_mode_buttons(self) -> None:
        regex_btn = self.query_one("#find-regex", Button)
        case_btn = self.query_one("#find-case", Button)
        regex_btn.set_class(self._regex, "active-toggle")
        case_btn.set_class(self._case_sensitive, "active-toggle")
        self.query_one("#find-query", Input).placeholder = (
            "Find regex pattern" if self._regex else "Find literal text"
        )

    def open(
        self,
        editor: TextArea,
        *,
        reveal: Reveal | None = None,
        from_toolbar: bool = False,
        on_project_search: ProjectSearchTrigger | None = None,
    ) -> bool:
        if not self._available(editor):
            return False
        if not (from_toolbar or self.screen.focused is editor or self.has_focus_within):
            return False  # A priority binding must not pull focus out of another input.
        field = self.query_one("#find-query", Input)
        replacement = self.query_one("#find-replacement", Input)
        if editor is not self._editor:
            replacement.value = ""
        can_edit = not self._is_locked(editor)
        replacement.display = self.query_one("#find-replace-actions").display = can_edit
        self._project_trigger = on_project_search
        self.query_one("#find-project", Button).display = on_project_search is not None
        if editor is not self._editor or not self.has_focus_within:
            doc = editor.document
            assert isinstance(doc, Document)
            self._anchor = doc.get_index_from_location(min(editor.selection))
            selected = editor.selected_text
            field.value = selected if len(selected) <= 512 and not any(c in selected for c in "\r\n") else ""
        self._editor, self._reveal = editor, reveal
        self._sync_mode_buttons()
        self.display = True
        self.screen.set_focus(field)
        field.action_select_all()
        self._search(initial=True)
        return True

    def close(self, restore_focus: bool = True) -> None:
        editor = self._editor
        self._editor = self._reveal = self._project_trigger = None
        self.display = False
        if self.is_mounted:
            self.query_one("#find-query", Input).value = ""
            self.query_one("#find-replacement", Input).value = ""
        if restore_focus and editor is not None and self._available(editor):
            self.screen.set_focus(editor)

    def _find_match(self, text: str, needle: str, origin: int, *, previous: bool, wrap: bool) -> tuple[int, int, bool] | None:
        if not self._regex and self._case_sensitive:
            hit = text.rfind(needle, 0, origin) if previous else text.find(needle, origin)
            wrapped = hit == -1 and wrap
            if wrapped:
                hit = text.rfind(needle) if previous else text.find(needle)
            return None if hit == -1 else (hit, hit + len(needle), wrapped)
        pattern = compile_search_pattern(needle, regex=self._regex, case_sensitive=self._case_sensitive)
        matches = list(pattern.finditer(text))
        if not matches:
            return None
        if previous:
            candidate = next((m for m in reversed(matches) if m.end() <= origin), None)
            if candidate is not None:
                return candidate.start(), candidate.end(), False
            if wrap:
                last = matches[-1]
                return last.start(), last.end(), True
            return None
        candidate = next((m for m in matches if m.start() >= origin), None)
        if candidate is not None:
            return candidate.start(), candidate.end(), False
        if wrap:
            first = matches[0]
            return first.start(), first.end(), True
        return None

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
        try:
            found = self._find_match(text, needle, origin, previous=previous, wrap=wrap)
        except DbtError:
            status.update("Bad regex")
            return
        if found is None:
            status.update("No match" if wrap else "No next match")
            return
        hit_start, hit_end, wrapped = found
        start = doc.get_location_from_index(hit_start)
        end = doc.get_location_from_index(hit_end)
        if self._reveal is not None:
            self._reveal(editor, start, end)
        editor.selection = Selection(start, end)
        editor.scroll_cursor_visible(center=True, animate=False)
        status.update("Wrapped" if wrapped else "Match")

    def _replace(self, *, replace_all: bool = False) -> None:
        editor = self._editor
        if editor is None or self._is_locked(editor) or not self._available(editor) or not self.has_focus_within:
            return
        needle = self.query_one("#find-query", Input).value
        if not needle:
            return
        replacement = self.query_one("#find-replacement", Input).value
        status = self.query_one("#find-status", Static)
        count = 0
        if not self._regex and self._case_sensitive:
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
            changed = replace_all or replacement != needle
        else:
            try:
                pattern = compile_search_pattern(needle, regex=self._regex, case_sensitive=self._case_sensitive)
            except DbtError:
                status.update("Bad regex")
                return
            if replace_all:
                text = editor.text
                matches = list(pattern.finditer(text))
                if not matches:
                    status.update("No match")
                    return
                first, last = matches[0].start(), matches[-1].end()
                span = text[first:last]
                try:
                    if self._regex:
                        insert, count = pattern.subn(replacement, span)
                    else:
                        insert, count = pattern.subn(lambda _m: replacement, span)
                except re.error:
                    status.update("Bad replace")
                    return
                if insert == span:
                    status.update("Unchanged")
                    return
                doc = editor.document
                assert isinstance(doc, Document)
                start, end = doc.get_location_from_index(first), doc.get_location_from_index(last)
                changed = True
            else:
                selected = editor.selected_text
                hit = pattern.fullmatch(selected)
                if hit is None:
                    return
                start, end = sorted(editor.selection)
                try:
                    insert = hit.expand(replacement) if self._regex else replacement
                except re.error:
                    status.update("Bad replace")
                    return
                changed = insert != selected

        if changed:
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
        bid = event.button.id
        if bid == "find-close":
            self.close()
        elif bid == "find-regex":
            self._regex = not self._regex
            self._sync_mode_buttons()
            self._search(initial=True)
            self.screen.set_focus(self.query_one("#find-query", Input))
        elif bid == "find-case":
            self._case_sensitive = not self._case_sensitive
            self._sync_mode_buttons()
            self._search(initial=True)
            self.screen.set_focus(self.query_one("#find-query", Input))
        elif bid == "find-project":
            trigger = self._project_trigger
            query = self.query_one("#find-query", Input).value
            replacement = self.query_one("#find-replacement", Input).value
            regex, case_sensitive = self._regex, self._case_sensitive
            self.close(restore_focus=False)
            if trigger is not None:
                trigger(query, replacement, regex, case_sensitive)
        elif bid in {"find-replace", "find-replace-all"}:
            self._replace(replace_all=bid == "find-replace-all")
            self.screen.set_focus(self.query_one("#find-replacement", Input))
        else:
            self._search(previous=bid == "find-prev")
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
