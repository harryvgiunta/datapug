"""Recognize an explicitly highlighted top-level CTE without rewriting its SQL."""
from __future__ import annotations

from dataclasses import dataclass
import re

from datapug.dbt import DbtError, _call, _JINJA_OPEN
from datapug.dbt_index import _Tag, _tags
from datapug.sql import SQLEdit, SqlError, Token, _relation_sites, copied_span, cte_declarations, lex_sql, statement_spans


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
_COMMAND_HEADS = frozenset("ALTER ANALYZE ATTACH BEGIN CALL CHECKPOINT COMMIT COPY CREATE DEALLOCATE DETACH DO "
                           "DROP EXECUTE GRANT IMPORT INSTALL LOAD LOCK PRAGMA PREPARE REFRESH REINDEX RELEASE "
                           "REPLACE RESET REVOKE ROLLBACK SAVEPOINT SET TRUNCATE VACUUM".split())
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


def _bindings(tokens: tuple[Token, ...], spans: list[CteSpan], dialect: str) -> dict[int, CteSpan]:
    """Resolve unqualified relation heads against the innermost visible WITH list."""
    names = {s.name for s in spans}
    enclosing: dict[int, int] = {}
    stack: list[int] = []
    ends = {-1: len(tokens)}
    for i, token in enumerate(tokens):
        if i in names:
            enclosing[i] = stack[-1] if stack else -1
        if token.text == "(":
            stack.append(i)
        elif token.text == ")" and stack:
            ends[stack.pop()] = i

    # Each declaration is visible until the end of the containing query, not
    # through unrelated sibling subqueries. Non-recursive PG/DuckDB CTEs only
    # become visible after their body. SQLite also allows implicit recursion.
    visible: dict[str, list[tuple[int, int, CteSpan]]] = {}
    group: dict[int, int] = {}
    for cte in sorted(spans, key=lambda s: s.name):
        head = cte.name - 1
        if tokens[head].text == ",":
            head = group[head - 1]
        elif tokens[head].text.upper() == "RECURSIVE":
            head -= 1
        group[cte.close] = head
        recursive = tokens[head + 1].text.upper() == "RECURSIVE" or dialect == "sqlite"
        lo = head if recursive else cte.close
        hi = ends.get(enclosing[cte.name], len(tokens))
        visible.setdefault(_key(tokens[cte.name], dialect), []).append((lo, hi, cte))

    sites = set(_relation_sites(tokens, dialect=dialect))
    # TABLE t is a query expression in PostgreSQL/DuckDB. SQLite's `x IN t`
    # is shorthand for a subquery over t and binds a CTE just like FROM t.
    introducer = "IN" if dialect == "sqlite" else "TABLE"
    sites.update(i + 1 for i, t in enumerate(tokens[:-1]) if t.kind == "word" and t.text.upper() == introducer)
    result: dict[int, CteSpan] = {}
    for i in sites:
        if tokens[i].kind not in _IDENTIFIER or i + 1 < len(tokens) and tokens[i + 1].text in {".", "("}:
            continue
        matches = visible.get(_key(tokens[i], dialect), ())
        match = max((s for lo, hi, s in matches if lo < i < hi), key=lambda s: s.depth, default=None)
        if match is not None:
            result[i] = match
    return result


def _target(tokens: tuple[Token, ...], spans: list[CteSpan], top: list[CteSpan],
            first: int, last: int, bindings: dict[int, CteSpan]) -> CteSpan | None:
    for cte in top:
        if first == last == cte.name or (first, last) in {
            (cte.opening, cte.close), (cte.opening + 1, cte.close - 1),
        }:
            return cte
    # Leading/trailing list commas are harmless, as are WITH and RECURSIVE.
    begin = first + (tokens[first].text == ",")
    finish = last - (tokens[last].text == ",")
    if top and (begin == 0 or begin == 1 and tokens[1].text.upper() == "RECURSIVE"):
        begin = top[0].name
    if any(s.name == begin for s in top):
        return next((s for s in top if s.name >= begin and s.close == finish), None)
    if first != last or not (cte := bindings.get(first)) or cte.depth:
        return None
    if any(s.opening < first < s.close and tokens[s.opening + 1].text.upper() in _WRITE for s in spans):
        return None
    if top and first > top[-1].close and tokens[top[-1].close + 1].text.upper() not in _READ | {"FROM"}:
        return None  # A DELETE target is a physical table, not a CTE reference.
    return cte


def _required(tokens: tuple[Token, ...], target: CteSpan, bindings: dict[int, CteSpan],
              dialect: str, dbt: bool, document: str) -> set[CteSpan]:
    reads = _READ | ({"FROM"} if dialect == "duckdb" else set())
    needed = set()
    pending = [target]
    while pending:
        cte = pending.pop()
        if cte in needed:
            continue
        needed.add(cte)
        if tokens[cte.opening + 1].text.upper() not in reads:
            raise SqlError("Cannot run this CTE: a retained CTE is not a read-only query.")
        for i in range(cte.opening + 1, cte.close):
            t = tokens[i]
            word = t.text.upper() if t.kind == "word" else ""
            if word in _WRITE or t.text == ";":
                raise SqlError("Cannot run this CTE: a retained CTE is not a read-only query.")
            if not dbt and t.text == "{" and _JINJA_OPEN.match(document, t.start):
                raise SqlError(_TEMPLATE_ERROR)
            if dialect == "duckdb":
                dynamic = (t.kind in _IDENTIFIER and _key(t, dialect) in {"query", "query_table"}
                           and tokens[i + 1].text == "(")
                alias = t.text == ":" and tokens[i - 1].text != ":" and tokens[i + 1].text != ":"
                if dynamic or alias or word in {"PIVOT", "UNPIVOT"} or (
                        word == "FROM" and tokens[i - 1].text == "(" and i != cte.opening + 1):
                    raise SqlError("Cannot resolve this CTE's relation bindings safely.")
            if dialect == "postgres":
                if t.kind in _IDENTIFIER and len(_key(t, dialect).encode("utf-8")) > 63:
                    raise SqlError("Cannot resolve a server-truncated identifier safely.")
                if word == "ONLY" and tokens[i - 1].text.upper() in {"FROM", "TABLE", "JOIN", "LATERAL", ",", "("}:
                    raise SqlError("Cannot resolve this CTE's relation bindings safely.")
            binding = bindings.get(i)
            if binding is not None and not binding.depth and binding not in needed:
                pending.append(binding)
    return needed


def _guard_fragment(document: str, start: int, end: int, tokens: tuple[Token, ...],
                    spans: list[CteSpan], dialect: str) -> None:
    """A partial selection inside a declaration must never turn into standalone DML."""
    closes = {s.opening: s.close for s in spans}
    for _, opening in cte_declarations(tokens):
        close = closes.get(opening)
        if start < tokens[opening].end or close is not None and start >= tokens[close].start:
            continue
        # Inspect the actual fragment, not just whole document tokens: its end
        # might cut an identifier, or its start might lie inside a SQL comment.
        try:
            fragment = lex_sql(document[start:end], dialect=dialect)
        except SqlError:
            return  # Ordinary Run reports the lexical error before dispatching any statement.
        for statement in statement_spans(fragment, dialect=dialect):
            head = fragment[statement.head].text.upper()
            if head in _COMMAND_HEADS or any(t.kind == "word" and t.text.upper() in _WRITE
                                             for t in fragment[statement.head:statement.stop]):
                raise SqlError("Cannot run a write inside a highlighted CTE as a standalone statement.")
            if close is None and head in _READ | {"FROM"} and (
                    opening + 1 == len(tokens) or start <= tokens[opening + 1].start):
                raise SqlError("Finish the CTE's closing parenthesis before running its body; no query or write was sent.")


@dataclass(frozen=True, slots=True)
class SelectedCte:
    sql: str
    edits: tuple[SQLEdit, ...]  # Deletions plus the generated terminal SELECT.
    declaration: tuple[int, int]

    def editor_span(self, start: int, end: int) -> tuple[int, int] | None:
        if not 0 <= start < len(self.sql) or not start <= end <= len(self.sql):
            return None
        return copied_span((start, end), self.edits)


def selected_cte_query(document: str, start: int, end: int, *, dialect: str, dbt: bool = False) -> SelectedCte | None:
    """Return the authored declarations needed to read the last highlighted CTE.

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
    partial_tag = any(tag.start < start < tag.end or tag.start < end < tag.end for tag in tags)
    shadow = _shadow(document, tags) if tags else document
    try:
        scanned = lex_sql(shadow, dialect=dialect)
    except SqlError as exc:
        if exc.span is None:
            return None
        # Keep the unfinished region opaque, so even a selection inside it can
        # be checked for partial writes without inventing a closing delimiter.
        offset = exc.span[0]
        scanned = (*lex_sql(shadow[:offset], dialect=dialect), Token("incomplete", shadow[offset:], offset, len(shadow)))
    for span in statement_spans(scanned, dialect=dialect):
        preamble = span.head
        while preamble and scanned[preamble - 1].kind in _TRIVIA:
            preamble -= 1
        if start < scanned[preamble].start or end > scanned[span.stop - 1].end:
            continue
        outer_with = scanned[span.head].text.upper() == "WITH"
        if not outer_with and not any(t.kind == "word" and t.text.upper() == "WITH" and t.start < start
                                      for t in scanned[span.head:span.stop]):
            continue
        tokens = tuple(t for t in scanned[span.head:span.stop] if t.kind not in _TRIVIA)
        if dialect == "sqlite":
            # SQLite also accepts single-quoted names at identifier sites.
            tokens = tuple(Token("quoted_identifier", t.text, t.start, t.end) if t.kind == "string" else t for t in tokens)
        first = next((i for i, t in enumerate(tokens) if t.end > start), len(tokens))
        last = next((i for i in reversed(range(first, len(tokens))) if tokens[i].start < end), -1)
        spans = cte_spans(tokens)
        top = [cte for cte in spans if not cte.depth]
        bindings = _bindings(tokens, spans, dialect) if top and outer_with else {}
        complete = last >= first and not partial_tag and tokens[first].start >= start and tokens[last].end <= end
        cte = _target(tokens, spans, top, first, last, bindings) if outer_with and complete else None
        if cte is None:
            _guard_fragment(document, start, end, tokens, spans, dialect)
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
        final_comma = tail == len(tokens) - 1 and tokens[tail].text == ","
        if tail < len(tokens) and not final_comma and tokens[tail].text.upper() not in reads | _WRITE:
            raise SqlError("Cannot isolate this CTE: unsupported WITH clause boundary.")
        needed = _required(tokens, cte, bindings, dialect, dbt, document)
        lo = tokens[0].start
        last_kept = max(s.close for s in needed)
        hi = tokens[last_kept].end
        if tags:
            # Retain a literal config preamble, but never a previous statement.
            lo = scanned[preamble].start
            _check_tags(document, tags, tokens, top, lo, hi)

        chunks: list[str] = []
        edits: list[SQLEdit] = [(0, lo, 0)] if lo else []
        cursor = lo
        for index, sibling in enumerate(top):
            if sibling.close > last_kept:
                break
            if sibling not in needed:
                a, b = tokens[sibling.name].start, tokens[top[index + 1].name].start
                chunks.append(document[cursor:a])
                edits.append((a, b, 0))
                cursor = b
        select = f"\nSELECT * FROM {tokens[cte.name].text}"
        chunks.extend((document[cursor:hi], select))
        edits.append((hi, len(document), len(select)))
        return SelectedCte("".join(chunks), tuple(edits), (tokens[cte.name].start, tokens[cte.close].end))
    return None
