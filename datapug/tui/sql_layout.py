"""Local layout for query clauses. The database, not the formatter, owns SQL grammar."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import re

from rich.cells import cell_len

from datapug.formatting import DEFAULT_FORMATTING, FormattingProfile
from datapug.sql import SqlError, Token, cte_declarations, lex_sql, line_column, statement_spans
from datapug.tui.sql_style import _JOIN_PREFIX, formatting_head, style_tokens


class FormatError(ValueError):
    """Base error for offline SQL and template formatters."""


class SqlFormatError(FormatError):
    """A source-free SQL formatting diagnostic suitable for display in the editor."""

    def __init__(self, message: str, *, offset: int | None = None, reason: str = "") -> None:
        super().__init__(message)
        self.offset = offset
        self.reason = reason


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
    dml: str = ""
    open_at: int = -1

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


_SET = frozenset({"UNION", "INTERSECT", "EXCEPT"})
_CLAUSES = frozenset({"WHERE", "HAVING", "WINDOW", "QUALIFY", "LIMIT", "OFFSET"})
_PAIRS = {"(": ")", "[": "]", "{": "}"}
_CLAUSE_WIDTH = 10  # Fixed first-word width, including POSITIONAL and INTERSECT.
_MAX_QUERY_DEPTH = 64
_QUERY_HEADS = frozenset({"SELECT", "WITH", "VALUES"})
_DML = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE", "REPLACE"})
_DIALECT_LAYOUTS = {
    "postgres": (_QUERY_HEADS, _CLAUSES - {"QUALIFY"}),
    "duckdb": (_QUERY_HEADS | {"FROM"}, _CLAUSES),
    "sqlite": (_QUERY_HEADS, _CLAUSES - {"QUALIFY", "OFFSET", "WINDOW"}),
}
_CONTINUATIONS = frozenset("SELECT DISTINCT FROM JOIN WHERE HAVING BY ON AND OR".split())
_AND_CLAUSES = frozenset({"WHERE", "HAVING", "ON", "QUALIFY"})
_SQLITE_PARAMETER_SUFFIX = re.compile(r"[$:@][\w:$\x80-\U0010ffff]+\(")


def _clause_column(indent: int, word: str, profile: FormattingProfile) -> int:
    if profile.clause_alignment == "right":
        return indent + _CLAUSE_WIDTH - len(word)
    if profile.clause_alignment == "indented" and word not in {"WITH", "SELECT"}:
        return indent + profile.indent_size
    return indent


@dataclass
class _CaseLayout:
    # Token -> enclosing CASE. A root opener owns itself.
    owners: dict[int, int] = field(default_factory=dict)
    inline: set[int] = field(default_factory=set)


def _breaks(
    tokens: list[Token], head: int, dialect: str, line_starts: set[int], profile: FormattingProfile,
    cases: _CaseLayout | None, base_indent: int, *, sql: str = "", strict: bool = False,
) -> tuple[dict[int, int], dict[int, int], list[tuple[list[int], int]]] | None:
    """Clause and projection breaks keyed by token index, plus local comma lists."""
    def fail(reason: str, offset: int) -> None:
        if strict:
            line, col = line_column(sql, offset)
            raise SqlFormatError(f"{reason} at line {line}, column {col}.", offset=offset, reason=reason)

    # Qualified names and prefixed parameters can contain clause keywords.
    words = [
        t.text.upper() if t.kind == "word" and not (
            i and (tokens[i - 1].text == "." or
                   (tokens[i - 1].text in {":", "$"} and tokens[i - 1].end == t.start))
        ) else ""
        for i, t in enumerate(tokens)
    ]
    heads, clauses = _DIALECT_LAYOUTS[dialect]
    if words[head] == "CREATE":  # Table definitions have no query clauses at their root.
        return {}, {}, []
    ctes = dict(cte_declarations(tokens))
    bodies = set(ctes.values())
    root_clause = 'FROM' if words[head] in _JOIN_PREFIX or words[head] == 'JOIN' else ''
    scopes = [_Scope('', base_indent, True, root_clause, clause_col=base_indent)]
    lines: dict[int, int] = {}
    continuations: dict[int, int] = {}
    projections: dict[int, int] = {}
    groups: list[tuple[list[int], int]] = []
    case_stack: list[int] = []
    open_cases: list[int] = []
    range_separator = -2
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
            table_group = (text == '(' and not query and i > 0 and not scope.cases
                           and scope.clause in {'FROM', 'JOIN'}
                           and (prev in {'FROM', 'JOIN', 'LATERAL', 'ONLY'} or tokens[i - 1].text in {'(', ','}))
            depth = scope.indent + (profile.indent_size if query or table_group else 0)
            if depth - base_indent > _MAX_QUERY_DEPTH * profile.indent_size:
                fail("Query nesting exceeds the formatting depth limit", token.start)
                return None
            wrap = query and (profile.wrap_ctes if i in bodies else profile.wrap_subqueries)
            grouped = (text == "(" and not query and not scope.cases and not scope.between
                       and i - 1 != range_separator and scope.clause in _AND_CLAUSES
                       and (prev in {"WHERE", "HAVING", "QUALIFY", "ON", "AND", "OR", "NOT"}
                            or i and tokens[i - 1].text == "("))
            clause = 'FROM' if table_group else scope.clause if grouped else ''
            scopes.append(_Scope(_PAIRS[text], depth, query, clause, wrap_query=wrap,
                                 clause_col=scope.clause_col if grouped else depth, open_at=i))
            if query:
                if wrap or i + 1 in line_starts:
                    lines[i + 1] = _clause_column(depth, following, profile) if following else depth
        elif text in (")", "]", "}"):
            if text != scope.close or scope.cases:
                if scope.cases:
                    fail(f"Unclosed CASE expression before closing '{text}'", token.start)
                elif scope.close:
                    fail(f"Mismatched closing '{text}' (expected '{scope.close}')", token.start)
                else:
                    fail(f"Unexpected closing '{text}'", token.start)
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
            open_cases.append(i)
            if cases is not None:
                if len(case_stack) >= _MAX_QUERY_DEPTH:
                    fail("CASE nesting exceeds the formatting depth limit", token.start)
                    return None
                cases.owners[i] = case_stack[-1] if case_stack else i
                case_stack.append(i)
                if i != head and (len(case_stack) > 1 or i in line_starts or
                                  scope.projection and scope.projection[-1] == i):
                    lines[i] = scope.continuation(profile)
                cases.inline.add(i + 1)  # Simple CASE keeps its selector beside it.
            continue  # A CASE operand must not consume an enclosing BETWEEN's AND.
        elif scope.cases:
            if cases is not None:
                if word in {"WHEN", "ELSE", "END"}:
                    cases.owners[i] = case_stack[-1]
                    lines[i] = 0 if word == "END" else profile.indent_size
                if word == "END":
                    case_stack.pop()
                    if following == "AS" and i + 2 < len(tokens) and tokens[i + 2].kind in {
                        "word", "quoted_identifier", "string",
                    }:
                        cases.inline.update((i + 1, i + 2))
                elif word == "THEN":
                    cases.inline.update((i, i + 1))
                elif word in {"WHEN", "ELSE"}:
                    cases.inline.add(i + 1)
            if word == "END":
                scope.cases -= 1
                if open_cases:
                    open_cases.pop()
            continue
        elif i == head and word in {"AND", "OR", "ON"}:
            scope.clause = "ON" if word == "ON" else "WHERE"
            lines[i] = _clause_column(scope.indent, word, profile)
        elif scope.clause in _AND_CLAUSES and word == "BETWEEN":
            scope.between = True
        elif scope.clause in _AND_CLAUSES and word in {"AND", "OR"}:
            if not scope.between and (profile.predicate_break == "and_or" or
                    word == "AND" and profile.predicate_break == "and" or
                    profile.predicate_break == "preserve" and i in line_starts):
                column = scope.clause_col if scope.clause == "ON" else scope.clause_col + profile.continuation_indent
                lines[i] = column + (_CLAUSE_WIDTH if profile.clause_alignment == "right" else 0)
            if word == "AND" and scope.between:
                range_separator = i
                scope.between = False
        elif word == 'JOIN' and scope.clause in {'FROM', 'JOIN', 'ON', 'USING'}:
            first = i
            while first and words[first - 1] in _JOIN_PREFIX:
                first -= 1
            if profile.wrap_joins or first == head or first in line_starts:
                lines[first] = _clause_column(scope.indent, words[first], profile)
            scope.clause_col = scope.indent + (profile.indent_size if profile.clause_alignment == 'indented' else 0)
            scope.clause = word
        elif scope.clause == 'JOIN' and (
            word == 'ON' and not (scope.dml and following == 'CONFLICT') or
            word == 'USING' and i + 1 < len(tokens) and tokens[i + 1].text == '('
        ):
            scope.clause_col += profile.continuation_indent
            if profile.wrap_join_conditions or i in line_starts:
                lines[i] = scope.clause_col + (_CLAUSE_WIDTH - len(word) if profile.clause_alignment == 'right' else 0)
            scope.clause = word
        elif not scope.query:
            continue
        elif i in ctes and i and tokens[i - 1].text == ",":
            if profile.wrap_ctes or i in line_starts:
                lines[i] = scope.indent
            if profile.comma_placement != "preserve":
                if scope.cte_commas is None:
                    scope.cte_commas = []
                scope.cte_commas.append(i - 1)
        elif (word in _DML or word == "VALUES") and (
            i == head or scope.clause == "WITH" or not scope.clause and i and tokens[i - 1].text == "("
        ):
            scope.finish_ctes(groups)
            scope.clause = word
            scope.dml = word if word in _DML else ""
            if i == head or tokens[i - 1].text != "(":
                lines[i] = _clause_column(scope.indent, word, profile)
        elif word == "FROM" and prev == "DELETE" and scope.clause == "DELETE":
            scope.clause = word
        elif word == "ON" and scope.dml == "MERGE" and scope.clause == "MERGE":
            scope.clause = word
        elif word == "WHEN" and scope.dml == "MERGE":
            scope.clause = word
        elif scope.dml and (word == "RETURNING" or word == "ON" and following == "CONFLICT"
                            or word == "DO" and following in {"UPDATE", "NOTHING"}):
            scope.finish_projection(i, projections, groups, profile)
            scope.clause = word if word != "ON" else "CONFLICT"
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
        else:
            continue
        if i in lines and word != "AND":
            scope.between = False
    if len(scopes) != 1 or scopes[0].cases:
        if scopes[-1].cases and open_cases:
            fail("Unclosed CASE expression starting", tokens[open_cases[-1]].start)
        elif len(scopes) != 1 and scopes[-1].open_at >= 0:
            opener = tokens[scopes[-1].open_at]
            fail(f"Unclosed '{opener.text}' starting", opener.start)
        return None
    scopes[0].finish_projection(len(tokens), projections, groups, profile)
    scopes[0].finish_ctes(groups)
    return continuations | lines, projections, groups


@dataclass(frozen=True)
class LayoutEdit:
    start: int
    end: int
    replacement: str


def _statements(sql: str, dialect: str, *, strict: bool = False) -> Iterator[tuple[Token, ...]]:
    try:
        raw = lex_sql(sql, dialect=dialect)
    except SqlError as exc:
        if strict:
            offset = exc.span[0] if exc.span else 0
            reason = str(exc).rstrip(".") or "Invalid SQL syntax"
            line, col = line_column(sql, offset)
            raise SqlFormatError(f"{reason} at line {line}, column {col}.", offset=offset, reason=reason) from None
        return  # Incomplete quote, comment or dollar body: don't guess its boundary.
    # Without server settings an ordinary PostgreSQL string containing a backslash
    # before a quote has two possible boundaries (standard_conforming_strings).
    if dialect == "postgres":
        ambiguous = next((t for t in raw if t.kind == "string" and t.text.startswith("'") and "\\'" in t.text), None)
        if ambiguous is not None:
            if strict:
                reason = "PostgreSQL backslash-escaped string cannot be formatted safely without server settings"
                line, col = line_column(sql, ambiguous.start)
                raise SqlFormatError(f"{reason} at line {line}, column {col}.",
                                     offset=ambiguous.start, reason=reason)
            return
    for span in statement_spans(raw, dialect=dialect):
        yield raw[span.start:span.stop]


def _indent(column: int, profile: FormattingProfile) -> str:
    if profile.use_tabs:
        tabs, spaces = divmod(column, 4)
        return "\t" * tabs + " " * spaces
    return " " * column


def _line_end(gap: str) -> int:
    return max(gap.rfind("\n"), gap.rfind("\r")) + 1


def _end_column(text: str, column: int) -> int:
    """Advance a terminal column across untouched SQL or a whitespace edit."""
    if offset := _line_end(text):
        text, column = text[offset:], 0
    if '\t' not in text:
        return column + cell_len(text)
    pieces = iter(text.split('\t'))
    column += cell_len(next(pieces))
    for piece in pieces:
        column += 4 - column % 4 + cell_len(piece)
    return column


_ONE_NEWLINE = re.compile(r"[ \t]*(?:\r\n|\r|\n)[ \t]*\Z")
_CASE_WORD = re.compile(r"\bCASE\b", re.I | re.ASCII)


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
_OPERATOR_CHARS = frozenset("+-*/<>=~!@#%^&|`?")
_OPERANDS = frozenset({"word", "number", "string", "quoted_identifier", "dollar_string", "parameter"})
_EXPR_BOUNDARIES = (_CONTINUATIONS | _JOIN_PREFIX | _SET | _CLAUSES | frozenset({
    "WITH", "CASE", "WHEN", "THEN", "ELSE", "NOT", "BETWEEN", "IS", "IN", "LIKE",
    "ILIKE", "AS", "ALL", "GROUP", "ORDER", "INTO", "RETURNING", "SET", "VALUES",
}))


def _binary_operator(tokens: list[Token], i: int, dialect: str) -> bool:
    if not 0 < i < len(tokens) - 1 or tokens[i].text not in _BINARY_OPERATORS:
        return False
    left, right = tokens[i - 1], tokens[i + 1]
    # Compacting a sign after the lexer split 1e or 1.e must not create a new numeric token.
    if (left.text.upper() == "E" and i >= 2 and tokens[i - 2].kind == "number"
            and tokens[i - 2].end == left.start and tokens[i].text in {"+", "-"}):
        return False
    # $1, :name and ?1 can span multiple native tokens. Recognize the operand
    # boundary without changing any whitespace inside the parameter.
    parameter = (right.text in {"$", ":"} and i + 2 < len(tokens) and
                 right.end == tokens[i + 2].start and tokens[i + 2].kind in {"word", "number"})
    question = dialect != "postgres"  # PostgreSQL uses ? as an operator, not a positional parameter.
    return ((left.kind in _OPERANDS and left.text.upper() not in _EXPR_BOUNDARIES
             or left.text in {")", "]", "}"} or question and left.text == "?")
            and (right.kind in _OPERANDS and right.text.upper() not in _EXPR_BOUNDARIES
                 or right.text == "(" or question and right.text == "?" or parameter))


def _spacing(tokens: list[Token], i: int, gap: str, dialect: str, profile: FormattingProfile) -> str:
    left, right = tokens[i - 1].text, tokens[i].text
    if profile.comma_spacing != "inherit" and (left == "," or right == ","):
        if profile.comma_spacing == "preserve":
            return gap
        return " " if left == "," and profile.comma_spacing == "space" else ""
    if profile.parenthesis_spacing != "inherit" and (left == "(" or right == ")"):
        if profile.parenthesis_spacing == "preserve":
            return gap
        return " " if profile.parenthesis_spacing == "space" and (left, right) != ("(", ")") else ""
    if profile.operator_spacing == "preserve" and (
        tokens[i - 1].kind == "symbol" and left[0] in _OPERATOR_CHARS
        or tokens[i].kind == "symbol" and right[0] in _OPERATOR_CHARS
    ):
        return gap
    if profile.operator_spacing in {"space", "compact"} and (
        _binary_operator(tokens, i - 1, dialect) or _binary_operator(tokens, i, dialect)
    ):
        if (tokens[i - 1].kind == "symbol" and left[-1] in _OPERATOR_CHARS and
                tokens[i].kind in {"symbol", "parameter"} and right[0] in _OPERATOR_CHARS):
            return " " if gap else ""  # Keep --, /*, <@, =?, etc. lexically distinct.
        return " " if profile.operator_spacing == "space" else ""
    return " " if gap and profile.normalize_spacing else gap


def layout_edits(
    sql: str, dialect: str, start: int, end: int, profile: FormattingProfile = DEFAULT_FORMATTING,
    *, strict: bool = False,
) -> Iterator[LayoutEdit]:
    """Plan ordered edits inside [start, end), lexing the whole draft for context."""
    if start >= end:
        return
    if dialect not in _DIALECT_LAYOUTS:
        if strict:
            raise SqlFormatError(f"SQL formatting is not supported for dialect '{dialect}'.")
        return
    newline_match = re.search(r"\r\n|\r|\n", sql)
    newline = newline_match[0] if newline_match else "\n"
    semantic = profile.always_as or any(case != "preserve" for case in (
        profile.keyword_case, profile.alias_case, profile.identifier_case, profile.type_case))
    spacing = profile.normalize_spacing or any(mode in {"compact", "space"} for mode in (
        profile.operator_spacing, profile.comma_spacing, profile.parenthesis_spacing))
    wrap_cases = profile.wrap_case and _CASE_WORD.search(sql) is not None
    output_at = column = 0  # Measured lazily, only at edits and CASE openers.
    buffered: list[LayoutEdit] = []
    handled = 0
    skipped: tuple[str, int] | None = None
    for raw in _statements(sql, dialect, strict=strict):
        if raw[0].start >= end:
            break
        significant = [i for i, t in enumerate(raw) if t.kind not in {"whitespace", "comment"}]
        tokens = [raw[i] for i in significant]
        if not tokens:
            continue
        # COPY payloads and shell commands can contain arbitrary text that looks like SQL.
        if tokens[0].text.upper() == "COPY" or any(t.text == "\\" for t in tokens):
            if raw[-1].end > start and skipped is None:
                bad = next((t for t in tokens if t.text == "\\"), tokens[0])
                skipped = ("COPY and psql commands cannot be formatted automatically", bad.start)
            break
        if raw[-1].end <= start:
            continue
        # SQLite's Tcl-style named parameter suffix is opaque, not a SQL subquery.
        if dialect == "sqlite" and any(
            _SQLITE_PARAMETER_SUFFIX.match(sql, t.start if t.kind == "parameter" else t.end - 1)
            for t in tokens if t.kind == "parameter" or t.kind == "symbol" and t.text[-1] in "$:@"
        ):
            if skipped is None:
                skipped = ("SQLite parameter suffix syntax cannot be formatted automatically", tokens[0].start)
            continue
        # Native routine and trigger bodies need not consist of standalone SQL
        # statements. Never interpret their contents as the outer query.
        if any(t.text == ";" for t in tokens):
            if skipped is None:
                skipped = ("Compound routine or trigger bodies cannot be formatted automatically", tokens[0].start)
            continue
        head = formatting_head(tokens, dialect)
        if head is None:
            if skipped is None:
                skipped = ("This SQL statement type is not supported by the formatter", tokens[0].start)
            continue
        line_starts = {i for i, j in enumerate(significant) if j and raw[j - 1].kind == "whitespace"
                       and _line_end(raw[j - 1].text)}
        cases = _CaseLayout() if wrap_cases else None
        base_indent = 0
        fragment = tokens[head].text.upper() in _JOIN_PREFIX or tokens[head].text.upper() in {'JOIN', 'FROM'}
        if fragment:
            at = tokens[head].start
            first = at
            while first and sql[first - 1] in ' \t':
                first -= 1
            if first < at and (not first or sql[first - 1] in '\r\n'):
                base_indent = max(0, len(sql[first:at].expandtabs(4)) - _clause_column(0, tokens[head].text, profile))
        plan = _breaks(tokens, head, dialect, line_starts, profile, cases, base_indent, sql=sql, strict=strict)
        if plan is None:
            continue
        handled += 1
        breaks, projections, groups = plan
        breaks.update(projections)
        comma_gaps = _comma_gaps(sql, tokens, groups, breaks, profile, newline, start, end)
        replacements, prefixes = style_tokens(sql, tokens, dialect, profile) if semantic else ({}, {})
        case_columns: dict[int, int] = {}
        for i, raw_index in enumerate(significant):
            token = tokens[i]
            at = token.start
            previous = raw[raw_index - 1] if raw_index else None
            before = previous.start if previous is not None and previous.kind == "whitespace" else at
            gap = sql[before:at]
            owner = cases.owners.get(i) if cases is not None else None
            opener = owner is not None and token.text.upper() == "CASE"
            replacement = gap
            if i == 0:
                # A right-aligned head has horizontal padding even at the start
                # of a document. Leave a same-line statement separator untouched.
                if i in breaks and (profile.clause_alignment == 'right' or fragment and profile.clause_alignment == 'indented'):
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
                    if (gap or owner is not None or previous is not None and previous.text in {"(", ")", ","}
                            or token.text == ")" or i in projections and token.text != "@"):
                        indent = breaks[i]
                        if owner is not None and owner != i:
                            base = case_columns[owner]
                            indent = max(indent, base + 2 * profile.indent_size) if opener else base + indent
                        after_break = _line_end(gap)
                        replacement = (gap[:after_break] if after_break else newline) + _indent(indent, profile)
                elif (cases is not None and i in cases.inline and before == tokens[i - 1].end
                      and _ONE_NEWLINE.fullmatch(gap)):
                    replacement = " "  # Never join across a comment, blank line, or literal boundary.
                elif (spacing and not _line_end(gap) and previous is not None and
                      (previous == tokens[i - 1] or previous.kind == "whitespace" and
                       raw_index >= 2 and raw[raw_index - 2] == tokens[i - 1])):
                    # Spacing never crosses a comment or an existing line ending.
                    replacement = _spacing(tokens, i, gap, dialect, profile)
            prefix = prefixes.get(i, "") if start <= at and token.end <= end else ""
            if prefix and not replacement and previous is not None:
                prefix = " " + prefix
            if wrap_cases and (opener or replacement != gap or prefix):
                column = _end_column(replacement, _end_column(sql[output_at:before], column))
                output_at = at
                if opener:
                    # A leading comma or a selection beginning at CASE can shift its actual column.
                    case_columns[i] = min(column, 2 * _MAX_QUERY_DEPTH * profile.indent_size + _CLAUSE_WIDTH)
                column += len(prefix)  # Token casing otherwise preserves the width of authored ASCII.
            if replacement != gap:
                edit = LayoutEdit(before, at, replacement)
                if strict:
                    buffered.append(edit)
                else:
                    yield edit
            if start <= at and token.end <= end:
                if prefix:
                    edit = LayoutEdit(at, at, prefix)
                    if strict:
                        buffered.append(edit)
                    else:
                        yield edit
                if i in replacements:
                    edit = LayoutEdit(at, token.end, replacements[i])
                    if strict:
                        buffered.append(edit)
                    else:
                        yield edit
    if strict:
        if handled == 0 and skipped is not None:
            reason, offset = skipped
            line, col = line_column(sql, offset)
            raise SqlFormatError(f"{reason} at line {line}, column {col}.", offset=offset, reason=reason)
        yield from buffered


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


