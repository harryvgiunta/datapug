"""SQL section boundaries and their projection into a TextArea's visual rows."""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

from rich.cells import cell_len, chop_cells, split_graphemes
from textual.document._document_navigator import DocumentNavigator
from textual.document._wrapped_document import WrappedDocument
from textual.expand_tabs import expand_tabs_inline
from textual.geometry import Offset
from textual.widgets.text_area import Location

from datapug.sql import SqlError, cte_declarations, lex_sql, statement_spans

if TYPE_CHECKING:
    from datapug.line_patch import LinePatch


_NEWLINE = re.compile(r"\r\n|\n|\r")


@dataclass(frozen=True)
class Section:
    start: int
    end: int
    kind: str


def sections(sql: str, dialect: str) -> list[Section]:
    """Exact nested source ranges. Reuse native routine/trigger statement boundaries."""
    raw = lex_sql(sql, dialect=dialect)
    result = [Section(raw[s.head].start, raw[s.terminator if s.terminator is not None else s.stop - 1].end,
                      "statement") for s in statement_spans(raw, dialect=dialect)]
    tokens = tuple(t for t in raw if t.kind not in {"whitespace", "comment"})

    ctes = {opening: name for name, opening in cte_declarations(tokens)}
    stack: list[int] = []
    for i, token in enumerate(tokens):
        if token.text == "(":
            stack.append(i)
        elif token.text == ")" and stack:
            opening = stack.pop()
            start = tokens[opening].start
            if opening in ctes:
                kind, start = "cte", tokens[ctes[opening]].start
            elif (tokens[opening + 1].kind == "word" and tokens[opening + 1].text.upper()
                  in {"SELECT", "WITH", "TABLE", "VALUES", "FROM"}):
                kind = "subquery"
            else:
                continue
            if _NEWLINE.search(sql, start, token.end):
                result.append(Section(start, token.end, kind))
    return sorted(result, key=lambda r: (r.start, -r.end))


@dataclass(frozen=True)
class LineFold:
    stop: int  # First visible row after a fold, or the end of the document.
    heading: str


def line_folds(sql: str, dialect: str) -> dict[int, LineFold]:
    """Fold whole body lines only; a shared closing line still belongs in the editor."""
    try:
        regions = sections(sql, dialect)
    except SqlError:
        return {}  # Unfinished quotes or comments: don't guess what to hide.
    starts = [0, *(m.end() for m in _NEWLINE.finditer(sql))]
    ends = starts[1:] + [len(sql)]
    markers: dict[int, LineFold] = {}
    statement_headers: set[int] = set()
    for section in regions:
        header = bisect_right(starts, section.start) - 1
        last = bisect_right(starts, section.end - 1) - 1
        # A close followed by a new CTE, SELECT, alias, or comment is not ours
        # to hide. Standalone ')' and trailing separators may go with the body.
        stop = last if sql[section.end:ends[last]].strip(" \t\r\n,;") else last + 1
        if stop <= header + 1:
            continue
        # One arrow per physical row. In 'WITH a AS (', prefer the local CTE
        # over folding the whole statement and hiding its sibling CTEs.
        if header not in markers or header in statement_headers and section.kind != "statement":
            markers[header] = LineFold(stop, sql[starts[header]:ends[header]].rstrip("\r\n"))
            if section.kind == "statement":
                statement_headers.add(header)
            else:
                statement_headers.discard(header)
    return markers


def hidden_lines(markers: dict[int, LineFold], collapsed: set[int]) -> list[tuple[int, int]]:
    """Merge hidden half-open line ranges without duplicating nested bodies."""
    ranges: list[tuple[int, int]] = []
    for row in sorted(collapsed):
        start, stop = row + 1, markers[row].stop
        if ranges and start <= ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], max(stop, ranges[-1][1]))
        else:
            ranges.append((start, stop))
    return ranges


class FoldedDocument(WrappedDocument):
    """Adapt Textual 8's wrapped-row map; the document and column maps stay canonical.

    Textual renders through _offset_to_line_info. Keep its original map for
    wrap_range's incremental edits, and project only that map, not SQL text.
    """

    _unfolded_rows: list[tuple[int, int]] | None = None
    _cuts: list[int]
    _cut_ends: list[int]
    _shifts: list[int]
    _ghosts: dict[int, str] | None = None
    _action_rows: list[int] | None = None
    ghost_width = 0

    @property
    def folded(self) -> bool:
        return self._unfolded_rows is not None

    @property
    def height(self) -> int:
        return len(self._offset_to_line_info)

    def visual_line(self, y: int) -> tuple[int, int] | None:
        if self._ghosts and y in self._ghosts:
            return None
        return self._offset_to_line_info[y] if 0 <= y < self.height else None

    def ghost(self, y: int) -> str | None:
        return self._ghosts.get(y) if self._ghosts else None

    def action_index(self, y: int) -> int | None:
        if self._action_rows:
            i = bisect_right(self._action_rows, y) - 1
            if i >= 0 and self._action_rows[i] == y:
                return i
        return None

    def action_y(self, index: int) -> int:
        assert self._action_rows is not None
        return self._action_rows[index]

    def project(self, ranges: Iterable[tuple[int, int]], deleted: dict[int, tuple[str, ...]] | None = None,
                pending: LinePatch | None = None) -> None:
        self._unproject()
        source = self._offset_to_line_info
        # Splice visual rows only. Keep the original wrapped map available for
        # incremental edits and use cumulative shifts to locate the real caret.
        edits: list[tuple[int, int, tuple[str, ...]]] = [(top, stop, ()) for top, stop in ranges]
        if pending is not None:
            # Real (removed) rows remain editable. Proposed rows and their Apply
            # control follow the old range and share its right-hand anchor.
            self._action_rows = []
            edits.extend((h.stop, h.stop, h.lines) for h in pending.hunks)
            edits.sort(key=lambda item: (item[0], item[1]))
        elif deleted:
            edits.extend((row, row, lines) for row, lines in deleted.items())
            edits.sort(key=lambda item: (item[0], -item[1]))  # Folds consume ghosts in their body.
        if not edits:
            return
        self._cuts, self._cut_ends, self._shifts = [], [], [0]
        self._ghosts = {}
        visible: list[tuple[int, int]] = []
        start = 0

        def original_y(row: int) -> int:
            return self._line_index_to_offsets[row][0] if row < self.document.line_count else len(source)

        for top, stop, lines in edits:
            first, end = original_y(top), original_y(stop)
            if first < start:
                continue
            visible.extend(source[start:first])
            # Hit-testing or extending a selection over deleted text lands at
            # its insertion boundary. The ghost itself is never a cursor stop.
            anchor = source[first] if first < len(source) else source[-1]
            for line in lines:
                if pending is not None:
                    line = line.rstrip('\r\n')
                if "\t" in line:
                    line = expand_tabs_inline(line, self._tab_width)
                if not self._width:
                    self.ghost_width = max(self.ghost_width, cell_len(line))
                parts = chop_cells(line, self._width) if self._width and cell_len(line) > self._width else (line,)
                for part in parts:
                    self._ghosts[len(visible)] = part
                    visible.append(anchor)
            if self._action_rows is not None and top == stop:
                self._action_rows.append(len(visible))
                self._ghosts[len(visible)] = ''
                visible.append(anchor)
            self._cuts.append(first)
            self._cut_ends.append(end)
            self._shifts.append(len(visible) - end)
            start = end
        visible.extend(source[start:])
        self._unfolded_rows = source
        self._offset_to_line_info = visible

    def _unproject(self) -> None:
        if self._unfolded_rows is not None:
            self._offset_to_line_info = self._unfolded_rows
            self._unfolded_rows = None
        self._ghosts = None
        self._action_rows = None
        self.ghost_width = 0

    def wrap(self, width: int, tab_width: int | None = None) -> None:
        self._unproject()
        super().wrap(width, tab_width)

    def wrap_range(self, start: Location, old_end: Location, new_end: Location) -> None:
        self._unproject()
        super().wrap_range(start, old_end, new_end)

    def location_to_offset(self, location: Location) -> Offset:
        offset = super().location_to_offset(location)
        if self.folded and (i := bisect_right(self._cuts, offset.y) - 1) >= 0:
            if offset.y < self._cut_ends[i]:
                # E.g. the old top of the viewport was just folded away.
                return Offset(0, self._cuts[i] + self._shifts[i] - 1)
            return Offset(offset.x, offset.y + self._shifts[i + 1])
        return offset

    def navigation_location(self, offset: Offset, direction: int) -> Location:
        y = max(0, min(offset.y, self.height - 1))
        if self._ghosts and y in self._ghosts:
            step = 1 if direction > 0 else -1
            while y in self._ghosts:
                y += step
            if y < 0:
                return 0, 0
            if y >= self.height:
                last = self.document.line_count - 1
                return last, len(self.document[last])
        return self.offset_to_location(Offset(offset.x, y))

    def offset_to_location(self, offset: Offset) -> Location:
        y = max(0, min(offset.y, self.height - 1))
        row, section = self._offset_to_line_info[y]
        if self._ghosts and y in self._ghosts:
            # An EOF ghost has no next editable line.
            end = (row, len(self.document[row]))
            return end if y > self.location_to_offset(end).y else (row, 0)
        line = self.document[row]
        if not line.isascii():
            # Textual 8 measures each code point separately for mouse targeting.
            # Match Rich's rendered graphemes and the document's actual tab stops.
            stops = self.get_offsets(row)
            start = stops[section - 1] if section else 0
            stop = stops[section] if section < len(stops) else len(line)
            x = max(0, offset.x)
            pos = last = start
            tabs = self.get_tab_widths(row)
            tab_index = line.count('\t', 0, start)
            for part in line[start:stop].split('\t'):
                for left, _, width in split_graphemes(part)[0]:
                    last = pos + left
                    if x < width:
                        return row, last
                    x -= width
                pos += len(part)
                if pos < stop:
                    last = pos
                    if x < tabs[tab_index]:
                        return row, pos
                    x -= tabs[tab_index]
                    tab_index += 1
                    pos += 1
            return row, last if section < len(stops) else stop
        if self.folded and not self._width:
            offset = Offset(offset.x, row)
        return super().offset_to_location(offset)


class ProjectedNavigator(DocumentNavigator):
    """Page keys, unlike vertical arrow keys, navigate by screen offsets."""

    def get_location_at_y_offset(self, location: Location, vertical_offset: int) -> Location:
        wrapped = self._wrapped_document
        x, y = wrapped.location_to_offset(location)
        if isinstance(wrapped, FoldedDocument):
            return wrapped.navigation_location(Offset(x, y + vertical_offset), vertical_offset)
        return wrapped.offset_to_location(Offset(x, y + vertical_offset))
