"""Native SQL editing, lexical colors and inline section folding."""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from operator import attrgetter
import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from rich.segment import Segment
from rich.cells import cell_len
from rich.style import Style
from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.color import Color
from textual.containers import VerticalScroll
from textual.geometry import Offset, Region, Size, Spacing
from textual.message import Message
from textual.reactive import reactive
from textual.strip import Strip
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import Static
from textual.widgets.text_area import Edit, EditResult, Location, Selection

from datapug.formatting import FormattingProfile
from datapug.sql import SqlError, Token, _relation_end, _relation_sites, cte_declarations, lex_sql

from datapug.completion.catalog import KEYWORDS
from .dbt_layout import DbtFormatError
from .sql_layout import SqlFormatError
from .diagnostic_style import error_span, supports_undercurl, terminal_strip
from .editor_tools import format_editor
from .editing import DraftTextArea
from .query_folds import FoldedDocument, LineFold, ProjectedNavigator, hidden_lines, line_folds

if TYPE_CHECKING:
    from datapug.dbt_git import InlineChanges
    from datapug.dbt_analysis import Diagnostic, Insight
    from datapug.line_patch import LineHunk, LinePatch

_KEYWORDS = frozenset(word.lower() for word in KEYWORDS)
_CALL_TAIL = re.compile(r"\s*\(")
_MAX_DEFINITION_PREVIEW = 8192
_HUNK_START = attrgetter('start')
_APPLY_LABEL = '[Apply edit]'
_REVIEW_HINT = 'Not written · Alt+J selects the next edit · Alt+A applies the selection'


def _table_offsets(tokens: tuple[Token, ...], dialect: str) -> set[int]:
    """Color written relation heads, not matching spellings elsewhere in SQL."""
    sig = tuple(t for t in tokens if t.kind not in {"whitespace", "comment"})
    offsets = {sig[i].start for i, _ in cte_declarations(sig)}

    def word(i: int) -> str:
        return sig[i].text.upper() if 0 <= i < len(sig) and sig[i].kind == "word" else ""

    def mark(i: int, *, allow_columns: bool = False) -> None:
        if i >= len(sig) or sig[i].kind not in {"word", "quoted_identifier"}:
            return
        end = _relation_end(sig, i)
        if not allow_columns and end < len(sig) and sig[end].text == "(":
            return  # FROM function(...) is a call, unlike INSERT INTO t(col).
        offsets.update(sig[j].start for j in range(i, end, 2))

    # The scoped relation scanner handles native FROM/JOIN/comma sources. For
    # highlighting only, project DELETE/MERGE USING onto the same source scan.
    scan = None
    commands = [""]
    for i, t in enumerate(sig):
        verb = word(i)
        head = not i or sig[i - 1].text in {";", "(", ")"}
        if t.text == "(":
            commands.append("")
        elif t.text == ")" and len(commands) > 1:
            commands.pop()
        elif t.text == ";":
            commands = [""]
        elif head and verb in {"SELECT", "DELETE", "MERGE", "UPDATE", "INSERT", "CREATE", "ALTER"}:
            commands[-1] = verb
        replacement = None
        if head and verb == "MERGE":
            replacement = "SELECT"
        elif (verb == "USING" and commands[-1] in {"MERGE", "DELETE"}
              and i + 1 < len(sig) and sig[i + 1].text != "("):
            replacement = "FROM"
        if replacement:
            if scan is None:
                scan = list(sig)
            scan[i] = Token("word", replacement, t.start, t.end)

        if ((verb == "INTO" and word(i - 1) in {"INSERT", "REPLACE", "MERGE"})
            or (verb == "INTO" and word(i - 3) == "INSERT" and word(i - 2) == "OR")
            or (head and verb in {"UPDATE", "TABLE", "TRUNCATE"})
            or (verb == "REFERENCES" and ("CREATE" in commands or "ALTER" in commands))):
            j = i + 1
            if verb == "UPDATE" and word(j) == "OR" and dialect == "sqlite":
                j += 2
            if verb == "TRUNCATE" and word(j) == "TABLE":
                j += 1
            mark(j + (word(j) == "ONLY"), allow_columns=True)
        elif verb in {"TABLE", "VIEW"}:
            j = i - 1
            while word(j) in {"TEMP", "TEMPORARY", "UNLOGGED", "MATERIALIZED", "VIRTUAL"}:
                j -= 1
            if word(j) == "REPLACE" and word(j - 1) == "OR":
                j -= 2
            if word(j) in {"CREATE", "ALTER", "DROP"}:
                j = i + 1
                if word(j) == "IF":
                    j += 3 if word(j + 1) == "NOT" else 2
                mark(j + (word(j) == "ONLY"), allow_columns=True)
    for i in _relation_sites(sig if scan is None else scan, dialect=dialect):
        if word(i) not in {"VALUES", "ROWS"}:
            mark(i)
    return offsets


class RelationHover(VerticalScroll):
    """Non-focusable field or relation details, with a link for known destinations."""

    can_focus = False
    can_focus_children = False
    DEFAULT_CSS = """
    RelationHover {
        position: absolute;
        layer: overlay;
        display: none;
        background: $surface;
        color: $text;
        border: round $primary;
        padding: 0 1;
        max-height: 18;
        overflow-y: auto;
        overflow-x: hidden;
        scrollbar-size-vertical: 1;
        text-wrap: wrap;
    }
    RelationHover Static { height: auto; }
    RelationHover .definition-link { color: $text-accent; text-style: bold underline; }
    """

    def __init__(self, editor: QueryTextArea) -> None:
        self.editor = editor
        self.insight: Insight | None = None
        self.problem: Diagnostic | None = None
        self._title = Static('', markup=False)
        self._body = Static('', markup=False)
        self._add_source = Static('Add missing source (Alt+Enter)', classes='definition-link', markup=False)
        super().__init__(self._title, self._add_source, self._body, classes='relation-hover')
        self.display = False

    def show(self, insight: Insight | None, x: int, y: int, problem: Diagnostic | None = None) -> bool:
        pane = self.parent
        if not isinstance(pane, Widget):
            return False
        visible = self.editor.content_region.intersection(pane.content_region).intersection(self.screen.region)
        if visible.width < 12 or Offset(x, y) not in visible:
            return False
        below, above = visible.bottom - y - 1, y - visible.y
        available = max(below, above)
        if available < 3:
            return False
        link = (insight is not None and self.editor._feedback_can_open is not None
                and self.editor._feedback_can_open(insight))
        if insight is not None and insight.title:
            title = ('↗ ' if link else '') + insight.title
        elif problem is not None:
            title = f'{problem.source} {problem.severity}'
        else:
            return False
        body = Text()
        if insight is not None and insight.alias and insight.alias_definition is not None:
            document = self.editor._doc()
            a_start, a_end = insight.alias_definition
            if 0 <= a_start < a_end <= len(self.editor.text):
                alias_row = document.get_location_from_index(a_start)[0] + 1
                rel_start, rel_end = insight.alias_relation or insight.alias_definition
                if 0 <= rel_start < rel_end <= len(self.editor.text):
                    snippet = ' '.join(document.get_text_range(
                        document.get_location_from_index(rel_start),
                        document.get_location_from_index(min(rel_end, rel_start + 160)),
                    ).split())
                    if len(snippet) > 100:
                        snippet = snippet[:99] + '…'
                else:
                    snippet = insight.alias
                heading = 'Alias' if insight.definition is not None else 'From'
                body.append(f'{heading} (line {alias_row})', style='bold')
                body.append(f'\n{snippet}')
                if (insight.start, insight.end) != insight.alias_definition:
                    body.append('\nCtrl+click to jump to alias definition', style='dim')
        if insight is not None and insight.definition is not None:
            if body:
                body.append('\n\n')
            start, end = insight.definition
            document = self.editor._doc()
            sql = document.get_text_range(document.get_location_from_index(start),
                                          document.get_location_from_index(min(end, start + _MAX_DEFINITION_PREVIEW)))
            body.append('Definition\n', style='bold')
            body.append(sql)
            if end - start > _MAX_DEFINITION_PREVIEW:
                body.append('\nDefinition preview truncated.', style='italic')
            if insight.fields:
                body.append('\n\nInferred output columns', style='bold')
        datatype = self.editor.get_component_rich_style('query--datatype', partial=True)
        if insight is not None:
            for field in insight.fields:
                if body:
                    body.append('\n')
                body.append(field.name, style='bold')
                if field.type:
                    body.append(': ')
                    body.append(field.type, style=datatype)
                elif insight.definition is not None:
                    body.append(': unknown type', style='dim')
        if insight is not None and insight.note:
            if body:
                body.append('\n')
            body.append(insight.note, style='italic')
        if problem is not None:
            reason = Text(f'{problem.source} {problem.severity}: ' if insight and insight.title else '', style='bold')
            reason.append(problem.message)
            if body:
                reason.append('\n\n')
                reason.append_text(body)
            body = reason
        self._add_source.display = (insight is not None and insight.missing_source is not None
                                    and self.editor._feedback_add_source is not None)
        contents = '\n'.join([title, *([str(self._add_source.content)] if self._add_source.display else []), body.plain])
        width = min(78, visible.width, max(24, max(map(cell_len, contents.splitlines()), default=0) + 5))
        lines = len(Text(contents).wrap(self.app.console, max(1, width - 5)))
        height = min(18, available, max(3, lines + 2))
        left = max(visible.x, min(x, visible.right - width))
        top = y + 1 if below >= height else y - height
        self.styles.offset = (left - pane.content_region.x, top - pane.content_region.y)
        self.styles.width = width
        self.styles.height = height
        self._title.update(title)
        self._title.set_class(link, 'definition-link')
        self.problem = problem
        self._body.update(body)
        self.insight = insight
        self.display = True
        self.scroll_home(animate=False, immediate=True, force=True)
        return True

    def on_enter(self, event: events.Enter) -> None:
        self.editor._cancel_hover_leave()
        self.editor._cancel_hover_show()

    def on_leave(self, event: events.Leave) -> None:
        # Leave bubbles from the body and scrollbar as well as the border.
        self.editor._schedule_hover_leave()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        event.stop()  # Don't select SQL or focus another widget from the overlay.

    def on_click(self, event: events.Click) -> None:
        event.stop()
        if event.widget is self._title and self.insight is not None and self._title.has_class('definition-link'):
            self.editor._open_hover_definition(self.insight)
        elif event.widget is self._add_source and self._add_source.display:
            self.editor.action_add_missing_source()


def _mark_span(line: Text, start: int, end: int, style: Style) -> None:
    if start == end:
        if start == len(line):
            line.append("▏", style)  # EOF/EOL is an insertion point, not the preceding token.
            return
        end += 1
    line.stylize(style, start, end)


class QueryTextArea(DraftTextArea):
    """SQL editor; caret, selection, wrapping and undo remain TextArea's."""

    BINDINGS = [Binding("shift+f7", "toggle_fold", "Toggle section at caret", show=False, id="editor_toggle_fold"),
                Binding("alt+enter", "add_missing_source", "Add missing source", show=False, priority=True, id="editor_add_missing_source"),
                Binding("alt+j", "next_change", "Next proposed change", priority=True, id="editor_next_change"),
                Binding("escape", "leave_proposal", "Skip for now", show=False),
                Binding("alt+a", "apply_change", "Apply selected change", priority=True, id="editor_apply_change")]

    class ApplyHunk(Message):
        def __init__(self, editor: QueryTextArea, patch: LinePatch, hunk: LineHunk) -> None:
            super().__init__()
            self.editor = editor
            self.patch = patch
            self.hunk = hunk

    class FoldsChanged(Message):
        """Visual positions changed without an edit to SQL."""

    class DefinitionRequested(Message):
        def __init__(self, offset: int) -> None:
            super().__init__()
            self.offset = offset

    class LockedEditAttempted(Message):
        def __init__(self, editor: QueryTextArea, reason: str) -> None:
            super().__init__()
            self.editor = editor
            self.reason = reason

        @property
        def control(self) -> QueryTextArea:
            return self.editor

    file_format = reactive("sql")
    dbt_template = False
    dialect = reactive("postgres")
    _FORMAT_DELAY = 0.4
    _HOVER_SHOW_DELAY = 0.5

    def __init__(
        self, *args, dialect: str = "postgres",
        formatting_profile: Callable[[str], FormattingProfile] | None = None, **kwargs,
    ) -> None:
        self._formatting_profile = formatting_profile
        self._auto_format_timer: Timer | None = None
        self.user_edit_serial = 0
        self.programmatic_edit_serial = 0
        self.document_load_serial = 0
        self.undo_revision = -1
        self.selection_revision = 0
        self._syntax_revision = 0
        self._highlighted_parentheses: tuple[Location, Location] | None = None
        self._highlighted_alias_spans: tuple[tuple[int, int, int], ...] = ()
        self._defer_cursor_scroll = False
        self._fold_regions: dict[int, LineFold] | None = None
        self._inline_diff: InlineChanges | None = None
        self._pending_patch: LinePatch | None = None
        self.leave_proposal: Callable[[], None] | None = None
        self.review_selection: Callable[[int], None] | None = None
        self._diff_lock_reason = ""
        self._selected_change: int | None = None
        self._pressed_hunk: LineHunk | None = None
        self._run_span: tuple[Location, Location, bool] | None = None
        self._collapsed: set[int] = set()
        self._undercurl = False
        self._dbt_feedback_revision = -1
        self._dbt_marks: dict[int, list[tuple[int, int, str]]] = {}
        self._dbt_line_starts = [0]
        self._dbt_diagnostics: tuple[Diagnostic, ...] = ()
        self._dbt_insights: tuple[Insight, ...] = ()
        self._feedback_hover: RelationHover | None = None
        self._feedback_can_open: Callable[[Insight], bool] | None = None
        self._feedback_navigate: Callable[[Insight], None] | None = None
        self._feedback_add_source: Callable[[Insight], None] | None = None
        self._feedback_pinned = False
        self._hover_leave_timer: Timer | None = None
        self._hover_show_timer: Timer | None = None
        self._pending_hover: tuple[int, Insight | None, Diagnostic | None, int, int] | None = None
        super().__init__(*args, **kwargs)
        self.dialect = dialect

    @property
    def _folded(self) -> FoldedDocument:
        assert isinstance(self.wrapped_document, FoldedDocument)
        return self.wrapped_document

    async def on_mount(self) -> None:  # pyright: ignore[reportIncompatibleMethodOverride]
        self._undercurl = supports_undercurl(self.app)
        if isinstance(self.parent, Widget):
            self._feedback_hover = RelationHover(self)
            await self.parent.mount(self._feedback_hover)

    def on_blur(self, event: events.Blur) -> None:
        self._cancel_auto_format()
        self.dismiss_feedback_hover()
        # Keep the selected hunk while the user moves between editor and strip.
        if self.review_selection is None:
            self._select_change(None)

    def on_leave(self, event: events.Leave) -> None:
        if event.node is self:
            self._cancel_hover_show()
            self._schedule_hover_leave()

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if round(old_value) != round(new_value):
            self._cancel_hover_show()
            if not self._feedback_pinned:
                self._hide_feedback_hover()

    def watch_scroll_x(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_x(old_value, new_value)
        if round(old_value) != round(new_value):
            self._cancel_hover_show()
            if not self._feedback_pinned:
                self._hide_feedback_hover()

    def _cancel_hover_show(self) -> None:
        self._pending_hover = None
        if self._hover_show_timer is not None:
            self._hover_show_timer.stop()
            self._hover_show_timer = None

    def _schedule_hover_show(
        self, insight: Insight | None, problem: Diagnostic | None, x: int, y: int,
    ) -> None:
        self._cancel_hover_show()
        self._pending_hover = (self._syntax_revision, insight, problem, x, y)
        self._hover_show_timer = self.set_timer(self._HOVER_SHOW_DELAY, self._hover_show)

    def _hover_show(self) -> None:
        self._hover_show_timer = None
        pending, self._pending_hover = self._pending_hover, None
        if pending is None or not self.is_mounted or not self.has_focus or self._feedback_pinned or self._selecting:
            return
        revision, insight, problem, x, y = pending
        if self._dbt_feedback_revision != self._syntax_revision or revision != self._syntax_revision:
            return
        if self.app.mouse_over is not self:
            return
        popup = self._feedback_hover
        if popup is None:
            return
        self._cancel_hover_leave()
        if not ((popup.display and popup.insight == insight and popup.problem == problem)
                or popup.show(insight, x, y, problem)):
            self._hide_feedback_hover()
        self.tooltip = Text(problem.message) if problem is not None and not popup.display else None

    def _cancel_hover_leave(self) -> None:
        if self._hover_leave_timer is not None:
            self._hover_leave_timer.stop()
            self._hover_leave_timer = None

    def _schedule_hover_leave(self, *, reset: bool = True) -> None:
        if not self._feedback_pinned and self._feedback_hover is not None and self._feedback_hover.display:
            if not reset and self._hover_leave_timer is not None:
                return
            self._cancel_hover_leave()
            self._hover_leave_timer = self.set_timer(0.22, self._hover_left)

    def _hide_feedback_hover(self) -> bool:
        self._feedback_pinned = False
        popup = self._feedback_hover
        if popup is None or not popup.display:
            return False
        popup.display = False
        popup.insight = None
        popup.problem = None
        return True

    def _hover_left(self) -> None:
        self._hover_leave_timer = None
        popup = self._feedback_hover
        if popup is not None:
            pointer = self.app.mouse_over
            if pointer is popup or pointer is not None and popup in pointer.ancestors:
                return
        self._hide_feedback_hover()

    def dismiss_feedback_hover(self) -> bool:
        self._cancel_hover_leave()
        self._cancel_hover_show()
        return self._hide_feedback_hover()

    @property
    def scrollable_feedback(self) -> RelationHover | None:
        popup = self._feedback_hover
        if popup is not None and popup.display and popup.max_scroll_y > 0:
            return popup
        return None

    def _open_hover_definition(self, insight: Insight) -> None:
        popup = self._feedback_hover
        navigate = self._feedback_navigate
        if (popup is not None and popup.display and popup.insight is insight and navigate is not None
                and self._dbt_feedback_revision == self._syntax_revision):
            self.dismiss_feedback_hover()
            navigate(insight)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == 'leave_proposal':
            return self._pending_patch is not None and self.leave_proposal is not None
        if action == 'next_change':
            return self._pending_patch is not None
        if action == 'apply_change':
            return self._selected_change is not None
        if action == 'add_missing_source':
            popup = self._feedback_hover
            return bool(popup is not None and popup.display and popup._add_source.display)
        return super().check_action(action, parameters)

    def action_add_missing_source(self) -> None:
        popup = self._feedback_hover
        if (popup is not None and popup.display and popup._add_source.display and popup.insight is not None
                and self._feedback_add_source is not None and self._dbt_feedback_revision == self._syntax_revision):
            insight = popup.insight
            self.dismiss_feedback_hover()
            self._feedback_add_source(insight)

    def reveal_relation_definition(self, definition: tuple[int, int]) -> None:
        start, end = definition
        location = self._doc().get_location_from_index(start)
        if self._collapsed:
            last_row = self._doc().get_location_from_index(end - 1)[0]
            self._set_collapsed({row for row in self._collapsed
                                 if row > last_row or self._sections()[row].stop <= location[0]})
        self.focus(scroll_visible=False)
        self.move_cursor(location, center=True)

    def load_text(self, text: str) -> None:
        self.document_load_serial += 1
        super().load_text(text)

    def _set_document(self, text: str, language: str | None) -> None:
        self._collapsed.clear()
        self._fold_regions = None
        self._inline_diff = None
        self._reset_review(None)
        super()._set_document(text, language)

    def _sections(self) -> dict[int, LineFold]:
        if self._fold_regions is None:
            self._fold_regions = line_folds(self.text, self.dialect) if self.file_format == "sql" else {}
        return self._fold_regions

    def _keep_endpoints(self, rows: set[int], selection: Selection) -> set[int]:
        markers = self._sections()
        return {row for row in rows if not any(row < point[0] < markers[row].stop for point in selection)}

    def action_toggle_folds(self) -> None:
        """Expand all if any section is folded; otherwise collapse all."""
        self._toggle_to(set() if self._collapsed else set(self._sections()))

    def action_toggle_fold(self) -> None:
        row, _ = self.cursor_location
        if row in self._sections():
            self._toggle_to(self._collapsed ^ {row})

    def _toggle_to(self, rows: set[int]) -> None:
        rows = self._reviewable_folds(rows)
        if self.selection.is_empty:
            row, _ = self.cursor_location
            for start, stop in hidden_lines(self._sections(), rows):
                if start <= row < stop:
                    self.move_cursor((start - 1, len(self.document[start - 1])))
                    break
        elif rows:
            # A fold must never change an authored selection, including Run's input.
            rows = self._keep_endpoints(rows, self.selection)
        self._set_collapsed(rows)

    def _set_collapsed(self, rows: set[int]) -> None:
        if rows == self._collapsed:
            return
        self.dismiss_feedback_hover()
        wrapped = self.wrapped_document
        top = wrapped.offset_to_location(Offset(0, self.scroll_offset.y))
        self._collapsed = rows
        self._project_folds()
        if self.is_mounted:
            y = wrapped.location_to_offset(top).y
            self.scroll_to(y=y, animate=False, immediate=True, force=True)
            self.post_message(self.FoldsChanged())

    @property
    def draft_revision(self) -> int:
        return self._syntax_revision

    @property
    def has_run_highlight(self) -> bool:
        return self._run_span is not None

    def clear_run_highlight(self) -> None:
        if self._run_span is not None:
            self._run_span = None
            self._line_cache.clear()
            self.refresh()

    def mark_run_error(self, start: int, end: int, *, exact: bool) -> Location:
        location = self._doc().get_location_from_index(start)
        self._run_span = (location, self._doc().get_location_from_index(end), exact)
        self._line_cache.clear()
        self.refresh()
        return location

    def reveal_run_error(self, *, move_caret: bool = False) -> None:
        if self._run_span is None:
            return
        start, end, exact = self._run_span
        if self._collapsed:
            # Expand only folds hiding the reported token (or the statement start).
            last = end[0] if exact else start[0]
            self._set_collapsed({row for row in self._collapsed
                                 if last <= row or start[0] >= self._sections()[row].stop})
        if move_caret:
            self.focus(scroll_visible=False)
            self.move_cursor(start)
        # Auto-reveal must not change a selection: it is the next Run's input.
        x, y = self.wrapped_document.location_to_offset(start)
        self.scroll_to_region(Region(x, y, 1, 1), spacing=Spacing(right=self.gutter_width),
                              animate=False, center=True, force=True, immediate=True)

    @property
    def pending_patch(self) -> LinePatch | None:
        return self._pending_patch

    def _reset_review(self, patch: LinePatch | None) -> None:
        self._pending_patch = patch
        self._selected_change = None
        self._pressed_hunk = None
        if self.tooltip == _REVIEW_HINT:
            self.tooltip = None
        if self.is_mounted:
            self.refresh_bindings()

    def _reviewable_folds(self, rows: set[int]) -> set[int]:
        patch = self._pending_patch
        if patch is None or not rows:
            return rows
        # Keep every proposed change reachable, including pure insertions.
        markers = self._sections()
        def clear_of_change(row: int) -> bool:
            end = bisect_right(patch.hunks, markers[row].stop - 1, key=_HUNK_START)
            return end == 0 or patch.hunks[end - 1].stop <= row
        return {row for row in rows if clear_of_change(row)}

    def set_pending_patch(self, patch: LinePatch | None) -> None:
        """Display an already validated proposal; Textual may normalize its line endings."""
        if patch is not None and not patch.hunks:
            patch = None
        if patch is self._pending_patch:
            return
        old_gutter = self.gutter_width
        self._reset_review(patch)
        self._collapsed = self._reviewable_folds(self._collapsed)
        self._refresh_overlay(rewrap=self.soft_wrap and self.gutter_width != old_gutter)

    def _select_change(self, index: int | None) -> None:
        if index != self._selected_change:
            self._selected_change = index
            if self.review_selection and self._pending_patch:
                self.review_selection(index or 0)
            self._line_cache.clear()
            self.refresh_bindings()
            self.refresh()

    def action_leave_proposal(self) -> None:
        if self.leave_proposal and self._pending_patch:
            self.leave_proposal()

    def action_next_change(self) -> None:
        patch = self._pending_patch
        if patch is None:
            return
        index = 0 if self._selected_change is None else (self._selected_change + 1) % len(patch.hunks)
        self._select_change(index)
        self.reveal_selected_edit()

    @property
    def selected_edit_index(self) -> int:
        return self._selected_change or 0

    def reveal_selected_edit(self) -> None:
        if self._pending_patch is None:
            return
        index = self.selected_edit_index
        self._select_change(index)
        self.scroll_to_region(Region(0, self._folded.action_y(index), 1, 1),
                              x_axis=False, animate=False, immediate=True, force=True)

    def action_apply_change(self) -> None:
        patch, index = self._pending_patch, self._selected_change
        if patch is not None and index is not None:
            self.post_message(self.ApplyHunk(self, patch, patch.hunks[index]))

    def set_inline_diff(self, changes: InlineChanges | None) -> None:
        if changes == self._inline_diff:
            return
        self._inline_diff = changes
        if self._pending_patch is None:
            self._refresh_overlay()

    @property
    def diff_lock_reason(self) -> str:
        return self._diff_lock_reason

    def set_diff_lock(self, reason: str) -> None:
        if reason == self._diff_lock_reason:
            return
        self._diff_lock_reason = reason
        if self.is_mounted:
            self.set_class(bool(reason), "diff-locked")

    def _visible_height(self) -> int:
        return self.scrollable_content_region.height or self.content_size.height

    def cursor_is_visible(self) -> bool:
        if not self.is_mounted:
            return False
        height = self._visible_height()
        if height <= 0:
            return False
        scroll = self.scroll_offset.y
        cursor_y = self.wrapped_document.location_to_offset(self.cursor_location).y
        return scroll <= cursor_y < scroll + height

    def _scroll_anchor(self) -> tuple[Location, int] | None:
        scroll = self.scroll_offset.y
        if not scroll:
            return None
        wrapped = self.wrapped_document
        anchor = wrapped.offset_to_location(Offset(0, scroll))
        return anchor, wrapped.location_to_offset(anchor).y - scroll

    def _restore_scroll_anchor(self, saved: tuple[Location, int] | None) -> None:
        if saved is None:
            target_y = 0
        else:
            anchor, screen_row = saved
            row = max(0, min(anchor[0], self.document.line_count - 1))
            col = max(0, min(anchor[1], len(self.document[row])))
            new_y = self.wrapped_document.location_to_offset((row, col)).y
            target_y = max(0, min(new_y - screen_row, self.max_scroll_y))
        self.scroll_to(y=target_y, animate=False, immediate=True, force=True)

    def scroll_cursor_visible(self, center: bool = False, animate: bool = False) -> Offset:
        if self._defer_cursor_scroll or not self._has_cursor:
            return Offset(0, 0)
        self._recompute_cursor_offset()
        x, y = self._cursor_offset
        return self.scroll_to_region(
            Region(x, y, width=3, height=1),
            spacing=Spacing(right=self.gutter_width),
            animate=animate,
            force=True,
            center=center,
            immediate=not animate and self.is_mounted and self.scrollable_content_region.height > 0,
        )

    def keep_cursor_visible(self, selection_revision: int) -> None:
        if (self.is_mounted and self._pending_patch is None
                and self.selection_revision == selection_revision):
            self.scroll_cursor_visible()

    def edit(self, edit: Edit) -> EditResult:
        if not self.is_mounted:
            return super().edit(edit)
        saved = self._scroll_anchor() if self._folded.folded else None
        cursor_was_visible = self.cursor_is_visible()
        top_row, bottom_row = edit.top[0], edit.bottom[0]
        previous = self._defer_cursor_scroll
        self._defer_cursor_scroll = True
        try:
            result = super().edit(edit)
        finally:
            self._defer_cursor_scroll = previous
        if saved is not None:
            anchor, screen_row = saved
            row_delta = result.end_location[0] - bottom_row
            if anchor[0] > bottom_row:
                anchor = (anchor[0] + row_delta, anchor[1])
            elif anchor[0] >= top_row:
                anchor = (min(anchor[0], self.document.line_count - 1), 0)
            self._restore_scroll_anchor((anchor, screen_row))
        if not edit.maintain_selection_offset or cursor_was_visible:
            self.scroll_cursor_visible()
        if self.has_focus:
            self.app.cursor_position = self.cursor_screen_offset
        return result

    def _undo_batch(self, edits: Sequence[Edit]) -> None:
        if not self.is_mounted or not edits:
            super()._undo_batch(edits)
            return
        saved = self._scroll_anchor() if self._folded.folded else None
        previous = self._defer_cursor_scroll
        self._defer_cursor_scroll = True
        try:
            super()._undo_batch(edits)
        finally:
            self._defer_cursor_scroll = previous
        if saved is not None:
            self._restore_scroll_anchor(saved)
        self.scroll_cursor_visible()
        if self.has_focus:
            self.app.cursor_position = self.cursor_screen_offset

    def _redo_batch(self, edits: Sequence[Edit]) -> None:
        if not self.is_mounted or not edits:
            super()._redo_batch(edits)
            return
        saved = self._scroll_anchor() if self._folded.folded else None
        previous = self._defer_cursor_scroll
        self._defer_cursor_scroll = True
        try:
            super()._redo_batch(edits)
        finally:
            self._defer_cursor_scroll = previous
        if saved is not None:
            self._restore_scroll_anchor(saved)
        self.scroll_cursor_visible()
        if self.has_focus:
            self.app.cursor_position = self.cursor_screen_offset

    def _refresh_overlay(self, *, rewrap: bool = False) -> None:
        saved = self._scroll_anchor()
        cursor_was_visible = self.cursor_is_visible()
        self.dismiss_feedback_hover()
        self._project_folds(rewrap=rewrap)
        self._restore_scroll_anchor(saved)
        if cursor_was_visible and self._pending_patch is None:
            self.scroll_cursor_visible()
        self.post_message(self.FoldsChanged())

    def _project_folds(self, *, rewrap: bool = False) -> None:
        wrapped = self._folded
        if rewrap:
            wrapped.wrap(self.wrap_width, self.indent_width)
        wrapped.project(hidden_lines(self._sections(), self._collapsed) if self._collapsed else (),
                        self._inline_diff.removed if self._inline_diff else None, self._pending_patch)
        self._line_cache.clear()
        self._refresh_size()
        self._recompute_cursor_offset()
        if self.is_mounted and self.has_focus:
            self.app.cursor_position = self.cursor_screen_offset
        self.refresh()

    def _rewrap_and_refresh_virtual_size(self) -> None:
        if isinstance(self.wrapped_document, FoldedDocument):
            self.wrapped_document.wrap(self.wrap_width, self.indent_width)
        else:
            self.wrapped_document = FoldedDocument(self.document, self.wrap_width, self.indent_width)
            self.navigator = ProjectedNavigator(self.wrapped_document)
        self._project_folds()

    def _refresh_size(self) -> None:
        if not self.soft_wrap and isinstance(self.wrapped_document, FoldedDocument) and self.wrapped_document.folded:
            width, _ = self.document.get_size(self.indent_width)
            width = max(width, self.wrapped_document.ghost_width)
            self.virtual_size = Size(width + self.gutter_width + 1, self.wrapped_document.height)
            self._refresh_scrollbars()
        else:
            super()._refresh_size()

    def watch_dialect(self) -> None:
        self._cancel_auto_format()
        self.dismiss_feedback_hover()
        self._set_collapsed(set())
        self._fold_regions = None
        self._line_cache.clear()
        self.refresh()

    def watch_file_format(self) -> None:
        self._cancel_auto_format()
        self.dismiss_feedback_hover()
        self._set_collapsed(set())
        self._fold_regions = None
        self._line_cache.clear()
        self.tab_behavior = "indent" if self.file_format == "yaml" else "focus"
        self.indent_width = 2 if self.file_format == "yaml" else 4
        self.refresh()

    def set_dbt_feedback(self, diagnostics: tuple[Diagnostic, ...] = (),
                         insights: tuple[Insight, ...] = (), *,
                         can_open: Callable[[Insight], bool] | None = None,
                         navigate: Callable[[Insight], None] | None = None,
                         add_source: Callable[[Insight], None] | None = None) -> None:
        self.dismiss_feedback_hover()
        self._feedback_can_open = can_open
        self._feedback_navigate = navigate
        self._feedback_add_source = add_source
        self._dbt_feedback_revision = self._syntax_revision
        self._dbt_diagnostics = diagnostics
        self._dbt_insights = insights
        self._dbt_marks.clear()
        self._dbt_line_starts = [0]
        if diagnostics:
            lines, newline = self.document.lines, len(self.document.newline)
            for row in range(len(lines) - 1):
                self._dbt_line_starts.append(self._dbt_line_starts[-1] + len(lines[row]) + newline)
            # Offsets are half-open authored character ranges; paint errors over warnings.
            limit = self._dbt_line_starts[-1] + len(lines[-1])
            for problem in sorted(diagnostics, key=lambda item: item.severity != 'warning'):
                if not 0 <= problem.start <= problem.end <= limit:
                    continue
                row, col = self.dbt_diagnostic_location(problem.start)
                last, end = self.dbt_diagnostic_location(problem.end)
                severity = "warning" if problem.severity == "warning" else "error"
                for line in range(row, last + 1):
                    length = len(lines[line])
                    start = min(col, length) if line == row else 0
                    stop = min(end, length) if line == last else length
                    if start < stop or line == row:
                        self._dbt_marks.setdefault(line, []).append((start, stop, severity))
        if self.tooltip is not None:
            self.tooltip = None
        self._line_cache.clear()
        self.refresh()
        if insights and not self.selection.is_empty:
            self.call_after_refresh(self._show_selected_relation, self.selection_revision)

    def dbt_diagnostic_location(self, offset: int) -> Location:
        row = bisect_right(self._dbt_line_starts, offset) - 1
        return row, offset - self._dbt_line_starts[row]

    def _caret_points(self, offset: int) -> tuple[int, ...]:
        # An insertion point after a token can inspect it, but never reach back
        # through a punctuation cell (notably the dot following a qualifier).
        row, col = self.cursor_location
        line = self.document[row]
        return (offset, offset - 1) if col and (col == len(line) or line[col].isspace()) else (offset,)

    def _diagnostic_at(self, point: int, stop: int = 0) -> Diagnostic | None:
        if self._dbt_feedback_revision != self._syntax_revision:
            return None
        return min((item for item in self._dbt_diagnostics
                    if item.start <= point < max(item.start + 1, item.end) and stop <= item.end),
                   key=lambda item: (item.severity == 'warning', item.end - item.start), default=None)

    def diagnostic_at_caret(self) -> Diagnostic | None:
        start, end = sorted(self.selection)
        offset = self._doc().get_index_from_location(start)
        if start != end:
            return self._diagnostic_at(offset, self._doc().get_index_from_location(end))
        for point in self._caret_points(offset):
            if (problem := self._diagnostic_at(point)) is not None:
                return problem
        return None

    def dbt_detail(self, offset: int, *, at_caret: bool = False) -> str:
        if self._dbt_feedback_revision != self._syntax_revision:
            return ""
        points = self._caret_points(offset) if at_caret else (offset,)
        for point in points:
            if (problem := self._diagnostic_at(point)) is not None:
                return f"{problem.source}: {problem.message}"
            if self.file_format != 'sql':
                continue
            matches = (item for item in self._dbt_insights if item.start <= point < item.end)
            detail = min(matches, key=lambda item: item.end - item.start, default=None)
            if detail:
                return detail.text
        return ""

    def _insight_at(self, start: int, end: int, *, field_end: int | None = None) -> Insight | None:
        if self.file_format != 'sql' or self._dbt_feedback_revision != self._syntax_revision:
            return None

        def matches(item: Insight) -> bool:
            if field_end is not None and item.column_reference_start is not None:
                return field_end == item.end and start in (item.start, item.column_reference_start)
            if field_end is not None and (item.resource_key or item.fields) and not item.alias:
                return item.start <= start < field_end <= item.end
            return (item.start <= start < item.end and end <= item.end
                    and (field_end is None or bool(item.alias) or item.definition is not None or item.missing_source is not None))

        return min(filter(matches, self._dbt_insights), default=None, key=lambda item: (
            item.end - item.start, item.column_reference_start is None, not item.alias))

    def relation_insight(self, offset: int | None = None) -> Insight | None:
        """An explicit mouse cell is exact; keyboard lookup respects a nonempty selection."""
        if offset is not None:
            return self._insight_at(offset, offset)
        start, end = sorted(self.selection)
        offset = self._doc().get_index_from_location(start)
        if start != end:
            stop = offset + end[1] - start[1] if start[0] == end[0] else self._doc().get_index_from_location(end)
            # Double-click selects a whitespace-delimited word, often including a
            # projection comma or statement terminator. Keep the authored selection.
            field_end = stop
            if end[1] and self.document[end[0]][end[1] - 1] in ',;':
                field_end -= 1
            insight = self._insight_at(offset, stop, field_end=field_end)
            if insight is None and stop - offset > 1 and end[1] and self.document[end[0]][end[1] - 1] == '.':
                candidate = self._insight_at(offset, stop - 1, field_end=stop - 1)
                if candidate is not None and candidate.alias:
                    return candidate
            return insight
        for point in self._caret_points(offset):
            if (insight := self._insight_at(point, point)) is not None:
                return insight
        return None

    def show_feedback_at_caret(self) -> bool:
        insight = self.relation_insight()
        popup = self._feedback_hover
        if (popup is None or not self.has_focus
                or not popup.show(insight, *self.cursor_screen_offset, self.diagnostic_at_caret())):
            return False
        self._cancel_hover_leave()
        self._cancel_hover_show()
        self._feedback_pinned = True
        self.tooltip = None
        return True

    def _show_selected_relation(self, revision: int) -> None:
        if revision == self.selection_revision and not self._selecting and not self.selection.is_empty:
            self.show_feedback_at_caret()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._hit_apply(event) is not None:
            self.dismiss_feedback_hover()
            self.tooltip = _REVIEW_HINT
            return
        if self.tooltip == _REVIEW_HINT:
            self.tooltip = None
        if self._feedback_pinned or not (self._dbt_diagnostics or self._dbt_insights):
            return
        detail = ''
        if (self.has_focus and self._dbt_feedback_revision == self._syntax_revision
                and event.x - self.gutter.left >= self.gutter_width and not self._selecting
                and self._folded.visual_line(event.y - self.gutter.top + self.scroll_offset.y) is not None):
            location = self.get_target_document_location(event)
            offset = self._doc().get_index_from_location(location)
            insight = self.relation_insight(offset)
            popup = self._feedback_hover
            problem = self._diagnostic_at(offset)
            if popup is not None and (problem is not None or insight is not None and insight.title):
                if popup.display and popup.insight == insight and popup.problem == problem:
                    self._cancel_hover_leave()
                    self._cancel_hover_show()
                else:
                    if popup.display:
                        self._schedule_hover_leave(reset=False)
                    self._schedule_hover_show(insight, problem, event.screen_x, event.screen_y)
                self.tooltip = None
                return
            detail = self.dbt_detail(offset)
        self._cancel_hover_show()
        self._schedule_hover_leave()
        if detail != (str(self.tooltip) if self.tooltip is not None else ''):
            self.tooltip = Text(detail) if detail else None

    def _watch_selection(self, previous_selection, selection) -> None:
        if previous_selection != selection:
            self._select_change(None)
            self.selection_revision += 1
            wrapped = self.wrapped_document
            if isinstance(wrapped, FoldedDocument) and wrapped.folded:
                if self._collapsed:
                    self._set_collapsed(self._keep_endpoints(self._collapsed, selection))
                if not self.soft_wrap:
                    self._line_cache.clear()  # Plain TextArea caches by raw, not folded, row.
        super()._watch_selection(previous_selection, selection)
        if previous_selection != selection and self.is_mounted:
            self.dismiss_feedback_hover()
            if not self._selecting and not selection.is_empty and self._dbt_insights:
                self.call_after_refresh(self._show_selected_relation, self.selection_revision)

    def find_matching_bracket(self, bracket: str, search_from: Location) -> Location | None:
        if self.file_format == "sql" and bracket in ("(", ")"):
            # SQL pairs are painted separately: TextArea assumes an empty selection
            # with the caret directly on a bracket and scans quoted text as code.
            return None
        return super().find_matching_bracket(bracket, search_from)

    def _selected_parentheses(self) -> tuple[Location, Location] | None:
        if self.file_format != "sql" or not self.match_cursor_bracket or not self._has_cursor:
            return None
        start, end = self.selection
        if start != end:
            start, end = sorted((start, end))
            if start[0] != end[0] or end[1] != start[1] + 1:
                return None
            row, column = start
        else:
            row, column = end
            if self.document[row][column:column + 1] not in ("(", ")"):
                column -= 1
        if column < 0 or self.document[row][column:column + 1] not in ("(", ")"):
            return None
        self._ensure_sql_syntax()
        location = (row, column)
        partner = self._parenthesis_pairs.get(location)
        return (min(location, partner), max(location, partner)) if partner is not None else None

    def alias_origin_summary(self) -> str:
        """Compact one-line origin readout for an alias at the selection or caret."""
        if self.file_format != "sql" or self._dbt_feedback_revision != self._syntax_revision or not self._dbt_insights:
            return ""
        insight = self.relation_insight()
        if insight is None or insight.alias_definition is None:
            return ""
        a_start, a_end = insight.alias_definition
        if not (0 <= a_start < a_end <= len(self.text)):
            return ""
        alias_row = self._doc().get_location_from_index(a_start)[0] + 1
        if insight.alias:
            return f"{insight.title} (Ln {alias_row})"
        if insight.column_reference_start is not None:
            return f"{insight.title} ← Output alias (Ln {alias_row})"
        return ""

    def _selected_alias_spans(self) -> tuple[tuple[int, int, int], ...]:
        if (self.file_format != "sql" or not self._has_cursor
                or self._dbt_feedback_revision != self._syntax_revision or not self._dbt_insights):
            return ()
        insight = self.relation_insight()
        if insight is None or not insight.alias or insight.alias_definition is None:
            return ()
        target = insight.alias_definition
        spans: list[tuple[int, int, int]] = []
        seen: set[tuple[int, int]] = set()
        for item in self._dbt_insights:
            if item.alias_definition != target:
                continue
            key = (item.start, item.end)
            if key in seen:
                continue
            seen.add(key)
            s_row, s_col = self.dbt_diagnostic_location(item.start)
            e_row, e_col = self.dbt_diagnostic_location(item.end)
            if s_row == e_row and s_col < e_col:
                spans.append((s_row, s_col, e_col))
        return tuple(spans) if len(spans) >= 2 else ()

    def _vertical_target(self, target: Location, delta: int) -> Location:
        wrapped = self._folded
        if not wrapped.folded or all(not row < target[0] < self._sections()[row].stop for row in self._collapsed):
            return target
        x, y = wrapped.location_to_offset(self.cursor_location)
        if delta > 0 and y + delta >= wrapped.height:
            row = self.cursor_location[0]
            return (row, len(self.document[row]))
        return wrapped.navigation_location(Offset(max(x, self.navigator.last_x_offset), y + delta), delta)

    def get_cursor_up_location(self) -> Location:
        return self._vertical_target(super().get_cursor_up_location(), -1)

    def get_cursor_down_location(self) -> Location:
        return self._vertical_target(super().get_cursor_down_location(), 1)

    def render_lines(self, crop: Region) -> list[Strip]:
        strips = super().render_lines(crop)
        if self._undercurl and self._dbt_marks and self._dbt_feedback_revision == self._syntax_revision:
            return [terminal_strip(strip) for strip in strips]
        return strips

    def render_line(self, y: int) -> Strip:
        pair = self._selected_parentheses()
        aliases = self._selected_alias_spans()
        if pair != self._highlighted_parentheses or aliases != self._highlighted_alias_spans:
            self._highlighted_parentheses = pair
            self._highlighted_alias_spans = aliases
            self._line_cache.clear()  # Partners may be on another wrapped or folded row.
        # TextArea's empty-document placeholder otherwise masks projected rows.
        if ((self._pending_patch or self._inline_diff) and self.placeholder
                and self.document.line_count == 1 and not self.document[0]):
            return self._render_line(y)
        return super().render_line(y)

    @property
    def gutter_width(self) -> int:
        return super().gutter_width or int(self._pending_patch is not None)

    def _change_strip(self, strip: Strip, ink: Color) -> Strip:
        # Tint the actual rendered background, retaining selection, caret and lexical ink.
        background = self.background_colors[1]
        def tint(segment: Segment) -> Segment:
            style = segment.style or Style()
            base = Color.from_rich_color(style.bgcolor, ansi=False) if style.bgcolor else background
            return Segment(segment.text, style + Style(bgcolor=base.blend(ink, 0.16).rich_color), segment.control)
        return Strip((tint(segment) for segment in strip), strip.cell_length)

    def _action_strip(self, index: int) -> Strip:
        ink = self.get_component_styles('query--added').color
        selected = index == self._selected_change
        button = Style(color=ink.get_contrast_text(1).rich_color, bgcolor=ink.rich_color,
                       bold=True, underline=selected)
        base = self.rich_style
        label = '>Apply edit<' if selected else _APPLY_LABEL
        assert self._pending_patch is not None
        count = len(self._pending_patch.hunks)
        return Strip([Segment(' ' * self.gutter_width, base), Segment(label, button),
                      Segment(f'  Change {index + 1}/{count}', base)]).crop_extend(
                          0, self.scrollable_content_region.width, base)

    def _render_line(self, y: int) -> Strip:
        wrapped = self._folded
        visual_y = y + self.scroll_offset.y
        ghost = wrapped.ghost(visual_y)
        if ghost is not None:
            pending = self._pending_patch is not None
            if pending and (index := wrapped.action_index(visual_y)) is not None:
                return self._action_strip(index)
            ink = self.get_component_styles('query--added' if pending else 'query--removed').color
            style = Style(color=ink.rich_color, bgcolor=self.background_colors[1].blend(ink, 0.14).rich_color)
            gutter = self.gutter_width
            width = max(0, self.scrollable_content_region.width - gutter)
            left = self.scroll_offset.x
            body = Strip([Segment(ghost, style)]).crop_extend(left, left + width, style)
            marker = '+' if pending else '−'
            return Strip.join((Strip([Segment(marker.rjust(gutter), style)]) if gutter else None, body))
        strip = super()._render_line(y)
        line = wrapped.visual_line(visual_y)
        change = None
        if self._pending_patch is not None and line is not None:
            hunks = self._pending_patch.hunks
            i = bisect_right(hunks, line[0], key=_HUNK_START) - 1
            if i >= 0 and line[0] < hunks[i].stop:
                change = 'removed'
            if not self.show_line_numbers:
                strip = Strip.join((Strip.blank(1, self.rich_style), strip))
        elif line is not None and self._inline_diff and line[0] in self._inline_diff.added:
            change = 'added'
        if change is not None:
            component = f'query--{change}'
            strip = self._change_strip(strip, self.get_component_styles(component).color)
            if self.gutter_width and line is not None and not line[1]:
                col = self.gutter_width - 1
                style = self.get_component_rich_style(component, partial=True)
                marker = '−' if change == 'removed' else '+'
                strip = Strip.join((strip.crop(0, col), Strip([Segment(marker, style)], 1), strip.crop(col + 1)))
        if not self.show_line_numbers or line is None or line[1]:
            return strip
        row = line[0]
        fold = row in self._sections()
        diagnostic = self._dbt_marks.get(row) if self._dbt_feedback_revision == self._syntax_revision else None
        if not fold and not diagnostic:
            return strip
        column = self.gutter_width - 2  # Reuse one gutter padding cell.
        style = next(iter(strip.crop(column, column + 1))).style
        if fold:
            mark = "▸" if row in self._collapsed else "▾"
        else:
            assert diagnostic is not None
            mark = "!"
            severity = "error" if any(kind == "error" for _, _, kind in diagnostic) else "warning"
            style = self.get_component_rich_style(f"query--{severity}", partial=True)
        return Strip.join((strip.crop(0, column), Strip([Segment(mark, style)], 1), strip.crop(column + 1)))

    def shift_select_mouse_down(self, event: events.MouseEvent) -> bool:
        self.dismiss_feedback_hover()
        if self._block_ghost_click(event):
            return False
        return super().shift_select_mouse_down(event)

    async def _on_mouse_down(self, event: events.MouseDown) -> None:
        self.dismiss_feedback_hover()
        self._pressed_hunk = self._hit_apply(event) if event.button == 1 else None
        if self._block_ghost_click(event):
            return
        if self._feedback_navigate is not None and self.file_format == "sql" and event.button == 1 and event.ctrl:
            if (event.x - self.gutter.left >= self.gutter_width
                    and self._folded.visual_line(event.y - self.gutter.top + self.scroll_offset.y) is not None):
                location = self.get_target_document_location(event)
                self.post_message(self.DefinitionRequested(self._doc().get_index_from_location(location)))
                event.prevent_default()
                event.stop()
                return
        if (not self.show_line_numbers or event.button != 1 or event.shift or event.ctrl or event.meta
                or event.x - self.gutter.left != self.gutter_width - 2):
            return  # Textual's normal mouse-selection handler still runs.
        y = event.y - self.gutter.top + self.scroll_offset.y
        line = self._folded.visual_line(y)
        if line is not None and line[1] == 0 and line[0] in self._sections():
            event.prevent_default()
            event.stop()
            self._toggle_to(self._collapsed ^ {line[0]})

    def _block_ghost_click(self, event: events.MouseEvent) -> bool:
        if self._folded.ghost(event.y - self.gutter.top + self.scroll_offset.y) is None:
            return False
        event.prevent_default()
        event.stop()
        return True

    def _hit_apply(self, event: events.MouseEvent) -> LineHunk | None:
        patch = self._pending_patch
        if patch is None:
            return None
        offset = event.get_content_offset(self)
        if offset is None or not self.gutter_width <= offset.x < self.gutter_width + len(_APPLY_LABEL):
            return None
        index = self._folded.action_index(offset.y + self.scroll_offset.y)
        return None if index is None else patch.hunks[index]

    def on_click(self, event: events.Click) -> None:
        pressed, self._pressed_hunk = self._pressed_hunk, None
        if (self._block_ghost_click(event) and pressed is not None
                and self._pending_patch is not None and self._hit_apply(event) is pressed):
            self.post_message(self.ApplyHunk(self, self._pending_patch, pressed))

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if event.button == 1 and self._selecting and not self.selection.is_empty and self._dbt_insights:
            self.call_after_refresh(self._show_selected_relation, self.selection_revision)

    def _ends_with_statement_terminator(self, row: int, column: int) -> bool:
        if self.file_format != "sql":
            return False
        prefix = self.document.get_text_range((0, 0), (row, column))
        if ";" not in prefix:
            return False
        if len(prefix) > 100_000:
            prefix = self.document[row][:column]
        try:
            tokens = lex_sql(prefix, dialect=self.dialect, allow_incomplete=True)
        except SqlError:
            return False
        for token in reversed(tokens):
            if token.kind not in {"whitespace", "comment"}:
                return token.kind == "symbol" and token.text == ";"
        return False

    def on_key(self, event: events.Key) -> None:
        self.dismiss_feedback_hover()

    def on_paste(self, event: events.Paste) -> None:
        self.dismiss_feedback_hover()
        if self._diff_lock_reason:
            event.prevent_default()
            event.stop()
            self.post_message(self.LockedEditAttempted(self, self._diff_lock_reason))

    def action_cut(self) -> None:
        if self._diff_lock_reason:
            self.post_message(self.LockedEditAttempted(self, self._diff_lock_reason))
            return
        super().action_cut()

    def action_undo(self) -> None:
        if self._diff_lock_reason:
            self.post_message(self.LockedEditAttempted(self, self._diff_lock_reason))
            return
        before = self.text
        super().action_undo()
        if before != self.text:
            self.user_edit_serial += 1
            self.undo_revision = self._syntax_revision

    def action_redo(self) -> None:
        if self._diff_lock_reason:
            self.post_message(self.LockedEditAttempted(self, self._diff_lock_reason))
            return
        before = self.text
        super().action_redo()
        if before != self.text:
            self.user_edit_serial += 1

    def _replace_via_keyboard(self, insert: str, start: Location, end: Location) -> EditResult | None:
        if self._diff_lock_reason:
            self.post_message(self.LockedEditAttempted(self, self._diff_lock_reason))
            return None
        result = super()._replace_via_keyboard(insert, start, end)
        if (result is not None and
                result.replaced_text != self.document.get_text_range(min(start, end), result.end_location)):
            self.user_edit_serial += 1
            self._queue_auto_format()
        return result

    def _delete_via_keyboard(self, start: Location, end: Location) -> EditResult | None:
        if self._diff_lock_reason:
            self.post_message(self.LockedEditAttempted(self, self._diff_lock_reason))
            return None
        result = super()._delete_via_keyboard(start, end)
        if result is not None and result.replaced_text:
            self.user_edit_serial += 1
            self._queue_auto_format()
        return result

    def _typing_profile(self) -> FormattingProfile | None:
        if (self._formatting_profile is None or self.file_format != "sql"
                or self.read_only or not self.has_focus or self.screen is not self.app.screen):
            return None
        profile = self._formatting_profile(self.dialect)
        return profile if profile.format_as_you_type else None

    def _queue_auto_format(self) -> None:
        if self._typing_profile() is not None:
            self._auto_format_timer = self.set_timer(self._FORMAT_DELAY, self._auto_format)

    def _cancel_auto_format(self) -> None:
        if self._auto_format_timer is not None:
            self._auto_format_timer.stop()
            self._auto_format_timer = None

    def _auto_format(self) -> None:
        self._auto_format_timer = None
        if self.selection.is_empty and (profile := self._typing_profile()) is not None:
            try:
                format_editor(self, self.dialect, profile, dbt_template=self.dbt_template)
            except (DbtFormatError, SqlFormatError):
                # A partially typed query/template stays untouched; manual Format reports its location.
                pass

    COMPONENT_CLASSES = {
        "query--keyword", "query--function", "query--string", "query--comment",
        "query--number", "query--parameter", "query--operator", "query--punctuation",
        "query--table", "query--error", "query--warning", "query--datatype", "query--added", "query--removed",
        "query--run-error", "query--failed-statement", "query--alias-match",
    }
    DEFAULT_CSS = """
    QueryTextArea {
        & .query--keyword {
            color: $text-primary;
            text-style: bold;
        }
        & .query--function { color: $text-accent; text-style: bold; }
        & .query--table { color: $secondary-lighten-1; text-style: bold; }
        & .query--string { color: $text-success; }
        & .query--comment { color: $text-muted; text-style: italic; }
        & .query--number { color: $text-warning; }
        & .query--parameter { color: $text-secondary; text-style: italic; }
        & .query--operator { color: $text-accent; }
        & .query--punctuation { color: $text-muted; }
        & .query--datatype { color: $text-accent; text-style: italic; }
        & .query--error { background: $error-muted; color: $text-error; text-style: bold underline; }
        & .query--run-error { background: $error-muted; color: auto; text-style: bold underline; }
        & .query--failed-statement { background: $warning 14%; color: auto; text-style: italic; }
        & .query--warning { background: $warning-muted; color: $text-warning; text-style: underline; }
        & .text-area--selection { color: auto; }
        & .text-area--matching-bracket { color: $text-accent; background: $accent 20%; text-style: bold underline; }
        & .query--alias-match { background: $primary 18%; text-style: underline; }
        & .query--added { color: $success; }
        & .query--removed { color: $text-error; }
    }
    """

    def get_component_rich_style(
        self, *names: str, partial: bool = False, default: Style | None = None,
    ) -> Style:
        style = super().get_component_rich_style(*names, partial=partial, default=default)
        if names == ("text-area--cursor-line",) and not partial:
            # Keep syntax ink, but blend the translucent cursor line with the editor surface.
            # A partial Rich style would paint the tint at full opacity.
            return Style.from_color(bgcolor=style.bgcolor)
        return style

    def _build_highlight_map(self) -> None:
        self._cancel_auto_format()  # Loads, programmatic edits and undo revoke pending formatting.
        # The keyboard handlers advance beyond this baseline only after a real
        # mutation. A subsequent API edit must not inherit a pending typing event.
        self.programmatic_edit_serial = self.user_edit_serial
        # TextArea invokes this after loads, edits, undo and redo. A revision
        # avoids joining the entire document again for every visible line.
        self._syntax_revision += 1
        self.clear_run_highlight()
        self.dismiss_feedback_hover()
        if self.tooltip is not None:
            self.tooltip = None
        if self._dbt_marks:
            self._line_cache.clear()  # An edit on another row also revokes this revision's marks.
        had_pending = self._pending_patch is not None
        had_diff = self._inline_diff is not None or had_pending
        if had_pending:
            self._reset_review(None)
        rewrap = had_pending and not self.show_line_numbers and self.soft_wrap
        self._inline_diff = None  # Coordinates belong only to the preceding document revision.
        old, self._fold_regions = self._fold_regions, None
        if self._collapsed and old is not None:
            # Rematch unchanged, unambiguous headers after source rows move.
            before = Counter(fold.heading for fold in old.values())
            wanted = {old[row].heading for row in self._collapsed if before[old[row].heading] == 1}
            current = self._sections()
            after = Counter(fold.heading for fold in current.values())
            self._collapsed = self._keep_endpoints(
                {row for row, fold in current.items() if fold.heading in wanted and after[fold.heading] == 1},
                self.selection,
            )
            self._project_folds(rewrap=rewrap)
        elif had_diff:
            self._project_folds(rewrap=rewrap)
        super()._build_highlight_map()

    def get_line(self, line_index: int) -> Text:
        line = super().get_line(line_index)
        if self.file_format == "sql":
            self._color_sql_line(line, line_index)
        if self._dbt_feedback_revision == self._syntax_revision:
            for start, end, severity in self._dbt_marks.get(line_index, ()):
                style = (error_span(self.get_component_styles('query--error').color)
                         if severity == 'error' and self._undercurl else
                         self.get_component_rich_style(f'query--{severity}'))
                _mark_span(line, start, end, style)
        if self._run_span is not None:
            start, end, exact = self._run_span
            if start[0] <= line_index <= end[0]:
                first = start[1] if line_index == start[0] else 0
                stop = end[1] if line_index == end[0] else len(line)
                if first < stop or start == end:
                    style = self.get_component_rich_style("query--run-error" if exact else "query--failed-statement")
                    _mark_span(line, first, stop, style)
        if pair := self._selected_parentheses():
            style = self.get_component_rich_style("text-area--matching-bracket", partial=True)
            for row, column in pair:
                if row == line_index:
                    line.stylize(style, column, column + 1)
        if self._highlighted_alias_spans:
            style = self.get_component_rich_style("query--alias-match", partial=True)
            for row, start_col, end_col in self._highlighted_alias_spans:
                if row == line_index:
                    line.stylize(style, start_col, end_col)
        return line

    def _ensure_sql_syntax(self) -> None:
        syntax_key = (self._syntax_revision, self.dialect)
        if getattr(self, "_syntax_key", None) == syntax_key:
            return
        text = self.text
        self._syntax_key = syntax_key
        self._syntax_lines: dict[int, list[tuple[int, int, str]]] = {}
        self._parenthesis_pairs: dict[Location, Location] = {}
        stack: list[Location] = []
        starts = [0]
        starts.extend(m.end() for m in re.finditer(r"\r\n|[\r\n]", text))
        # The editor's tolerant lexer keeps unfinished strings/comments opaque.
        # Share this pass with colors; caret movement only looks up cached pairs.
        lexed = lex_sql(text, dialect=self.dialect, allow_incomplete=True)
        tables = _table_offsets(lexed, self.dialect)
        for token in lexed:
            kind, start, end = token.kind, token.start, token.end
            if start in tables:
                kind = "table"
            elif kind == "word":
                if (start and text[start - 1] == ".") or text[end:end + 1] == ".":
                    continue
                if token.text.lower() in _KEYWORDS:
                    kind = "keyword"
                elif _CALL_TAIL.match(text, end):
                    kind = "function"
                else:
                    continue
            elif kind in {"quoted_identifier", "whitespace"}:
                continue
            elif kind == "dollar_string":
                kind = "string"
            elif kind == "symbol":
                kind = "punctuation" if token.text in "(),.;" else "operator"
            first = bisect_right(starts, start) - 1
            last = bisect_right(starts, end - 1) - 1
            if token.kind == "symbol" and token.text in ("(", ")"):
                location = (first, start - starts[first])
                if token.text == "(":
                    stack.append(location)
                elif stack:
                    opening = stack.pop()
                    self._parenthesis_pairs[opening] = location
                    self._parenthesis_pairs[location] = opening
            for row in range(first, last + 1):
                self._syntax_lines.setdefault(row, []).append((max(0, start - starts[row]), end - starts[row], kind))

    def _color_sql_line(self, line: Text, line_index: int) -> None:
        self._ensure_sql_syntax()
        for start, end, kind in self._syntax_lines.get(line_index, ()):
            line.stylize(self.get_component_rich_style(f"query--{kind}", partial=True), start, min(end, len(line.plain)))
