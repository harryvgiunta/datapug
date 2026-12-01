"""Local layout for query clauses. The database, not the formatter, owns SQL grammar."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import re

from d8r.formatting import DEFAULT_FORMATTING, FormattingProfile
from d8r.sql import SqlError, Token, cte_declarations, lex_sql, split_statements
from d8r.tui.sql_style import style_tokens


@dataclass
class _Scope:
    close: str
    indent: int
    query: bool
    clause: str = ""
    cases: int = 0
    between: bool = False
    wrap_query: bool = False
    projection: list[int] | None = None
    cte_commas: list[int] | None = None
    distinct_on: bool = False
    clause_col: int = 0

    def continuation(self, profile: FormattingProfile) -> int:
        return self.clause_col + profile.continuation_indent + (
            _CLAUSE_WIDTH if profile.clause_alignment == "right" else 0)

    def finish_projection(
        self, end: int, breaks: dict[int, int], groups: list[tuple[list[int], int]],
        profile: FormattingProfile,
    ) -> None:
        if self.projection is None:
            return
        # DuckDB permits a trailing comma, which does not count as another item.
        if self.projection[-1] == end:
            self.projection.pop()
        column = self.continuation(profile)
        if profile.projection_wrap and len(self.projection) >= profile.projection_wrap:
            breaks.update((i, column) for i in self.projection)
        if len(self.projection) > 1 and profile.comma_placement != "preserve":
            groups.append(([i - 1 for i in self.projection[1:]], column))
        self.projection = None
        self.distinct_on = False

    def finish_ctes(self, groups: list[tuple[list[int], int]]) -> None:
        if self.cte_commas:
            groups.append((self.cte_commas, self.indent))
        self.cte_commas = None


_JOIN_PREFIX = frozenset("NATURAL INNER LEFT RIGHT FULL OUTER CROSS ASOF SEMI ANTI POSITIONAL".split())
_SET = frozenset({"UNION", "INTERSECT", "EXCEPT"})
_CLAUSES = frozenset({"WHERE", "HAVING", "WINDOW", "QUALIFY", "LIMIT", "OFFSET"})
_PAIRS = {"(": ")", "[": "]", "{": "}"}
_CLAUSE_WIDTH = 10  # Fixed first-word width, including POSITIONAL and INTERSECT.
_MAX_QUERY_DEPTH = 64
_QUERY_HEADS = frozenset({"SELECT", "WITH"})
_DIALECT_LAYOUTS = {
    "postgres": (_QUERY_HEADS, _CLAUSES - {"QUALIFY"}),
    "duckdb": (_QUERY_HEADS | {"FROM"}, _CLAUSES),
    "sqlite": (_QUERY_HEADS, _CLAUSES - {"QUALIFY", "OFFSET", "WINDOW"}),
}
_CONTINUATIONS = frozenset("SELECT DISTINCT FROM JOIN WHERE HAVING BY ON AND OR".split())
_AND_CLAUSES = frozenset({"WHERE", "HAVING", "ON", "QUALIFY"})


def _clause_column(indent: int, word: str, profile: FormattingProfile) -> int:
    if profile.clause_alignment == "right":
        return indent + _CLAUSE_WIDTH - len(word)
    if profile.clause_alignment == "indented" and word not in {"WITH", "SELECT"}:
        return indent + profile.indent_size
    return indent


def _breaks(
    tokens: list[Token], dialect: str, line_starts: set[int], profile: FormattingProfile,
) -> tuple[dict[int, int], dict[int, int], list[tuple[list[int], int]]] | None:
    """Clause and projection breaks keyed by token index, plus local comma lists."""
    # Qualified names and prefixed parameters can contain clause keywords.
    words = [
        t.text.upper() if t.kind == "word" and not (
            i and (tokens[i - 1].text == "." or
                   (tokens[i - 1].text in {":", "$"} and tokens[i - 1].end == t.start))
        ) else ""
        for i, t in enumerate(tokens)
    ]
    heads, clauses = _DIALECT_LAYOUTS[dialect]
    head = 0
    while dialect != "sqlite" and head < len(tokens) and tokens[head].text == "(":
        head += 1
    if head == len(words) or words[head] not in heads:
        return {}, {}, []
    ctes = dict(cte_declarations(tokens))
    bodies = set(ctes.values())
    scopes = [_Scope("", 0, True)]
    lines: dict[int, int] = {}
    continuations: dict[int, int] = {}
    projections: dict[int, int] = {}
    groups: list[tuple[list[int], int]] = []
    for i, (word, token) in enumerate(zip(words, tokens)):
        scope = scopes[-1]
        text = token.text
        prev = words[i - 1] if i else ""
        following = words[i + 1] if i + 1 < len(words) else ""
        # A projection or relation may already start on its own line. Indent
        # that line under its clause, without changing gaps between literals.
        if i in line_starts and scope.query and scope.clause not in {"", "WITH"} and not scope.cases and (
            prev in _CONTINUATIONS
            or tokens[i - 1].text == "," or text == ","
        ):
            continuations[i] = scope.continuation(profile)
        if text in _PAIRS:
            query = text == "(" and (following in heads or i in bodies)
            depth = scope.indent + (profile.indent_size if query else 0)
            wrap = query and (profile.wrap_ctes if i in bodies else profile.wrap_subqueries)
            scopes.append(_Scope(_PAIRS[text], depth, query, wrap_query=wrap, clause_col=depth))
            if query:
                # Don't turn pathological nesting into quadratically more whitespace.
                if depth > _MAX_QUERY_DEPTH * profile.indent_size:
                    return None
                if wrap or i + 1 in line_starts:
                    lines[i + 1] = _clause_column(depth, following, profile) if following else depth
        elif text in (")", "]", "}"):
            if text != scope.close or scope.cases:
                return None
            scopes.pop()
            parent = scopes[-1]
            if parent.distinct_on:
                # DISTINCT ON (...) is a SELECT modifier, not its first expression.
                parent.projection = [i + 1]
                parent.distinct_on = False
            if scope.query:
                scope.finish_projection(i, projections, groups, profile)
                scope.finish_ctes(groups)
                # The opening delimiter's wrapping policy also controls its closing break.
                if scope.wrap_query or i in line_starts:
                    lines[i] = parent.indent
        elif word == "CASE":
            scope.cases += 1
        elif scope.cases:
            if profile.wrap_case and word in {"WHEN", "ELSE", "END"}:
                lines[i] = scope.indent + profile.continuation_indent * (
                    scope.cases + (word != "END"))
            if word == "END":
                scope.cases -= 1
        elif not scope.query:
            continue
        elif i in ctes and i and tokens[i - 1].text == ",":
            if profile.wrap_ctes or i in line_starts:
                lines[i] = scope.indent
            if profile.comma_placement != "preserve":
                if scope.cte_commas is None:
                    scope.cte_commas = []
                scope.cte_commas.append(i - 1)
        elif word == "SELECT" or (word == "WITH" and (i == head or tokens[i - 1].text == "(")):
            scope.finish_projection(i, projections, groups, profile)
            scope.finish_ctes(groups)
            column = _clause_column(scope.indent, word, profile)
            if (i in lines or i in line_starts or not i or
                    word == "SELECT" and tokens[i - 1].text != "("):
                lines[i] = column
            scope.clause_col = scope.indent
            scope.clause = word
            if word == "SELECT":
                first = i + 1 + int(following in {"ALL", "DISTINCT"})
                scope.projection = [first]
                scope.distinct_on = (following == "DISTINCT" and first + 1 < len(tokens)
                                     and words[first] == "ON" and tokens[first + 1].text == "(")
        elif word == "FROM" and not (
            words[i - 2:i] == ["IS", "DISTINCT"] or words[i - 3:i] == ["IS", "NOT", "DISTINCT"]
        ):
            scope.finish_projection(i, projections, groups, profile)
            scope.finish_ctes(groups)
            column = _clause_column(scope.indent, word, profile)
            if i in lines or i in line_starts or not i or tokens[i - 1].text != "(":
                lines[i] = column
            scope.clause_col = scope.indent + (profile.indent_size if profile.clause_alignment == "indented" else 0)
            scope.clause = word
        elif word == "JOIN" and scope.clause in {"FROM", "JOIN", "ON"}:
            first = i
            while first and words[first - 1] in _JOIN_PREFIX:
                first -= 1
            if profile.wrap_joins or first in line_starts:
                lines[first] = _clause_column(scope.indent, words[first], profile)
            scope.clause_col = scope.indent + (profile.indent_size if profile.clause_alignment == "indented" else 0)
            scope.clause = word
        elif word == "ON" and scope.clause == "JOIN":
            scope.clause_col += profile.continuation_indent
            if profile.wrap_join_conditions or i in line_starts:
                lines[i] = scope.clause_col + (_CLAUSE_WIDTH - len(word) if profile.clause_alignment == "right" else 0)
            scope.clause = word
        elif (word in _SET or word in clauses or
              (word in {"ORDER", "GROUP"} and following == "BY") or
              (word == "OFFSET" and scope.clause == "LIMIT") or
              (word == "WINDOW" and i + 3 < len(tokens) and words[i + 2] == "AS"
               and tokens[i + 3].text == "(")):
            scope.finish_projection(i, projections, groups, profile)
            lines[i] = _clause_column(scope.indent, word, profile)
            scope.clause_col = scope.indent + (profile.indent_size if profile.clause_alignment == "indented" else 0)
            scope.clause = word
        elif scope.projection is not None and (
            (dialect == "postgres" and word == "INTO") or
            (dialect != "sqlite" and word == "FETCH" and following in {"FIRST", "NEXT"}) or
            (dialect == "postgres" and word == "FOR" and following in {"UPDATE", "SHARE", "NO", "KEY"})
        ):
            scope.finish_projection(i, projections, groups, profile)
        elif text == "," and scope.projection is not None:
            scope.projection.append(i + 1)
        elif word == "BETWEEN":
            scope.between = True
            continue
        elif word in {"AND", "OR"}:
            if (not scope.between and scope.clause in _AND_CLAUSES and
                    (profile.predicate_break == "and_or" or
                     word == "AND" and profile.predicate_break == "and" or
                     profile.predicate_break == "preserve" and i in line_starts)):
                column = scope.clause_col if scope.clause == "ON" else scope.clause_col + profile.continuation_indent
                lines[i] = column + (_CLAUSE_WIDTH if profile.clause_alignment == "right" else 0)
            if word == "AND":
                scope.between = False
        else:
            continue
        if i in lines and word != "AND":
            scope.between = False
    if len(scopes) != 1 or scopes[0].cases:
        return None
    scopes[0].finish_projection(len(tokens), projections, groups, profile)
    scopes[0].finish_ctes(groups)
    return continuations | lines, projections, groups


@dataclass(frozen=True)
class LayoutEdit:
    start: int
    end: int
    replacement: str


def _statements(sql: str, dialect: str) -> Iterator[list[Token]]:
    # Use native compound-statement boundaries, not a naive semicolon split. Locate
    # them on real token boundaries: the next query might also occur inside a comment.
    try:
        statements = split_statements(sql, dialect=dialect)
        raw = lex_sql(sql, dialect=dialect)
    except SqlError:
        return  # Incomplete quote, comment or dollar body: don't guess its boundary.
    # Without server settings an ordinary PostgreSQL string containing a backslash
    # before a quote has two possible boundaries (standard_conforming_strings).
    if dialect == "postgres" and any(t.kind == "string" and t.text.startswith("'") and "\\'" in t.text
                                     for t in raw):
        return
    pos = 0
    for statement in statements:
        while pos < len(raw):
            while pos < len(raw) and raw[pos].kind == "whitespace":
                pos += 1
            significant = pos
            while significant < len(raw) and raw[significant].kind in {"whitespace", "comment"}:
                significant += 1
            if significant == len(raw):
                return
            if raw[significant].text != ";":
                break
            pos = significant + 1  # An empty or comment-only statement.
        first = pos
        boundary = raw[pos].start + len(statement)
        while pos < len(raw) and raw[pos].start < boundary:
            pos += 1
        yield list(raw[first:pos])


def _indent(column: int, profile: FormattingProfile) -> str:
    if profile.use_tabs:
        tabs, spaces = divmod(column, 4)
        return "\t" * tabs + " " * spaces
    return " " * column


def _line_end(gap: str) -> int:
    return max(gap.rfind("\n"), gap.rfind("\r")) + 1


def _comma_gaps(
    sql: str, tokens: list[Token], groups: list[tuple[list[int], int]],
    breaks: dict[int, int], profile: FormattingProfile, newline: str, start: int, end: int,
) -> dict[int, str]:
    """Move only selected, comment-free line breaks on either side of a list comma."""
    replacements: dict[int, str] = {}
    for commas, column in groups:
        leading = trailing = 0
        sites: list[tuple[int, str, str]] = []
        for i in commas:
            before = sql[tokens[i - 1].end:tokens[i].start]
            after = sql[tokens[i].end:tokens[i + 1].start]
            if before.strip(" \t\r\n") or after.strip(" \t\r\n"):
                continue  # Comments separate the comma from the adjacent item.
            # Preserve blank lines, even when different line endings occur together.
            if len(re.findall(r"\r\n|\r|\n", before)) > 1 or len(re.findall(r"\r\n|\r|\n", after)) > 1:
                continue
            leading += bool(_line_end(before) and not _line_end(after))
            trailing += bool(_line_end(after) and not _line_end(before))
            if start <= tokens[i - 1].end and tokens[i + 1].start < end:
                sites.append((i, before, after))
        use_leading = profile.comma_placement == "leading" or (
            profile.comma_placement == "auto" and leading > trailing)
        for i, before, after in sites:
            if not (_line_end(before) or _line_end(after) or i in breaks or i + 1 in breaks):
                continue
            target = before if use_leading else after
            source = after if use_leading else before
            line = target[:_line_end(target)] or source[:_line_end(source)] or newline
            if use_leading:
                replacements[i] = line + _indent(column, profile)
                replacements[i + 1] = "" if profile.comma_spacing == "compact" else " "
            else:
                replacements[i] = ""
                replacements[i + 1] = line + _indent(column, profile)
    return replacements


_BINARY_OPERATORS = frozenset({"+", "-", "*", "/", "%", "=", "<", ">", "<=", ">=", "<>", "!=", "||"})
_EXPR_BOUNDARIES = (_CONTINUATIONS | _JOIN_PREFIX | _SET | _CLAUSES | frozenset({
    "WITH", "CASE", "WHEN", "THEN", "ELSE", "NOT", "BETWEEN", "IS", "IN", "LIKE",
    "ILIKE", "AS", "ALL", "GROUP", "ORDER", "INTO", "RETURNING", "SET", "VALUES",
}))


def _binary_operator(tokens: list[Token], i: int) -> bool:
    if not 0 < i < len(tokens) - 1 or tokens[i].text not in _BINARY_OPERATORS:
        return False
    left, right = tokens[i - 1], tokens[i + 1]
    # A comparison or arithmetic operator between recognizable operands. Leave
    # prefix/postfix, custom operators, wildcard stars and parameters alone.
    # In particular never remove gaps between two operator tokens (--, /*, ...).
    return ((left.kind in {"word", "number", "string", "quoted_identifier", "dollar_string"}
             and left.text.upper() not in _EXPR_BOUNDARIES or left.text in {")", "]", "}"})
            and (right.kind in {"word", "number", "string", "quoted_identifier", "dollar_string"}
                 and right.text.upper() not in _EXPR_BOUNDARIES or right.text == "("))


def _spacing(tokens: list[Token], i: int, profile: FormattingProfile) -> str | None:
    left, right = tokens[i - 1].text, tokens[i].text
    if profile.comma_spacing != "preserve":
        if right == ",":
            return ""
        if left == ",":
            return " " if profile.comma_spacing == "space" else ""
    if profile.parenthesis_spacing != "preserve" and (left == "(" or right == ")"):
        return " " if profile.parenthesis_spacing == "space" and (left, right) != ("(", ")") else ""
    if profile.operator_spacing != "preserve" and (
        _binary_operator(tokens, i - 1) or _binary_operator(tokens, i)
    ):
        return " " if profile.operator_spacing == "space" else ""
    return None


def layout_edits(
    sql: str, dialect: str, start: int, end: int, profile: FormattingProfile = DEFAULT_FORMATTING,
) -> Iterator[LayoutEdit]:
    """Plan ordered edits inside [start, end), lexing the whole draft for context."""
    if dialect not in _DIALECT_LAYOUTS or start == end:
        return
    newline_match = re.search(r"\r\n|\r|\n", sql)
    newline = newline_match[0] if newline_match else "\n"
    semantic = profile.always_as or any(case != "preserve" for case in (
        profile.keyword_case, profile.alias_case, profile.identifier_case, profile.type_case))
    spacing = any(mode != "preserve" for mode in (
        profile.operator_spacing, profile.comma_spacing, profile.parenthesis_spacing))
    for raw in _statements(sql, dialect):
        if raw[0].start >= end:
            break
        significant = [i for i, t in enumerate(raw) if t.kind not in {"whitespace", "comment"}]
        tokens = [raw[i] for i in significant]
        if not tokens:
            continue
        # COPY payloads and shell commands can contain arbitrary text that looks like SQL.
        if tokens[0].text.upper() == "COPY" or any(t.text == "\\" for t in tokens):
            break
        if raw[-1].end <= start:
            continue
        # SQLite's Tcl-style named parameter suffix is opaque, not a SQL subquery.
        if dialect == "sqlite" and re.search(r"[$:@][\w:$]+\(", sql[raw[0].start:raw[-1].end]):
            continue
        # Native routine and trigger bodies need not consist of standalone SQL
        # statements. Never interpret their contents as the outer query.
        if any(t.text == ";" for t in tokens):
            continue
        if tokens[0].text.upper() == "CREATE" and any(
            t.text.upper() in {"FUNCTION", "PROCEDURE", "TRIGGER", "RULE"} for t in tokens[1:5]
        ):
            continue
        line_starts = {i for i, j in enumerate(significant) if j and raw[j - 1].kind == "whitespace"
                       and _line_end(raw[j - 1].text)}
        plan = _breaks(tokens, dialect, line_starts, profile)
        if plan is None:
            continue
        breaks, projections, groups = plan
        breaks.update(projections)
        head = 0
        while dialect != "sqlite" and head < len(tokens) and tokens[head].text == "(":
            head += 1
        query = head < len(tokens) and tokens[head].text.upper() in _DIALECT_LAYOUTS[dialect][0]
        comma_gaps = _comma_gaps(sql, tokens, groups, breaks, profile, newline, start, end)
        replacements, prefixes = style_tokens(sql, tokens, dialect, profile) if semantic else ({}, {})
        for i, raw_index in enumerate(significant):
            token = tokens[i]
            at = token.start
            previous = raw[raw_index - 1] if raw_index else None
            before = previous.start if previous is not None and previous.kind == "whitespace" else at
            gap = sql[before:at]
            replacement = gap
            if i == 0:
                # A right-aligned head has horizontal padding even at the start
                # of a document. Leave a same-line statement separator untouched.
                if query and i in breaks and profile.clause_alignment == "right":
                    head_before = at
                    while head_before and sql[head_before - 1] in " \t":
                        head_before -= 1
                    if (not head_before or sql[head_before - 1] in "\r\n") and start <= head_before and at < end:
                        before = head_before
                        gap = sql[before:at]
                        replacement = _indent(breaks[i], profile)
            elif start <= before and at < end and not gap.strip(" \t\r\n"):
                if i in comma_gaps:
                    replacement = comma_gaps[i]
                elif i in breaks:
                    # Insert absent whitespace only at known boundaries. A tight
                    # @name can lex differently once separated from a word.
                    if (gap or previous is not None and previous.text in {"(", ")", ","}
                            or token.text == ")" or i in projections and token.text != "@"):
                        after_break = _line_end(gap)
                        replacement = (gap[:after_break] if after_break else newline) + _indent(breaks[i], profile)
                elif (query and spacing and not _line_end(gap) and previous is not None and
                      (previous == tokens[i - 1] or previous.kind == "whitespace" and
                       raw_index >= 2 and raw[raw_index - 2] == tokens[i - 1])):
                    # Spacing never crosses a comment or an existing line ending.
                    adjusted = _spacing(tokens, i, profile)
                    if adjusted is not None:
                        replacement = adjusted
            if replacement != gap:
                yield LayoutEdit(before, at, replacement)
            if start <= at and token.end <= end:
                if prefix := prefixes.get(i):
                    if not replacement and previous is not None:
                        prefix = " " + prefix
                    yield LayoutEdit(at, at, prefix)
                if i in replacements:
                    yield LayoutEdit(at, token.end, replacements[i])


def format_sql(
    sql: str, dialect: str = "postgres", profile: FormattingProfile = DEFAULT_FORMATTING,
) -> str:
    """Format a draft without executing SQL or regenerating its native syntax."""
    chunks: list[str] = []
    last = 0
    for edit in layout_edits(sql, dialect, 0, len(sql), profile):
        chunks.extend((sql[last:edit.start], edit.replacement))
        last = edit.end
    chunks.append(sql[last:])
    return "".join(chunks)


