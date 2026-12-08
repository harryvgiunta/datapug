"""Physical-line changes shared by inline review and Git annotations."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from itertools import islice


def editor_replacement(before: str, text: str) -> str:
    """Use the file's newline convention for provider text, before calculating its hunks."""
    if "\r" not in before:
        newline = "\n"
    elif "\n" not in before:
        newline = "\r"
    else:
        pairs = before.count("\r\n")
        if pairs != before.count("\r") or pairs != before.count("\n"):
            return text  # No single convention; review the exact proposed bytes.
        newline = "\r\n"
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)


def changed_ranges(old: list[str], new: list[str]) -> Iterator[tuple[int, int, int, int]]:
    """Half-open old/new row spans. Repeated lines in bounded editor diffs still match."""
    if old != new:
        matcher = SequenceMatcher(None, old, new, autojunk=max(len(old), len(new)) > 2000)
        for tag, start, stop, first, last in matcher.get_opcodes():
            if tag != "equal":
                yield start, stop, first, last


@dataclass(frozen=True, slots=True, eq=False)
class LineHunk:
    start: int
    stop: int
    lines: tuple[str, ...]
    _left: int
    _right: int


@dataclass(frozen=True, slots=True, eq=False)
class LinePatch:
    before: str
    after: str
    hunks: tuple[LineHunk, ...]

    @classmethod
    def between(cls, before: str, after: str) -> LinePatch:
        if before == after:
            return cls(before, after, ())
        old, new = before.splitlines(keepends=True), after.splitlines(keepends=True)
        lengths = map(len, old)
        row = offset = 0
        hunks = []
        for start, stop, first, last in changed_ranges(old, new):
            left = offset + sum(islice(lengths, start - row))
            offset = left + sum(islice(lengths, stop - start))
            hunks.append(LineHunk(start, stop, tuple(new[first:last]), left, offset))
            row = stop
        return cls(before, after, tuple(hunks))

    def accept(self, hunk: LineHunk) -> LinePatch:
        """Advance only the reviewed span; never relocate a patch by matching text."""
        index = self.hunks.index(hunk)  # Identity, not equality with a stale hunk.
        if len(self.hunks) == 1:
            return LinePatch(self.after, self.after, ())
        insert = "".join(hunk.lines)
        current = "".join((self.before[:hunk._left], insert, self.before[hunk._right:]))
        rows = hunk.start + len(hunk.lines) - hunk.stop
        chars = hunk._left + len(insert) - hunk._right
        tail = self.hunks[index + 1:]
        if rows or chars:
            tail = tuple(replace(other, start=other.start + rows, stop=other.stop + rows,
                                 _left=other._left + chars, _right=other._right + chars) for other in tail)
        return LinePatch(current, self.after, self.hunks[:index] + tail)
