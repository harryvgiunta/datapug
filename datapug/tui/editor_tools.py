"""Local Find/Replace TextArea tools plus project-wide search and reviewed cross-file replace."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
import re
from typing import TYPE_CHECKING

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static, Switch, TextArea
from textual.widgets.option_list import Option
from textual.widgets.text_area import Document, Location, Selection

from datapug.dbt import DbtError, has_query_jinja
from datapug.formatting import DEFAULT_FORMATTING, FormattingProfile
from datapug.project_search import (
    FileSearchResult,
    ProjectSearchPlan,
    apply_project_replace,
    compile_search_pattern,
    search_project,
)

from .dbt_layout import dbt_layout_edits
from .editing import DraftTextArea
from .sql_layout import LayoutEdit, layout_edits

if TYPE_CHECKING:
    from .app import DataPugApp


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


class ProjectSearchScreen(ModalScreen):
    """Project-wide text/regex search and reviewed cross-file replacement."""

    BINDINGS = [
        Binding("escape", "cancel", "Close"),
        Binding("space", "toggle_selected", "Toggle file", show=False),
    ]
    AUTO_FOCUS = "#psearch-query"
    DEFAULT_CSS = """
    ProjectSearchScreen {
        align: center middle;
        background: $background 65%;
    }
    ProjectSearchScreen .dbt-dialog {
        width: 104; max-width: 98%; height: 92%; max-height: 95%;
        border: thick $primary; background: $surface; padding: 1 2;
    }
    ProjectSearchScreen Static { height: auto; margin-bottom: 1; }
    ProjectSearchScreen .dbt-buttons { height: auto; }
    ProjectSearchScreen Button { margin-right: 1; }
    ProjectSearchScreen .psearch-row { height: auto; margin-bottom: 0; }
    ProjectSearchScreen .psearch-row Input { width: 1fr; margin-right: 1; }
    ProjectSearchScreen .psearch-opts { height: 1; margin-bottom: 1; }
    ProjectSearchScreen .psearch-opt-label { width: auto; padding: 0 1; color: $text-muted; }
    ProjectSearchScreen #psearch-body { height: 1fr; min-height: 8; }
    ProjectSearchScreen #psearch-files { width: 38; height: 1fr; margin-right: 1; }
    ProjectSearchScreen #psearch-preview { width: 1fr; height: 1fr; margin-top: 0; }
    ProjectSearchScreen #dbt-message { color: $text-warning; margin-bottom: 0; }
    """

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#dbt-close")
    def _close(self) -> None:
        self.dismiss(None)

    def _message(self, text: str) -> None:
        self.query_one("#dbt-message", Static).update(text)

    def __init__(
        self,
        ide: DataPugApp,
        home: str,
        *,
        initial_query: str = "",
        initial_replacement: str = "",
        regex: bool = False,
        case_sensitive: bool = True,
    ) -> None:
        super().__init__()
        self.ide = ide
        self.home = home
        self.workspace = ide._workspace_key
        self.source = ide.session.source
        self._initial_query = initial_query
        self._initial_replacement = initial_replacement
        self._initial_regex = regex
        self._initial_case = case_sensitive
        self.plan: ProjectSearchPlan | None = None
        self.selected_paths: set[str] = set()
        self.reviewed_paths: set[str] = set()
        self._replace_mode = False
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dbt-dialog"):
            yield Static(f"Project Search & Reviewed Replace · {Path(self.home).name}", markup=False)
            with Horizontal(classes="psearch-row"):
                yield Input(value=self._initial_query, placeholder="Search text or regex", id="psearch-query", compact=True)
                yield Input(value=self._initial_replacement, placeholder="Replace with (optional)", id="psearch-replace", compact=True)
                yield Input(placeholder="File glob (e.g. *.sql, *.yml)", id="psearch-glob", compact=True)
            with Horizontal(classes="psearch-opts"):
                yield Switch(value=self._initial_regex, id="psearch-regex")
                yield Static("Regex", classes="psearch-opt-label", markup=False)
                yield Switch(value=self._initial_case, id="psearch-case")
                yield Static("Case-sensitive", classes="psearch-opt-label", markup=False)
                yield Button("Search", id="psearch-run", variant="primary", compact=True)
                yield Button("Preview Replace", id="psearch-preview-replace", compact=True)
            with Horizontal(id="psearch-body"):
                listing = OptionList(id="psearch-files", markup=False)
                listing.border_title = "Matching files"
                yield listing
                yield DraftTextArea("", read_only=True, soft_wrap=False, id="psearch-preview")
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Open File", id="psearch-open", compact=True, disabled=True)
                yield Button("Toggle File", id="psearch-toggle", compact=True, disabled=True)
                yield Button("Apply Replace", id="psearch-apply", variant="primary", compact=True, disabled=True)
                yield Button("Close", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        if self._initial_query:
            self.call_after_refresh(self._start_search, False)

    def _same_site(self) -> bool:
        ide = self.ide
        return (
            self.is_mounted
            and ide.screen is self
            and not ide._closing
            and ide.session.dbt_enabled
            and ide.session.source is self.source
            and ide._workspace_key == self.workspace == ide.session.source_key()
            and self.home == ide.session.dbt_project_dir
        )

    def _workspace_guards(self) -> tuple[dict[str, str], frozenset[str], dict[str, str]]:
        drafts: dict[str, str] = {}
        dirty: set[str] = set()
        for _, link, state in self.ide._dbt_page_drafts(self.home, all_sources=True):
            path = link["path"]
            drafts[path] = state.authored
            if state.dirty:
                dirty.add(path)
        locked: dict[str, str] = {}
        mgr = self.ide.diff_controller.cached_manager(self.home)
        if mgr is not None:
            for path in mgr.locked_ai_paths():
                locked[path] = mgr.lock_reason(path) or "Locked in AI Review."
            if mgr.mode.value == "BRANCH_COMPARE":
                reason = mgr.lock_reason("") or "Read-only Branch Compare."
                for path in (*drafts.keys(), *(e.path for e in (self.plan.files if self.plan else ()))):
                    locked[path] = reason
        return drafts, frozenset(dirty), locked

    def _start_search(self, replace_preview: bool) -> None:
        if self._busy or not self._same_site():
            return
        query = self.query_one("#psearch-query", Input).value
        replacement = self.query_one("#psearch-replace", Input).value if replace_preview else None
        glob = self.query_one("#psearch-glob", Input).value
        regex = bool(self.query_one("#psearch-regex", Switch).value)
        case_sensitive = bool(self.query_one("#psearch-case", Switch).value)
        if not query:
            self._message("Enter text or a regular expression to search.")
            return
        self._busy = True
        self._replace_mode = replace_preview
        self._set_buttons_busy(True)
        self._message("Previewing cross-file replacements…" if replace_preview else "Searching project files…")
        drafts, dirty, locked = self._workspace_guards()
        mgr = self.ide.diff_controller.cached_manager(self.home)
        branch_locked_reason = (mgr.lock_reason("") if mgr is not None and mgr.mode.value == "BRANCH_COMPARE" else "")

        async def worker() -> None:
            try:
                plan = await asyncio.to_thread(
                    search_project,
                    self.home,
                    query,
                    replacement=replacement,
                    regex=regex,
                    case_sensitive=case_sensitive,
                    include_glob=glob,
                    drafts=drafts,
                    dirty_paths=dirty,
                    locked_paths=locked,
                )
                if branch_locked_reason:
                    plan = ProjectSearchPlan(
                        root=plan.root,
                        query=plan.query,
                        replacement=plan.replacement,
                        regex=plan.regex,
                        case_sensitive=plan.case_sensitive,
                        include_glob=plan.include_glob,
                        files=tuple(
                            FileSearchResult(
                                path=f.path,
                                before=f.before,
                                matches=f.matches,
                                proposed_text=f.proposed_text,
                                dirty=f.dirty,
                                locked=True,
                                lock_reason=branch_locked_reason,
                            )
                            for f in plan.files
                        ),
                        total_matches=plan.total_matches,
                        truncated=plan.truncated,
                    )
                if not self._same_site():
                    return
                self.plan = plan
                self.selected_paths = {f.path for f in plan.replaceable_files}
                self.reviewed_paths.clear()
                self._populate_results()
            except (DbtError, OSError) as exc:
                if self._same_site():
                    self._message(str(exc) if isinstance(exc, DbtError) else "Could not search project files.")
            finally:
                self._busy = False
                if self.is_mounted:
                    self._set_buttons_busy(False)

        self.run_worker(worker(), group="project-search", exclusive=True)

    def _set_buttons_busy(self, busy: bool) -> None:
        self.query_one("#psearch-run", Button).disabled = busy
        self.query_one("#psearch-preview-replace", Button).disabled = busy
        if busy:
            self.query_one("#psearch-apply", Button).disabled = True
            self.query_one("#psearch-open", Button).disabled = True
            self.query_one("#psearch-toggle", Button).disabled = True
        else:
            self._sync_action_buttons()

    def _file_label(self, entry: FileSearchResult) -> str:
        tags: list[str] = []
        if self._replace_mode and entry.proposed_text is not None:
            if entry.dirty:
                tags.append("dirty")
            elif entry.locked:
                tags.append("locked")
            else:
                tags.append("x" if entry.path in self.selected_paths else " ")
        prefix = f"[{tags[0]}] " if tags else ""
        return f"{prefix}{entry.path} ({len(entry.matches)})"

    def _populate_results(self) -> None:
        listing = self.query_one("#psearch-files", OptionList)
        listing.clear_options()
        plan = self.plan
        if plan is None or not plan.files:
            self.query_one("#psearch-preview", TextArea).load_text("")
            self._message("No matching files found.")
            self._sync_action_buttons()
            return
        for entry in plan.files:
            listing.add_option(Option(self._file_label(entry), id=entry.path))
        listing.highlighted = 0
        self._show_entry(plan.files[0])
        suffix = " (truncated)" if plan.truncated else ""
        if self._replace_mode:
            blocked = len(plan.blocked_files)
            msg = (f"{plan.total_matches} match(es) across {len(plan.files)} file(s){suffix} · "
                   f"{len(self.selected_paths)} ready to replace")
            if blocked:
                msg += f" · {blocked} blocked (dirty/locked)"
            self._message(msg)
        else:
            self._message(f"{plan.total_matches} match(es) across {len(plan.files)} file(s){suffix}.")
        self._sync_action_buttons()

    def _current_entry(self) -> FileSearchResult | None:
        plan = self.plan
        listing = self.query_one("#psearch-files", OptionList)
        idx = listing.highlighted
        if plan is None or idx is None or not 0 <= idx < len(plan.files):
            return None
        return plan.files[idx]

    def _show_entry(self, entry: FileSearchResult) -> None:
        preview = self.query_one("#psearch-preview", TextArea)
        if self._replace_mode and entry.proposed_text is not None:
            header = []
            if entry.dirty:
                header.append("BLOCKED: Open dirty draft — save or reload before cross-file replace.\n")
            elif entry.locked:
                header.append(f"BLOCKED: {entry.lock_reason or 'File is locked.'}\n")
            self.reviewed_paths.add(entry.path)
            preview.load_text("".join(header) + (entry.unified_diff() or "No text changes."))
        else:
            lines = [f"{m.line}:{m.column}  {m.line_text}" for m in entry.matches]
            preview.load_text("\n".join(lines))
        self._sync_action_buttons()

    def _sync_action_buttons(self) -> None:
        entry = self._current_entry()
        self.query_one("#psearch-open", Button).disabled = self._busy or entry is None
        can_toggle = bool(self._replace_mode and entry is not None and entry.can_replace)
        self.query_one("#psearch-toggle", Button).disabled = self._busy or not can_toggle
        can_apply = bool(self._replace_mode and self.plan is not None and self.selected_paths)
        self.query_one("#psearch-apply", Button).disabled = self._busy or not can_apply

    @on(OptionList.OptionHighlighted, "#psearch-files")
    def _highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if self.plan and 0 <= event.option_index < len(self.plan.files):
            self._show_entry(self.plan.files[event.option_index])

    @on(OptionList.OptionSelected, "#psearch-files")
    def _open_highlighted(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._open_current()

    @on(Input.Submitted, "#psearch-query")
    @on(Input.Submitted, "#psearch-glob")
    @on(Button.Pressed, "#psearch-run")
    def _run_search(self) -> None:
        self._start_search(False)

    @on(Input.Submitted, "#psearch-replace")
    @on(Button.Pressed, "#psearch-preview-replace")
    def _run_replace_preview(self) -> None:
        self._start_search(True)

    @on(Button.Pressed, "#psearch-open")
    def _open_current(self) -> None:
        entry = self._current_entry()
        if entry is None or not self._same_site():
            return
        row = max(0, entry.matches[0].line - 1) if entry.matches else 0
        self.dismiss(("open", entry.path, row))

    @on(Button.Pressed, "#psearch-toggle")
    def action_toggle_selected(self) -> None:
        entry = self._current_entry()
        if not self._replace_mode or entry is None or not entry.can_replace:
            return
        if entry.path in self.selected_paths:
            self.selected_paths.discard(entry.path)
        else:
            self.selected_paths.add(entry.path)
        listing = self.query_one("#psearch-files", OptionList)
        listing.replace_option_prompt(entry.path, self._file_label(entry))
        self._sync_action_buttons()

    @on(Button.Pressed, "#psearch-apply")
    def _apply(self) -> None:
        plan = self.plan
        if self._busy or plan is None or not self.selected_paths or not self._same_site():
            return
        _, dirty, locked = self._workspace_guards()
        selected = tuple(sorted(self.selected_paths))
        self._busy = True
        self._set_buttons_busy(True)
        try:
            with self.ide.session.guard_dbt_files(self.home, *selected):
                outputs = apply_project_replace(plan, selected, dirty_paths=dirty, locked_paths=locked)
            self.ide._finish_dbt_paths(
                self.home,
                {Path(name): (name, file) for name, file in outputs.items()},
                f"Replaced across {len(outputs)} file(s).",
            )
            self.ide.reconcile_workspace(
                self.home,
                paths=tuple(outputs.keys()),
                refresh_explorer=False,
                invalidate_index=True,
                status_prefix=f"Replaced across {len(outputs)} file(s)",
            )
            self.dismiss(("replaced", tuple(outputs.keys()), 0))
        except (DbtError, OSError, ValueError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else "Could not apply cross-file replacements safely.")
        finally:
            self._busy = False
            if self.is_mounted:
                self._set_buttons_busy(False)
