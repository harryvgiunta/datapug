"""Tolerant statement boundary detection for editor completion and offline inspection.

This module never rewrites or executes SQL. Native execution always follows
semicolon-delimited boundaries in ``datapug.sql``; these boundaries only isolate
editor scopes when a draft omits a semicolon, leaves delimiters unclosed, or has
a typo in a neighboring statement.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import re

from datapug.sql import Token

_IDENT_KINDS = frozenset({"word", "quoted_identifier", "parameter"})
_FROM_CALLS = frozenset({"EXTRACT", "TRIM", "SUBSTRING", "OVERLAY"})
_SET_OPS = frozenset({"UNION", "INTERSECT", "EXCEPT"})
_BLANK_LINE = re.compile(r"(?:\r\n|\r|\n)[ \t]*(?:\r\n|\r|\n)")

_NON_CTE_WITH_PREV = frozenset({
    "RETURNING", "TIMESTAMP", "TIME", "ROWS", "ROW", "COPY", "OPTIONS",
})
_NON_CTE_WITH_NEXT = frozenset({
    "TIME", "LOCAL", "ORDINALITY", "TIES", "DATA", "NO", "CHECK", "CASCADED",
    "GRANT", "ADMIN", "OIDS", "INHERIT", "SYSTEM", "HIERARCHY", "SECURITY",
    "OPTION", "LOGIN", "NOLOGIN", "SUPERUSER", "NOSUPERUSER", "CREATEDB",
    "NOCREATEDB", "CREATEROLE", "NOCREATEROLE", "PASSWORD", "ENCRYPTED",
    "UNENCRYPTED", "CONNECTION", "VALID", "ROLE", "IN", "SYSID", "ENCODING",
    "OWNER", "TEMPLATE", "TABLESPACE", "DEFAULT", "FUNCTION", "OPERATOR",
    "STORAGE", "PARALLEL", "COST", "ROWS", "SUPPORT", "SET", "FORMAT",
    "DELIMITER", "HEADER", "QUOTE", "ESCAPE", "NULL", "FORCE_QUOTE",
    "FORCE_NOT_NULL", "FORCE_NULL", "FREEZE",
})

_DML_PRECEDERS = frozenset({
    "AS", "BEFORE", "AFTER", "OF", "OR", "GRANT", "REVOKE", "DO", "ALSO",
    "INSTEAD", "THEN",
})
_EXPR_PRECEDERS = frozenset({
    ",", "(", "[", "=", "+", "-", "*", "/", "%", "<", ">", "<=", ">=", "<>",
    "!=", "||", "::", ":", ".", "@>", "<@", "&&",
})
_EXPR_PRECEDER_WORDS = frozenset({
    "SELECT", "WHERE", "AND", "OR", "ON", "SET", "BY", "AS", "FROM", "JOIN",
    "INTO", "HAVING", "WHEN", "THEN", "ELSE", "CASE", "NOT", "IN", "IS",
    "BETWEEN", "LIKE", "ILIKE", "RETURNING", "VALUES", "GROUP", "ORDER",
    "LIMIT", "OFFSET", "QUALIFY",
})

_DDL_CREATE_NEXT = frozenset({
    "OR", "TEMP", "TEMPORARY", "UNLOGGED", "UNIQUE", "MATERIALIZED", "VIRTUAL",
    "RECURSIVE", "TABLE", "VIEW", "INDEX", "FUNCTION", "PROCEDURE", "TRIGGER",
    "SCHEMA", "TYPE", "DOMAIN", "SEQUENCE", "DATABASE", "ROLE", "USER",
    "POLICY", "RULE", "EXTENSION", "MACRO", "SECRET", "COLLATION", "AGGREGATE",
    "OPERATOR", "CAST", "CONVERSION", "EVENT", "FOREIGN", "PUBLICATION",
    "SUBSCRIPTION", "STATISTICS", "TABLESPACE", "TEXT", "TRANSFORM", "ACCESS",
})
_DDL_ALTER_NEXT = frozenset({
    "TABLE", "VIEW", "MATERIALIZED", "INDEX", "FUNCTION", "PROCEDURE",
    "TRIGGER", "SCHEMA", "TYPE", "DOMAIN", "SEQUENCE", "DATABASE", "ROLE",
    "USER", "POLICY", "RULE", "EXTENSION", "SYSTEM", "DEFAULT", "SESSION",
    "AGGREGATE", "COLLATION", "CONVERSION", "EVENT", "FOREIGN", "GROUP",
    "LANGUAGE", "LARGE", "OPERATOR", "PUBLICATION", "ROUTINE", "SERVER",
    "STATISTICS", "SUBSCRIPTION", "TABLESPACE", "TEXT",
})
_DDL_DROP_NEXT = frozenset({
    "TABLE", "VIEW", "MATERIALIZED", "INDEX", "FUNCTION", "PROCEDURE",
    "TRIGGER", "SCHEMA", "TYPE", "DOMAIN", "SEQUENCE", "DATABASE", "ROLE",
    "USER", "POLICY", "RULE", "EXTENSION", "OWNED", "MACRO", "SECRET",
    "AGGREGATE", "CAST", "COLLATION", "CONVERSION", "EVENT", "FOREIGN",
    "GROUP", "LANGUAGE", "OPERATOR", "PUBLICATION", "ROUTINE", "SERVER",
    "STATISTICS", "SUBSCRIPTION", "TABLESPACE", "TEXT", "TRANSFORM", "ACCESS",
})
_EXPLAIN_NEXT = frozenset({
    "SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE", "VALUES", "TABLE",
    "ANALYZE", "ANALYSE", "VERBOSE", "QUERY", "(",
})
_EXPLAIN_OPTIONS = frozenset({"ANALYZE", "ANALYSE", "VERBOSE", "QUERY", "PLAN"})

_POST_RELATION_WORDS = frozenset({
    "JOIN", "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL",
    "SEMI", "ANTI", "ASOF", "POSITIONAL", "ON", "USING", "WHERE", "GROUP",
    "HAVING", "WINDOW", "QUALIFY", "ORDER", "LIMIT", "OFFSET", "FETCH", "FOR",
    "UNION", "INTERSECT", "EXCEPT", "RETURNING", "SET", "VALUES", "TABLESAMPLE",
    "PIVOT", "UNPIVOT", "INDEXED", "NOT", "SELECT",
})
_MID_QUERY_CLAUSES = frozenset({
    "JOIN", "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL",
    "SEMI", "ANTI", "ASOF", "POSITIONAL", "ON", "USING", "WHERE", "GROUP",
    "HAVING", "ORDER", "LIMIT", "OFFSET", "FETCH", "WINDOW", "QUALIFY", "AND",
    "OR", "FOR", "RETURNING", "SET",
})
_CLAUSE_CONTINUATIONS = _MID_QUERY_CLAUSES | frozenset({
    "NOT", "IS", "IN", "LIKE", "ILIKE", "SIMILAR", "BETWEEN", "ESCAPE",
    "COLLATE", "AS", "ASC", "DESC", "NULLS", "FIRST", "LAST", "BY", "WHEN",
    "THEN", "ELSE", "END", "NEXT", "ROWS", "ROW", "ONLY", "WITH", "TIES",
    "UNION", "INTERSECT", "EXCEPT", "OVER", "FILTER", "WITHIN", "AT", "TIME",
    "ZONE", "ALL", "DISTINCT", "KEY", "NO", "SHARE", "UPDATE", "NOWAIT",
    "SKIP", "LOCKED", "OF", "CONFLICT", "DO", "NOTHING", "MATCHED", "VALUES",
    "DEFAULT", "CAST", "CASE", "EXISTS", "ANY", "SOME", "TRUE", "FALSE",
    "NULL", "TABLESAMPLE", "PIVOT", "UNPIVOT", "FROM",
})
_JOIN_MODIFIERS = frozenset({
    "LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL", "SEMI",
    "ANTI", "ASOF", "POSITIONAL",
})
_TYPO_STARTERS = ("SELECT", "INSERT", "UPDATE", "DELETE", "CREATE")
_REAL_SQL_WORDS = _CLAUSE_CONTINUATIONS | frozenset({
    "SELECT", "INSERT", "DELETE", "CREATE", "ALTER", "DROP", "TRUNCATE",
    "MERGE", "EXPLAIN", "BEGIN", "COMMIT", "ROLLBACK", "TABLE", "VIEW",
    "INDEX", "FUNCTION", "PROCEDURE", "TRIGGER", "SCHEMA", "RECURSIVE",
    "LATERAL", "MATERIALIZED", "TEMP", "TEMPORARY", "REPLACE", "INTO",
    "CALL", "GRANT", "REVOKE", "PRAGMA", "VACUUM", "ANALYZE", "COPY",
})


@dataclass(slots=True)
class _Frame:
    opening: int
    opener: str
    is_query: bool
    is_cte: bool
    allow_from: bool
    seen_select: bool = False
    seen_from: bool = False
    first_from: int | None = None
    started_with_from: bool = False
    in_cte_header: bool = False
    cte_closed: bool = False


def _word(tokens: Sequence[Token], i: int, lo: int, hi: int) -> str:
    return tokens[i].text.upper() if lo <= i < hi and tokens[i].kind == "word" else ""


def _has_newline(text: str, a: int, b: int) -> bool:
    return "\n" in text[a:b] or "\r" in text[a:b]


def _has_blank_line(text: str, a: int, b: int) -> bool:
    return bool(_BLANK_LINE.search(text, a, b))


def _adjacent_dot(tokens: Sequence[Token], i: int, lo: int) -> bool:
    return i > lo and tokens[i - 1].text == "." and tokens[i - 1].end == tokens[i].start


def _after_set_op(tokens: Sequence[Token], i: int, lo: int, hi: int, dialect: str) -> bool:
    j = i - 1
    if dialect == "duckdb" and _word(tokens, j, lo, hi) == "NAME" and _word(tokens, j - 1, lo, hi) == "BY":
        j -= 2
    if _word(tokens, j, lo, hi) in {"ALL", "DISTINCT"}:
        j -= 1
    return _word(tokens, j, lo, hi) in _SET_OPS


def _near_keyword(word: str, target: str) -> bool:
    if len(word) < 4 or abs(len(word) - len(target)) > 1:
        return False
    if len(word) == len(target):
        diffs = [k for k, (a, b) in enumerate(zip(word, target)) if a != b]
        return len(diffs) == 1 or (
            len(diffs) == 2 and diffs[1] == diffs[0] + 1
            and word[diffs[0]] == target[diffs[1]] and word[diffs[1]] == target[diffs[0]]
        )
    shorter, longer = (word, target) if len(word) < len(target) else (target, word)
    idx = next((k for k, (a, b) in enumerate(zip(shorter, longer)) if a != b), len(shorter))
    return shorter[idx:] == longer[idx + 1:]


def _is_query_opener(tokens: Sequence[Token], pos: int, lo: int, hi: int, dialect: str) -> bool:
    if pos >= hi or tokens[pos].text != "(":
        return False
    j = pos + 1
    while j < hi and tokens[j].text == "(":
        j += 1
    nxt = _word(tokens, j, lo, hi)
    return nxt in {"SELECT", "WITH", "VALUES"} or (dialect == "duckdb" and nxt == "FROM")


def _is_cte_opening(tokens: Sequence[Token], pos: int, lo: int, hi: int, dialect: str) -> bool:
    prev = _word(tokens, pos - 1, lo, hi)
    if prev in {"WITH", "RECURSIVE"} or (pos > lo and tokens[pos - 1].text == ","):
        nxt = _word(tokens, pos + 1, lo, hi)
        return nxt in {"SELECT", "WITH", "VALUES", "TABLE"} or (dialect == "duckdb" and nxt == "FROM")
    j = pos - 1
    if _word(tokens, j, lo, hi) == "MATERIALIZED":
        j -= 1
        if _word(tokens, j, lo, hi) == "NOT":
            j -= 1
    return _word(tokens, j, lo, hi) == "AS"


def _looks_like_cte_with(
    text: str, tokens: Sequence[Token], i: int, lo: int, hi: int, dialect: str, stmt_head: str,
) -> bool:
    if i > lo and _word(tokens, i - 1, lo, hi) in _NON_CTE_WITH_PREV:
        return False
    nxt = _word(tokens, i + 1, lo, hi)
    if nxt in _NON_CTE_WITH_NEXT:
        return False
    if nxt == "RECURSIVE":
        return True
    if i + 1 == hi:
        return i > lo and _has_newline(text, tokens[i - 1].end, tokens[i].start) and stmt_head not in {
            "CREATE", "ALTER", "GRANT", "REVOKE", "COPY", "REFRESH",
        }
    if tokens[i + 1].text == "(":
        after = _word(tokens, i + 2, lo, hi)
        return after in {"SELECT", "WITH", "VALUES", "TABLE"} or (dialect == "duckdb" and after == "FROM")
    if tokens[i + 1].kind in _IDENT_KINDS or (dialect == "sqlite" and tokens[i + 1].kind == "string"):
        j = i + 2
        if j < hi and tokens[j].text == "(":
            depth = 1
            j += 1
            while j < hi and depth:
                if tokens[j].text == "(":
                    depth += 1
                elif tokens[j].text == ")":
                    depth -= 1
                j += 1
        if _word(tokens, j, lo, hi) == "AS":
            return True
        if j == hi and i > lo and _has_newline(text, tokens[i - 1].end, tokens[i].start) and stmt_head not in {
            "CREATE", "ALTER", "GRANT", "REVOKE", "COPY", "REFRESH",
        }:
            return True
    return False


def _looks_like_update_stmt(
    text: str, tokens: Sequence[Token], i: int, lo: int, hi: int, dialect: str,
) -> bool:
    prev_w = _word(tokens, i - 1, lo, hi)
    prev_t = tokens[i - 1].text if i > lo else ""
    if prev_w in (_DML_PRECEDERS | {"FOR", "KEY", "ON"} | _EXPR_PRECEDER_WORDS) or prev_t in _EXPR_PRECEDERS:
        return False
    if i + 1 == hi:
        return i > lo and _has_newline(text, tokens[i - 1].end, tokens[i].start)
    nxt = _word(tokens, i + 1, lo, hi)
    if nxt == "ONLY" or (dialect == "sqlite" and nxt == "OR"):
        return True
    if tokens[i + 1].kind not in _IDENT_KINDS or nxt in _REAL_SQL_WORDS:
        return False
    j = i + 2
    while j + 1 < hi and tokens[j].text == "." and tokens[j + 1].kind in _IDENT_KINDS:
        j += 2
    if _word(tokens, j, lo, hi) == "AS" and j + 1 < hi and tokens[j + 1].kind in _IDENT_KINDS:
        j += 2
    elif j < hi and tokens[j].kind in _IDENT_KINDS and _word(tokens, j, lo, hi) not in _POST_RELATION_WORDS:
        j += 1
    if _word(tokens, j, lo, hi) == "SET":
        return True
    return j == hi and i > lo and _has_newline(text, tokens[i - 1].end, tokens[i].start)


def _is_operand_end(tokens: Sequence[Token], i: int, lo: int, hi: int) -> bool:
    if i < lo or i >= hi:
        return False
    tok = tokens[i]
    if tok.kind in {"number", "string", "dollar_string", "quoted_identifier", "parameter"}:
        return True
    if tok.text in {")", "]"}:
        return True
    if tok.kind == "word":
        w = tok.text.upper()
        if w in {"TRUE", "FALSE", "NULL", "END", "ASC", "DESC", "FIRST", "LAST", "ALL"}:
            return True
        return w not in _EXPR_PRECEDER_WORDS and w not in _REAL_SQL_WORDS
    return False


def _find_duplicate_from_split(
    text: str, tokens: Sequence[Token], first_from: int, second_from: int, dialect: str,
) -> int:
    """Locate the start of the second statement between two top-level FROM clauses."""
    # Match only balanced delimiters within (first_from, second_from); an unclosed '('
    # in Statement 1 must not hide the boundary of Statement 2.
    pairs: dict[int, int] = {}
    pstack: list[int] = []
    for k in range(first_from + 1, second_from):
        t = tokens[k].text
        if t in {"(", "["}:
            pstack.append(k)
        elif t in {")", "]"} and pstack and tokens[pstack[-1]].text == ("(" if t == ")" else "["):
            pairs[pstack.pop()] = k

    # 1. Prefer the last depth-0 blank-line boundary that does not introduce a mid-query clause.
    depth = 0
    blank_cut: int | None = None
    for k in range(first_from + 1, second_from + 1):
        if depth == 0 and _has_blank_line(text, tokens[k - 1].end, tokens[k].start):
            if _word(tokens, k, first_from, second_from + 1) not in _MID_QUERY_CLAUSES:
                blank_cut = k
        if k < second_from:
            if k in pairs:
                depth += 1
            elif tokens[k].text in {")", "]"} and depth:
                depth -= 1
    if blank_cut is not None:
        return blank_cut

    # 2. Without a blank line, walk Statement 1's FROM/clause tail until the first token
    # that cannot legally continue Statement 1.
    k = first_from + 1
    in_from = True
    expect_rel = True
    had_alias = False
    while k < second_from:
        tok = tokens[k]
        if k in pairs:
            k = pairs[k] + 1
            if in_from and expect_rel:
                expect_rel = False
                had_alias = False
            continue
        w = tok.text.upper() if tok.kind == "word" else ""
        if in_from:
            if expect_rel:
                if w in {"LATERAL", "ONLY"}:
                    k += 1
                    continue
                if tok.kind in _IDENT_KINDS:
                    k += 1
                    while k + 1 < second_from and tokens[k].text == "." and tokens[k + 1].kind in _IDENT_KINDS:
                        k += 2
                    if k < second_from and tokens[k].text == "(":
                        depth = 1
                        k += 1
                        while k < second_from and depth:
                            if tokens[k].text == "(":
                                depth += 1
                            elif tokens[k].text == ")":
                                depth -= 1
                            k += 1
                    expect_rel = False
                    had_alias = False
                    continue
                expect_rel = False
                continue
            if tok.text == ",":
                expect_rel = True
                had_alias = False
                k += 1
                continue
            if w in _JOIN_MODIFIERS:
                k += 1
                continue
            if w == "JOIN":
                expect_rel = True
                had_alias = False
                k += 1
                continue
            if w in {"ON", "USING"}:
                in_from = False
                k += 1
                continue
            if w in {"WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET", "FETCH",
                     "WINDOW", "QUALIFY", "FOR", "RETURNING", "TABLESAMPLE", "PIVOT", "UNPIVOT"}:
                in_from = False
                k += 1
                continue
            if not had_alias:
                explicit_as = w == "AS"
                if explicit_as:
                    k += 1
                    if k >= second_from:
                        break
                    tok = tokens[k]
                    w = tok.text.upper() if tok.kind == "word" else ""
                if (tok.kind in _IDENT_KINDS and w not in _POST_RELATION_WORDS) or (
                        dialect == "sqlite" and tok.kind == "string"):
                    # A new-line token followed on the same line by a non-clause token (e.g.
                    # `FROM users\nSELEC o. FROM orders o`) starts the next statement, not an alias.
                    if (not explicit_as and _has_newline(text, tokens[k - 1].end, tok.start)
                            and k + 1 < second_from
                            and not _has_newline(text, tok.end, tokens[k + 1].start)
                            and tokens[k + 1].text not in {",", "(", ")", ";"}
                            and _word(tokens, k + 1, first_from, second_from + 1) not in _POST_RELATION_WORDS):
                        return k
                    had_alias = True
                    k += 1
                    continue
            return k
        else:
            if w == "JOIN":
                in_from = True
                expect_rel = True
                had_alias = False
                k += 1
                continue
            if w in _JOIN_MODIFIERS and _word(tokens, k + 1, first_from, second_from + 1) in (_JOIN_MODIFIERS | {"JOIN"}):
                in_from = True
                k += 1
                continue
            if (_has_newline(text, tokens[k - 1].end, tok.start)
                    and _is_operand_end(tokens, k - 1, first_from, second_from)
                    and tok.kind in (_IDENT_KINDS | {"number", "string"})
                    and w not in _CLAUSE_CONTINUATIONS):
                return k
            k += 1
    return second_from


def split_tolerant_statements(
    text: str,
    tokens: Sequence[Token],
    start: int = 0,
    stop: int | None = None,
    *,
    dialect: str = "postgres",
    split_unclosed_cte: bool = False,
) -> list[tuple[int, int]]:
    """Split a semicolon-free token slice into tolerant statement ranges ``(lo, hi)``.

    Preserves all valid SQL constructs (subqueries, CTEs, set operations,
    ``INSERT ... SELECT``, ``CREATE ... AS SELECT``, ``EXPLAIN``, DuckDB
    ``FROM ... SELECT``, ``FOR UPDATE``, ``ON CONFLICT DO UPDATE``, ``MERGE``,
    ``WITH TIME ZONE`` / ``WITH ORDINALITY`` / ``WITH TIES`` / ``WITH (...)``,
    ``IS DISTINCT FROM``, ``EXTRACT(... FROM ...)``) while isolating separate
    statements when semicolons are missing, parentheses are left unclosed, or a
    neighboring statement contains a typo.
    """
    hi = len(tokens) if stop is None else stop
    if start >= hi:
        return []
    result: list[tuple[int, int]] = []
    stmt_lo = start
    while stmt_lo < hi:
        split_at = _scan_one_statement(
            text, tokens, stmt_lo, hi, dialect=dialect, split_unclosed_cte=split_unclosed_cte,
        )
        if split_at is None or split_at <= stmt_lo:
            result.append((stmt_lo, hi))
            break
        result.append((stmt_lo, split_at))
        stmt_lo = split_at
    return result


def _scan_one_statement(
    text: str,
    tokens: Sequence[Token],
    lo: int,
    hi: int,
    *,
    dialect: str,
    split_unclosed_cte: bool,
) -> int | None:
    """Return the token index where a subsequent statement begins, or None."""
    stmt_head = ""
    expect_explained = False
    in_cte_header = False
    cte_closed = False
    seen_main_query = False
    seen_select = False
    seen_from = False
    first_from: int | None = None
    seen_values = False
    seen_returning = False
    seen_conflict = False
    started_with_from = False
    stack: list[_Frame] = []

    i = lo
    while i < hi:
        tok = tokens[i]
        w = tok.text.upper() if tok.kind == "word" else ""
        if i == lo:
            stmt_head = w
            if w == "EXPLAIN":
                expect_explained = True
            elif w == "WITH":
                in_cte_header = True
            elif w == "SELECT":
                seen_main_query = True
                seen_select = True
            elif w == "FROM" and dialect == "duckdb":
                started_with_from = True
                seen_from = True
                first_from = i
            elif w == "FROM":
                seen_from = True
                first_from = i
            elif tok.text in {"(", "["}:
                nxt = _word(tokens, i + 1, lo, hi)
                is_q = _is_query_opener(tokens, i, lo, hi, dialect)
                stack.append(_Frame(i, tok.text, is_q, False, False,
                                    started_with_from=(dialect == "duckdb" and nxt == "FROM"),
                                    in_cte_header=(nxt == "WITH")))
            i += 1
            continue

        # Handle parentheses/brackets before keyword inspection.
        if tok.text in {"(", "["}:
            prev_w = _word(tokens, i - 1, lo, hi)
            nxt = _word(tokens, i + 1, lo, hi)
            parent_cte = stack[-1].in_cte_header if stack else in_cte_header
            is_cte = tok.text == "(" and parent_cte and _is_cte_opening(tokens, i, lo, hi, dialect)
            is_q = is_cte or _is_query_opener(tokens, i, lo, hi, dialect)
            allow_from = tok.text == "(" and prev_w in _FROM_CALLS
            stack.append(_Frame(
                i, tok.text, is_q, is_cte, allow_from,
                started_with_from=(dialect == "duckdb" and nxt == "FROM"),
                in_cte_header=(nxt == "WITH"),
            ))
            i += 1
            continue

        if tok.text in {")", "]"}:
            want = "(" if tok.text == ")" else "["
            if want == "(":
                while (len(stack) > 1 and stack[-1].opener == "("
                       and not stack[-1].is_query and stack[-1].seen_from
                       and any(frame.is_query for frame in stack[:-1])):
                    stack.pop()
            if stack and stack[-1].opener == want:
                closed = stack.pop()
                if closed.is_cte:
                    if stack:
                        stack[-1].cte_closed = True
                    else:
                        cte_closed = True
            i += 1
            continue

        if _adjacent_dot(tokens, i, lo):
            i += 1
            continue

        prev_t = tokens[i - 1].text
        prev_w = _word(tokens, i - 1, lo, hi)
        nxt = _word(tokens, i + 1, lo, hi)
        in_parens = bool(stack)

        # Keep body-first CTE `AS <name>` attached to cte_closed before `,` or main command.
        cur_cte_header = stack[-1].in_cte_header if stack else in_cte_header
        cur_cte_closed = stack[-1].cte_closed if stack else cte_closed
        if cur_cte_header and cur_cte_closed:
            if tok.text == ",":
                if stack:
                    stack[-1].cte_closed = False
                else:
                    cte_closed = False
                i += 1
                continue
            if w == "AS" and i + 1 < hi and tokens[i + 1].kind in _IDENT_KINDS:
                i += 2
                continue

        # Handle EXPLAIN prefix options at depth 0.
        if not in_parens and expect_explained:
            if w in _EXPLAIN_OPTIONS:
                i += 1
                continue
            if w in {"SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE", "VALUES", "TABLE", "CREATE", "EXECUTE"}:
                expect_explained = False
                stmt_head = w
                if w == "WITH":
                    in_cte_header = True
                elif w == "SELECT":
                    seen_main_query = True
                    seen_select = True
                i += 1
                continue
            expect_explained = False

        # Track set operators (reset FROM expectation for the next branch).
        if w in _SET_OPS:
            if stack:
                stack[-1].seen_from = False
                stack[-1].first_from = None
            else:
                seen_from = False
                first_from = None
            i += 1
            continue

        # --- SELECT ---
        if w == "SELECT":
            if prev_t == "(" or _after_set_op(tokens, i, lo, hi, dialect):
                if stack:
                    stack[-1].is_query = True
                    stack[-1].seen_select = True
                else:
                    seen_select = True
                    seen_main_query = True
                i += 1
                continue
            if stack:
                top = stack[-1]
                if top.in_cte_header and top.cte_closed:
                    top.in_cte_header = False
                    top.cte_closed = False
                    top.seen_select = True
                    i += 1
                    continue
                if dialect == "duckdb" and top.started_with_from and not top.seen_select:
                    top.seen_select = True
                    i += 1
                    continue
                # Check whether this SELECT closes an unclosed top-level CTE body
                # (completion keeps CTE in scope while confining its body aliases).
                cte_idx = next((idx for idx in range(len(stack) - 1, -1, -1) if stack[idx].is_cte), None)
                if (cte_idx == 0 and not split_unclosed_cte and in_cte_header
                        and not seen_main_query and stack[0].seen_select):
                    stack.clear()
                    in_cte_header = False
                    cte_closed = False
                    seen_main_query = True
                    seen_select = True
                    i += 1
                    continue
                return i
            # Depth 0:
            if in_cte_header and cte_closed:
                in_cte_header = False
                cte_closed = False
                seen_main_query = True
                seen_select = True
                i += 1
                continue
            if (stmt_head in {"INSERT", "REPLACE"} and not seen_main_query
                    and not seen_values and not seen_returning and not seen_conflict):
                seen_main_query = True
                seen_select = True
                i += 1
                continue
            if stmt_head == "CREATE" and prev_w in {"AS", "DO", "ALSO", "INSTEAD"} and not seen_main_query:
                seen_main_query = True
                seen_select = True
                i += 1
                continue
            if stmt_head == "PREPARE" and prev_w == "AS" and not seen_main_query:
                seen_main_query = True
                seen_select = True
                i += 1
                continue
            if stmt_head == "DECLARE" and prev_w == "FOR" and not seen_main_query:
                seen_main_query = True
                seen_select = True
                i += 1
                continue
            if dialect == "duckdb" and started_with_from and not seen_select:
                seen_select = True
                seen_main_query = True
                i += 1
                continue
            return i

        # --- WITH ---
        if w == "WITH":
            if prev_t == "(":
                if stack:
                    stack[-1].in_cte_header = True
                i += 1
                continue
            if not _looks_like_cte_with(text, tokens, i, lo, hi, dialect, stmt_head):
                i += 1
                continue
            if not in_parens:
                if (stmt_head in {"INSERT", "REPLACE"} and not seen_main_query
                        and not seen_values and not seen_returning and not seen_conflict):
                    in_cte_header = True
                    i += 1
                    continue
                if stmt_head in {"CREATE", "PREPARE"} and prev_w == "AS" and not seen_main_query:
                    in_cte_header = True
                    i += 1
                    continue
                if stmt_head == "DECLARE" and prev_w == "FOR" and not seen_main_query:
                    in_cte_header = True
                    i += 1
                    continue
            return i

        # --- INSERT / DELETE / UPDATE / MERGE ---
        if w in {"INSERT", "DELETE", "UPDATE", "MERGE"}:
            if prev_t == "(":
                i += 1
                continue
            if stack:
                top = stack[-1]
                if top.in_cte_header and top.cte_closed:
                    top.in_cte_header = False
                    top.cte_closed = False
                    i += 1
                    continue
            elif in_cte_header and cte_closed:
                in_cte_header = False
                cte_closed = False
                stmt_head = w
                seen_main_query = True
                i += 1
                continue
            if w == "INSERT":
                if prev_w not in _DML_PRECEDERS and prev_t not in _EXPR_PRECEDERS and (
                    nxt in {"INTO", "OR"}
                    or (i + 1 == hi and _has_newline(text, tokens[i - 1].end, tok.start)
                        and prev_w not in _EXPR_PRECEDER_WORDS)
                ):
                    return i
            elif w == "DELETE":
                if prev_w not in (_DML_PRECEDERS | {"ON"}) and prev_t not in _EXPR_PRECEDERS and (
                    nxt in {"FROM", "ONLY"}
                    or (i + 1 == hi and _has_newline(text, tokens[i - 1].end, tok.start)
                        and prev_w not in _EXPR_PRECEDER_WORDS)
                ):
                    return i
            elif w == "MERGE":
                if prev_w not in _DML_PRECEDERS and prev_t not in _EXPR_PRECEDERS and (
                    nxt == "INTO"
                    or (i + 1 == hi and _has_newline(text, tokens[i - 1].end, tok.start)
                        and prev_w not in _EXPR_PRECEDER_WORDS)
                ):
                    return i
            elif w == "UPDATE":
                if _looks_like_update_stmt(text, tokens, i, lo, hi, dialect):
                    return i
            i += 1
            continue

        # --- DDL / EXPLAIN starters ---
        if w == "CREATE" and prev_w not in (_DML_PRECEDERS | {"ON"}) and nxt in _DDL_CREATE_NEXT:
            return i
        if w == "ALTER" and stmt_head != "ALTER" and prev_w not in (_DML_PRECEDERS | {"ON"}) and nxt in _DDL_ALTER_NEXT:
            return i
        if w == "DROP" and stmt_head != "ALTER" and prev_w not in (_DML_PRECEDERS | {"ON"}) and nxt in _DDL_DROP_NEXT:
            return i
        if w == "TRUNCATE" and prev_w not in (_DML_PRECEDERS | {"ON"}) and nxt == "TABLE":
            return i
        if (w == "EXPLAIN" and prev_w not in (_DML_PRECEDERS | _EXPR_PRECEDER_WORDS)
                and prev_t not in _EXPR_PRECEDERS and (nxt in _EXPLAIN_NEXT or (i + 1 < hi and tokens[i + 1].text == "("))):
            return i

        # --- Clauses affecting INSERT/SELECT state & duplicate FROM detection ---
        if not in_parens:
            if w == "VALUES":
                seen_values = True
            elif w == "RETURNING":
                seen_returning = True
            elif w == "CONFLICT" and prev_w == "ON":
                seen_conflict = True
            elif w == "FROM" and prev_w not in {"DISTINCT", "AS"}:
                if seen_from and first_from is not None:
                    return _find_duplicate_from_split(text, tokens, first_from, i, dialect)
                seen_from = True
                first_from = i
            elif (seen_from and tok.kind == "word" and w not in _REAL_SQL_WORDS
                  and _has_newline(text, tokens[i - 1].end, tok.start)
                  and prev_w not in _EXPR_PRECEDER_WORDS and prev_t not in _EXPR_PRECEDERS
                  and (i + 1 < hi or _has_blank_line(text, tokens[i - 1].end, tok.start))
                  and (i + 1 == hi or tokens[i + 1].text != ".")
                  and any(_near_keyword(w, target) for target in _TYPO_STARTERS)):
                return i
        else:
            top = stack[-1]
            if w == "FROM" and prev_w not in {"DISTINCT", "AS"}:
                if top.allow_from:
                    top.allow_from = False
                elif top.seen_from and top.first_from is not None:
                    return _find_duplicate_from_split(text, tokens, top.first_from, i, dialect)
                elif not top.is_query and not any(frame.is_query for frame in stack) and seen_from and first_from is not None:
                    return _find_duplicate_from_split(text, tokens, first_from, i, dialect)
                else:
                    top.seen_from = True
                    top.first_from = i
        i += 1
    return None
