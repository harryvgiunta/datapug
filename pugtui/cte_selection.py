"""Recognize an explicitly highlighted top-level CTE without rewriting its SQL."""
from __future__ import annotations

from dataclasses import dataclass
import re

from pugtui.dbt import DbtError, _call, _JINJA_OPEN
from pugtui.dbt_index import _Tag, _tags
from pugtui.sql import SqlError, Token, _relation_sites, cte_declarations, lex_sql, statement_spans


@dataclass(frozen=True, slots=True)
class CteSpan:
    name: int
    opening: int
    close: int
    depth: int


def cte_spans(tokens: tuple[Token, ...]) -> list[CteSpan]:
    """Indices into significant tokens. Nested declarations are not outer siblings."""
    declarations = {opening: name for name, opening in cte_declarations(tokens)}
    stack: list[int] = []
    result = []
    for i, token in enumerate(tokens):
        if token.text == "(":
            stack.append(i)
        elif token.text == ")" and stack:
            opening = stack.pop()
            if opening in declarations:
                result.append(CteSpan(declarations[opening], opening, i, len(stack)))
    return result


_IDENTIFIER = {"word", "quoted_identifier"}
_TRIVIA = {"comment", "whitespace"}
_READ = {"WITH", "SELECT", "TABLE", "VALUES"}
_WRITE = {"INSERT", "UPDATE", "DELETE", "MERGE", "INTO"}
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_INT_VAR = re.compile(r'''var\s*\(\s*(?:"[\w.-]+"|'[\w.-]+')\s*\)\s*\|\s*int''')
_TEMPLATE_ERROR = "Cannot isolate this templated CTE safely. Compile the model and use Preview CTE."


def _key(token: Token, dialect: str) -> str:
    name = token.text
    if token.kind == "quoted_identifier":
        quote = name[0]
        name = name[1:-1] if quote == "[" else name[1:-1].replace(quote * 2, quote)
        if dialect == "postgres":
            return name
    return name.translate(_ASCII_LOWER)


def _shadow(document: str, tags: tuple[_Tag, ...]) -> str:
    chunks, offset = [], 0
    for tag in tags:
        blank = " " * (tag.end - tag.start)
        if tag.kind == "{" and not (tag.tokens and tag.tokens[0].text == "config"):
            blank = "0" + blank[1:]  # Not a candidate for a literal CTE identifier.
        chunks.extend((document[offset:tag.start], blank))
        offset = tag.end
    chunks.append(document[offset:])
    return "".join(chunks)


def _check_tags(document: str, tags: tuple[_Tag, ...], tokens: tuple[Token, ...],
                ctes: list[CteSpan], start: int, end: int) -> None:
    by_start = {t.start: i for i, t in enumerate(tokens)}
    body_sites = {i for cte in ctes for i in range(cte.opening + 1, cte.close)}
    for tag in tags:
        if tag.start >= end:
            break
        # Control blocks can enclose multiple statements; never detach their contents.
        if tag.kind not in {"#", "{"} or not tag.closed or tag.broken:
            raise SqlError(_TEMPLATE_ERROR)
        if tag.end <= start:
            if tag.kind == "#" or _INT_VAR.fullmatch(document[tag.body_start:tag.body_end].strip()):
                continue
            try:
                _call(document[tag.body_start:tag.body_end])  # Literal ref/source/config in a discarded statement.
            except DbtError:
                raise SqlError(_TEMPLATE_ERROR) from None
            continue
        if document[tag.start + 2:tag.start + 3] in {"-", "+"} or document[tag.end - 3:tag.end - 2] in {"-", "+"}:
            raise SqlError(_TEMPLATE_ERROR)
        if tag.kind == "#":
            # Removing a comment in the middle of a native token could fuse names or punctuation.
            if (tag.start and not document[tag.start - 1].isspace()
                    and tag.end < len(document) and not document[tag.end].isspace()):
                raise SqlError(_TEMPLATE_ERROR)
            continue
        expression = document[tag.body_start:tag.body_end].strip()
        if _INT_VAR.fullmatch(expression):
            kind = "int"
        else:
            try:
                kind, _, _ = _call(expression)
            except DbtError:
                raise SqlError(_TEMPLATE_ERROR) from None
        if kind == "int" and tag.start and document[tag.start - 1] == "-":
            raise SqlError(_TEMPLATE_ERROR)  # A negative value could open a line comment.
        if kind == "config" and tag.end <= tokens[0].start:
            continue
        if kind not in {"ref", "source", "int"} or by_start.get(tag.start) not in body_sites:
            raise SqlError(_TEMPLATE_ERROR)


def _target(tokens: tuple[Token, ...], spans: list[CteSpan], top: list[CteSpan],
            first: int, last: int, dialect: str) -> CteSpan | None:
    for cte in top:
        if first == last == cte.name or (first, last) in {
            (cte.opening, cte.close), (cte.opening + 1, cte.close - 1),
        }:
            return cte
        if first == cte.name or (first == 0 and cte == top[0]):
            if last == cte.close or (last == cte.close + 1 and tokens[last].text == ","):
                return cte
    if first != last or tokens[first].kind not in _IDENTIFIER:
        return None
    if first + 1 < len(tokens) and tokens[first + 1].text in {".", "("}:
        return None  # Qualified table or table function.
    if any(cte.opening < first < cte.close and tokens[cte.opening + 1].text.upper() in _WRITE for cte in spans):
        return None
    if top and first > top[-1].close and tokens[top[-1].close + 1].text.upper() not in _READ | {"FROM"}:
        return None  # DELETE FROM x targets a physical table, even with a CTE named x.
    if first not in _relation_sites(tokens, dialect=dialect):
        return None
    name = _key(tokens[first], dialect)
    matches = [cte for cte in spans if _key(tokens[cte.name], dialect) == name]
    if len(matches) != 1 or matches[0].depth:
        return None  # Conservative even if a same-named nested WITH is in a sibling scope.
    cte = matches[0]
    if first > cte.close or (tokens[1].text.upper() == "RECURSIVE" and cte.opening < first < cte.close):
        return cte
    return None


@dataclass(frozen=True, slots=True)
class SelectedCte:
    sql: str
    prefix: tuple[int, int]  # Verbatim editor range preceding the generated SELECT.


def selected_cte_query(document: str, start: int, end: int, *, dialect: str, dbt: bool = False) -> SelectedCte | None:
    """Return the authored WITH prefix plus a read of the highlighted CTE.

    None means ordinary explicit selection. SqlError means recognized but unsafe:
    do not fall back to the selection. Submit a generated query as a guarded read.
    """
    start, end = sorted((start, end))
    if not 0 <= start < end <= len(document):
        return None
    while start < end and document[start].isspace():
        start += 1
    while end > start and document[end - 1].isspace():
        end -= 1
    if start == end:
        return None
    tags: tuple[_Tag, ...] = ()
    incomplete = False
    if dbt and _JINJA_OPEN.search(document):
        try:
            tags = tuple(_tags(document, strict=True))
        except DbtError:
            tags = tuple(_tags(document))  # Still distinguish an ordinary explicit SQL selection.
            incomplete = True
    if any(tag.start < start < tag.end or tag.start < end < tag.end for tag in tags):
        return None  # A partial tag isn't a complete SQL name, declaration, or body.
    shadow = _shadow(document, tags) if tags else document
    try:
        scanned = lex_sql(shadow, dialect=dialect)
    except SqlError as exc:
        if exc.span is None or exc.span[0] < end:
            return None
        # A later unfinished token must not downgrade a selected modifying CTE to native DML.
        scanned = lex_sql(shadow[:exc.span[0]], dialect=dialect)
    for span in statement_spans(scanned, dialect=dialect):
        if start < scanned[span.head].start or end > scanned[span.stop - 1].end:
            continue
        outer_with = scanned[span.head].text.upper() == "WITH"
        if not outer_with and not any(t.kind == "word" and t.text.upper() == "WITH" and t.start < start
                                      for t in scanned[span.head:span.stop]):
            continue
        tokens = tuple(t for t in scanned[span.head:span.stop] if t.kind not in _TRIVIA)
        first = next((i for i, t in enumerate(tokens) if t.end > start), len(tokens))
        last = next((i for i in reversed(range(first, len(tokens))) if tokens[i].start < end), -1)
        if last < first or tokens[first].start < start or tokens[last].end > end:
            return None
        spans = cte_spans(tokens)
        top = [cte for cte in spans if not cte.depth]
        cte = _target(tokens, spans, top, first, last, dialect) if outer_with else None
        if cte is None:
            if tokens[first].kind == "word" and tokens[first].text.upper() in _READ | _WRITE | {"FROM"}:
                closes = {span.opening: span.close for span in spans}
                for _, opening in cte_declarations(tokens):
                    if opening >= first or first >= closes.get(opening, len(tokens)):
                        continue
                    if opening not in closes and first == opening + 1:
                        raise SqlError("Finish the CTE's closing parenthesis before running its body; no query or write was sent.")
                    if any(t.kind == "word" and t.text.upper() in _WRITE for t in tokens[first:last + 1]):
                        raise SqlError("Cannot run a write inside a highlighted CTE as a standalone statement.")
                    break
            return None
        if incomplete:
            raise SqlError(_TEMPLATE_ERROR)
        # A lexical WITH elsewhere in the statement is not part of its prefix.
        expected = 2 if tokens[1].text.upper() == "RECURSIVE" else 1
        seen = set()
        for sibling in top:
            key = _key(tokens[sibling.name], dialect)
            if sibling.name != expected or key in seen:
                raise SqlError("Cannot resolve this CTE's WITH clause unambiguously.")
            if dialect == "postgres" and len(key.encode("utf-8")) > 63:
                raise SqlError("Cannot resolve a server-truncated CTE name safely.")
            seen.add(key)
            expected = sibling.close + 2
        tail = top[-1].close + 1
        reads = _READ | ({"FROM"} if dialect == "duckdb" else set())
        if tail < len(tokens) and tokens[tail].text.upper() not in reads | _WRITE:
            raise SqlError("Cannot isolate this CTE: unsupported WITH clause boundary.")
        for sibling in top:
            if sibling.name > cte.name:
                break
            if tokens[sibling.opening + 1].text.upper() not in reads:
                raise SqlError("Cannot run this CTE: a retained CTE is not a read-only query.")
        retained = tokens[:cte.close + 1]
        if not dbt and any(t.text == "{" and _JINJA_OPEN.match(document, t.start) for t in retained):
            raise SqlError(_TEMPLATE_ERROR)
        if any(t.text == ";" or t.kind == "word" and t.text.upper() in _WRITE for t in retained):
            raise SqlError("Cannot run this CTE: a retained CTE is not a read-only query.")
        later = {_key(tokens[s.name], dialect) for s in top if s.name > cte.name}
        if later and any(t.kind in _IDENTIFIER and _key(t, dialect) in later
                         and not (i and retained[i - 1].kind == "word" and retained[i - 1].text.upper() == "AS")
                         for i, t in enumerate(retained)):
            raise SqlError("Cannot isolate this CTE: its prefix may refer to a later CTE.")
        lo = tokens[0].start
        hi = tokens[cte.close].end
        if tags:
            # Retain a literal config preamble, but never a previous statement.
            i = span.head
            while i and scanned[i - 1].kind in _TRIVIA:
                i -= 1
            lo = scanned[i].start
            _check_tags(document, tags, tokens, top, lo, hi)
        return SelectedCte(f"{document[lo:hi]}\nSELECT * FROM {tokens[cte.name].text}", (lo, hi))
    return None
