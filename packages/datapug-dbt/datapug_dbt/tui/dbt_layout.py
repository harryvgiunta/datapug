"""Format authored dbt SQL without rendering or changing template output."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
import re

from jinja2 import TemplateSyntaxError

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_analysis import _DbtParser, _JINJA, _tag_call
from datapug_dbt.dbt_index import _Tag, _tags
from datapug.formatting import FormattingProfile
from datapug.sql import SqlError, Token, lex_sql, line_column
from datapug.tui.sql_layout import FormatError, LayoutEdit, SqlFormatError, _PAIRS, _SQLITE_PARAMETER_SUFFIX, _statements, layout_edits
from datapug.tui.sql_style import _JOIN_PREFIX

_MAX_CHARS = 128_000
_OPEN = re.compile(r"\{[{%#]")
_NEWLINE = re.compile(r"\r\n?|\n")
_BUFFERED = {"macro", "call", "filter", "block", "docs", "materialization", "test", "snapshot"}
_SQL_OPAQUE = {"comment", "string", "dollar_string", "quoted_identifier"}


class DbtFormatError(FormatError):
    """A source-free diagnostic suitable for display in the editor."""


@dataclass(frozen=True, slots=True)
class _Hole:
    start: int
    end: int
    kind: str  # relation/value atoms, trivia, branch/control tags, or unknown output boundaries


def _kind(tag: _Tag, words: list[str]) -> str:
    if tag.kind == "#" or tag.kind == "{" and _tag_call(words, "config"):
        return "trivia"
    if tag.kind == "{" and words and words[0] in {"ref", "source", "var"} and _tag_call(words, words[0]):
        return "value" if words[0] == "var" else "relation"
    if tag.kind == "%":
        if words and words[0] in {"if", "elif", "else", "endif", "for", "endfor"}:
            return "branch"
        return "control"
    return "boundary"


def _holes(sql: str) -> list[_Hole]:
    holes: list[_Hole] = []
    capture: list[str] = []
    last = capture_start = 0
    try:
        for tag in _tags(sql, strict=True):
            last = tag.end
            words = [token.text for token in tag.tokens]
            head = words[0] if tag.kind == "%" and words else ""
            # A set assignment emits nothing; its block form captures the exact body.
            assignment = "=" in (words[:words.index("|")] if "|" in words else words)
            buffered = head in _BUFFERED or head == "set" and not assignment
            if buffered:
                if not capture:
                    capture_start = tag.start
                capture.append("end" + head)
            elif capture:
                if head == capture[-1]:
                    capture.pop()
                    if not capture:
                        holes.append(_Hole(capture_start, tag.end, "boundary"))
            else:
                holes.append(_Hole(tag.start, tag.end, _kind(tag, words)))
    except DbtError as exc:
        match = _OPEN.search(sql, last)
        line, col = line_column(sql, match.start() if match else last)
        reason = "Template analysis limit exceeded" if "limit" in str(exc).lower() else "Unclosed or malformed Jinja tag"
        raise DbtFormatError(f"{reason} at line {line}, column {col}.") from None

    # The span lexer bounds the work first. Parsing validates if/else/end pairs and
    # expressions (including dbt extensions), but never loads or renders anything.
    try:
        _DbtParser(_JINJA, sql).parse()
    except TemplateSyntaxError as exc:
        raise DbtFormatError(f"Invalid or incomplete Jinja syntax at line {exc.lineno}.") from None
    except (RecursionError, ValueError, OverflowError):
        raise DbtFormatError("Template exceeds safe parsing limits (starting at line 1).") from None
    return holes


@dataclass
class _Mask:
    text: str
    cuts: list[int]
    protected: list[tuple[int, int]]
    no_prefix: set[int]
    flexible_edges: set[int]


def _case_arm_controls(shadow: str, branches: dict[int, int], dialect: str) -> Iterator[int]:
    """A non-emitting control before WHEN/ELSE/END need not split the enclosing CASE."""
    if not branches:
        return
    depth = 0
    pending: list[int] = []
    previous = ""
    for token in lex_sql(shadow, dialect=dialect):
        if token.kind in {"comment", "whitespace"}:
            if depth and token.start in branches:
                pending.append(token.start)
            continue
        word = token.text.upper() if token.kind == "word" and previous != "." else ""
        if pending:
            if word in {"WHEN", "ELSE", "END"}:
                yield from pending
            pending.clear()
        if word == "CASE":
            depth += 1
        elif word == "END" and depth:
            depth -= 1
        elif token.text == ";":
            depth = 0
        previous = token.text


def _mask(sql: str, holes: list[_Hole], dialect: str) -> _Mask:
    # First hide all tag interiors from the SQL lexer. In particular, a quote
    # in ref('name') isn't a SQL quote, even in a SQL string or a -- comment.
    parts: list[str] = []
    pos = 0
    for hole in holes:
        parts.extend((sql[pos:hole.start], "x" * (hole.end - hole.start)))
        pos = hole.end
    parts.append(sql[pos:])
    probe = lex_sql("".join(parts), dialect=dialect)
    i = 0
    cuts: list[int] = []
    branches: dict[int, int] = {}
    protected: list[tuple[int, int]] = []
    uncertain: set[int] = set()
    trivia: set[int] = set()
    flexible_edges: set[int] = set()
    for j, hole in enumerate(holes):
        a, b = hole.start, hole.end
        while probe[i].end <= a:
            i += 1
        token = probe[i]
        atom = hole.kind in {"relation", "value"}
        joined = token.start < a or b < token.end
        # A non-emitting tag can directly precede SELECT or follow an SQL
        # word. Only a tag *inside* the word can join two authored halves.
        if hole.kind in {"trivia", "control", "branch"}:
            joined = token.start < a and b < token.end
        embedded = token.kind in _SQL_OPAQUE or joined
        if token.kind not in _SQL_OPAQUE and (hole.kind == "value" or embedded):
            uncertain.add(i)
        if not embedded and not atom:
            parts[2 * j + 1] = "/*" + " " * (b - a - 4) + "*/"
            trivia.add(i)
            if hole.kind == "branch":
                branches[a] = j
            if hole.kind in {"branch", "control", "boundary"}:
                cuts.append(a)
        # Preserve both sides of uncertain output, and the whitespace governed
        # by Jinja's explicit trim controls (including the absence of a gap).
        left, right = a, b
        while left and sql[left - 1].isspace():
            left -= 1
        while right < len(sql) and sql[right].isspace():
            right += 1
        if not atom or sql[hole.start + 2] in "-+":
            a = left
        elif not embedded and (hole.kind == "relation" or left and sql[left - 1] in "(,"):
            flexible_edges.add(a)
        if not atom or sql[hole.end - 3] in "-+":
            b = right
        elif not embedded and (hole.kind == "relation" or right < len(sql) and sql[right] in "),"):
            flexible_edges.add(b)
        if embedded:
            a, b = min(a, token.start), max(b, token.end)
        protected.append((a, b))
    # A var can emit a grammar fragment, not just the identifier we used to
    # mask it. Do not infer an implicit AS from that token, even across comments.
    no_prefix: set[int] = set()
    previous = -1
    for i, token in enumerate(probe):
        if i not in trivia and token.kind not in {"whitespace", "comment"}:
            if previous in uncertain:
                no_prefix.add(token.start)
            previous = i
    shadow = "".join(parts)
    arms = set(_case_arm_controls(shadow, branches, dialect))
    if arms:
        cuts = [a for a in cuts if a not in arms]
        for a in arms:
            index = branches[a]
            b = holes[index].end
            if sql[b - 3] not in "-+":
                # Let the native layout indent the SQL arm, never the authored tag.
                protected[index] = (protected[index][0], b)
    merged: list[tuple[int, int]] = []
    for a, b in protected:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return _Mask(shadow, cuts, merged, no_prefix, flexible_edges)


# Supply context only for an explicit SQL clause after a template boundary.
# Never infer that an arbitrary macro emits an expression, column, or alias.
_CLAUSE_CONTEXT = {
    **dict.fromkeys(('WHERE', 'GROUP', 'ORDER', 'HAVING', 'LIMIT', 'OFFSET', 'QUALIFY', 'WINDOW'), 'SELECT 1 FROM t '),
    'AND': 'SELECT 1 WHERE true ', 'OR': 'SELECT 1 WHERE true ',
}


def _balanced_delimiters(shadow: str, dialect: str) -> bool:
    """Check whether (), [], {}, and CASE...END balance across the whole masked SQL."""
    try:
        tokens = [t for t in lex_sql(shadow, dialect=dialect) if t.kind not in {"whitespace", "comment"}]
    except SqlError:
        return False
    stack: list[tuple[str, int]] = [("", 0)]
    prev = ""
    for token in tokens:
        text = token.text
        word = token.text.upper() if token.kind == "word" and prev != "." else ""
        if text in _PAIRS:
            stack.append((_PAIRS[text], 0))
        elif text in (")", "]", "}"):
            close, cases = stack[-1]
            if text != close or cases:
                return False
            stack.pop()
        elif word == "CASE":
            close, cases = stack[-1]
            stack[-1] = (close, cases + 1)
        elif word == "END" and stack[-1][1]:
            close, cases = stack[-1]
            stack[-1] = (close, cases - 1)
        elif text == ";":
            if len(stack) != 1 or stack[0][1]:
                return False
        prev = text
    return len(stack) == 1 and stack[0][1] == 0


def _regions(shadow: str, cuts: list[int], dialect: str, *, strict: bool = False,
             skipped: list[tuple[str, int]] | None = None) -> Iterator[tuple[int, int, str]]:
    """Isolate branches, retaining native statement and opaque-body boundaries."""
    if not cuts:
        yield 0, len(shadow), ""
        return
    for raw in _statements(shadow, dialect, strict=strict):
        tokens = [t for t in raw if t.kind not in {"comment", "whitespace"}]
        if not tokens:
            continue
        head = tokens[0].text.upper()
        if head == "COPY" or any(t.text == "\\" for t in tokens):
            if skipped is not None:
                bad = next((t for t in tokens if t.text == "\\"), tokens[0])
                skipped.append(("COPY and psql commands cannot be formatted automatically", bad.start))
            return
        lo, hi = raw[0].start, raw[-1].end
        # Include a query's original line indentation, never a preceding semicolon.
        while lo and shadow[lo - 1] in " \t":
            lo -= 1
        selected = cuts[bisect_left(cuts, lo):bisect_left(cuts, hi)]
        if not selected:
            yield lo, hi, ""
            continue
        if (head not in {"WITH", "SELECT", "FROM", "JOIN"} and head not in _JOIN_PREFIX
                or any(t.text == ";" for t in tokens)):
            if skipped is not None:
                skipped.append(("This templated SQL statement cannot be formatted automatically", tokens[0].start))
            continue
        if dialect == "sqlite" and any(_SQLITE_PARAMETER_SUFFIX.match(shadow, t.start) for t in tokens):
            if skipped is not None:
                skipped.append(("SQLite parameter suffix syntax cannot be formatted automatically", tokens[0].start))
            continue
        cut_set = set(selected)
        first: Token | None = None
        after_cut = False
        for token in raw:
            if token.start in cut_set and token.kind == "comment":
                if first:
                    yield lo, token.start, _CLAUSE_CONTEXT.get(first.text.upper(), "") if after_cut else ""
                lo, first, after_cut = token.end, None, True
            elif first is None and token.kind not in {"whitespace", "comment"}:
                first = token
        if first:
            yield lo, hi, _CLAUSE_CONTEXT.get(first.text.upper(), "") if after_cut else ""


def dbt_layout_edits(sql: str, dialect: str, start: int, end: int,
                     profile: FormattingProfile, *, strict: bool = False) -> Iterator[LayoutEdit]:
    """Yield ordered native edits only where their complete span is authored SQL."""
    if start >= end:
        return
    if dialect not in {"postgres", "duckdb", "sqlite"}:
        if strict:
            raise DbtFormatError(f"SQL formatting is not supported for dialect '{dialect}'.")
        return
    if len(sql) > _MAX_CHARS:
        raise DbtFormatError("Document exceeds the dbt formatting size limit (starting at line 1).")
    if not _OPEN.search(sql):
        try:
            yield from layout_edits(sql, dialect, start, end, profile, strict=strict)
        except SqlFormatError as exc:
            raise DbtFormatError(str(exc)) from None
        return
    holes = _holes(sql)
    try:
        mask = _mask(sql, holes, dialect)
    except SqlError as exc:
        line, col = line_column(sql, exc.span[0] if exc.span else 0)
        raise DbtFormatError(f"Unclosed SQL quote or comment at line {line}, column {col}.") from None
    ends = [b for _, b in mask.protected]
    newline = _NEWLINE.search(sql)
    buffered: list[LayoutEdit] = []
    skipped: list[tuple[str, int]] = []
    split_errors: list[tuple[str, int]] = []
    handled = 0
    balanced_whole: bool | None = None
    try:
        regions = list(_regions(mask.text, mask.cuts, dialect, strict=strict, skipped=skipped if strict else None))
    except SqlFormatError as exc:
        offset = max(0, min(len(sql), exc.offset)) if exc.offset is not None else 0
        line, col = line_column(sql, offset)
        reason = exc.reason or str(exc).rstrip(".")
        raise DbtFormatError(f"{reason} at line {line}, column {col}.") from None
    for lo, hi, context in regions:
        if hi <= start or end <= lo:
            continue
        # Retain the document's newline convention even for a one-line branch.
        prefix = (newline[0] if newline else "") + context
        base = lo - len(prefix)
        chunk = prefix + mask.text[lo:hi]
        try:
            region_edits = list(layout_edits(chunk, dialect, max(start, lo) - base, min(end, hi) - base,
                                             profile, strict=strict))
        except SqlFormatError as exc:
            authored = max(lo, min(hi, exc.offset + base)) if exc.offset is not None else lo
            line, col = line_column(sql, authored)
            reason = exc.reason or str(exc).rstrip(".")
            if mask.cuts and (
                any(k in reason for k in ("Unclosed", "closing", "CASE"))
                or "not supported" in reason.lower()
            ):
                if balanced_whole is None:
                    balanced_whole = _balanced_delimiters(mask.text, dialect)
                if balanced_whole:
                    split_errors.append(("Cannot format SQL split across Jinja control tags", authored))
                    continue
            raise DbtFormatError(f"{reason} at line {line}, column {col}.") from None
        handled += 1
        for edit in region_edits:
            a, b = edit.start + base, edit.end + base
            i = bisect_right(ends, a) if a != b else bisect_left(ends, a)
            flexible = a in mask.flexible_edges or b in mask.flexible_edges
            if i < len(ends):
                p, q = mask.protected[i]
                if a != b and p < b:
                    continue
                if a == b and p <= a and not (flexible and a in (p, q) and edit.replacement.isspace()):
                    continue
            if a == b and a in mask.no_prefix and edit.replacement.strip().upper() == "AS":
                continue
            # Never erase the only separator between unknown rendered tokens.
            if not edit.replacement and not flexible and (
                    i and ends[i - 1] == a or i < len(ends) and mask.protected[i][0] == b):
                continue
            mapped = LayoutEdit(a, b, edit.replacement)
            if strict:
                buffered.append(mapped)
            else:
                yield mapped
    if strict:
        if split_errors:
            reason, offset = next(((r, pos) for r, pos in split_errors if start <= pos < end), split_errors[0])
            line, col = line_column(sql, offset)
            raise DbtFormatError(f"{reason} at line {line}, column {col}.")
        if handled == 0 and skipped:
            reason, offset = next(((r, pos) for r, pos in skipped if start <= pos < end), skipped[0])
            line, col = line_column(sql, offset)
            raise DbtFormatError(f"{reason} at line {line}, column {col}.")
        yield from buffered
