"""Recognize an explicitly highlighted top-level CTE without rewriting its SQL."""
from __future__ import annotations

from dataclasses import dataclass
import re

from datapug.extensions import get_dbt_extension
from datapug.fs import ProjectError
from datapug.sql import SQLEdit, SqlError, Token, _relation_sites, copied_span, cte_declarations, lex_sql, statement_spans

_JINJA_OPEN = re.compile(r"\{[{%#]")


@dataclass(frozen=True, slots=True)
class CteSpan:
    name: int
    opening: int
    close: int
    depth: int


def cte_spans(tokens: tuple[Token, ...], *, detached_headers: bool = False) -> list[CteSpan]:
    """Indices into significant tokens. Nested declarations are not outer siblings."""
    declarations = {opening: name for name, opening in cte_declarations(tokens, detached_headers=detached_headers)}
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
_TEMPLATE_ERROR = "Cannot identify this CTE in the template. Select a literal top-level CTE or use the compiled SQL view."


def _key(token: Token, dialect: str) -> str:
    name = token.text
    if token.kind == "quoted_identifier":
        quote = name[0]
        name = name[1:-1] if quote == "[" else name[1:-1].replace(quote * 2, quote)
        if dialect == "postgres":
            return name
    return name.translate(_ASCII_LOWER)


def _shadow(document: str, tags: tuple) -> str:
    chunks, offset = [], 0
    for tag in tags:
        blank = re.sub(r"[^\r\n]", " ", document[tag.start:tag.end])
        if tag.kind == "{" and not (tag.tokens and tag.tokens[0].text == "config"):
            blank = "0" + blank[1:]  # Not a candidate for a literal CTE identifier.
        chunks.extend((document[offset:tag.start], blank))
        offset = tag.end
    chunks.append(document[offset:])
    return "".join(chunks)


def _tokens(scanned: tuple[Token, ...], dialect: str) -> tuple[Token, ...]:
    significant = tuple(t for t in scanned if t.kind not in _TRIVIA)
    if dialect == "sqlite":
        # SQLite also accepts single-quoted names at identifier sites.
        return tuple(Token("quoted_identifier", t.text, t.start, t.end) if t.kind == "string" else t
                     for t in significant)
    return significant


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
            if head - 1 not in group:
                return {}  # A template generated the preceding sibling: don't infer reference bindings.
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
              dialect: str, document: str) -> set[CteSpan]:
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
            if t.text == "{" and _JINJA_OPEN.match(document, t.start):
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
                    spans: list[CteSpan], dialect: str, *, detached_headers: bool) -> None:
    """A partial selection inside a declaration must never turn into standalone DML."""
    closes = {s.opening: s.close for s in spans}
    for _, opening in cte_declarations(tokens, detached_headers=detached_headers):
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
    sql: str  # Native preview, or the intact template to render before isolation.
    edits: tuple[SQLEdit, ...]
    declaration: tuple[int, int]
    name: str
    needs_render: bool = False

    def editor_span(self, start: int, end: int) -> tuple[int, int] | None:
        if not 0 <= start < len(self.sql) or not start <= end <= len(self.sql):
            return None
        return copied_span((start, end), self.edits)


def _isolate(document: str, tokens: tuple[Token, ...], top: list[CteSpan], cte: CteSpan,
             bindings: dict[int, CteSpan], dialect: str) -> SelectedCte:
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
    if tail < len(tokens) and tokens[tail].text == ",":
        tail += 1  # A draft can end on a list comma or have one just before its final SELECT.
    if tail < len(tokens) and tokens[tail].text.upper() not in reads | _WRITE:
        raise SqlError("Cannot isolate this CTE: unsupported WITH clause boundary.")

    needed = _required(tokens, cte, bindings, dialect, document)
    last_kept = max(s.close for s in needed)
    lo, hi = tokens[0].start, tokens[last_kept].end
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
    name = tokens[cte.name]
    select = f"\nSELECT * FROM {name.text}"
    chunks.extend((document[cursor:hi], select))
    edits.append((hi, len(document), len(select)))
    return SelectedCte("".join(chunks), tuple(edits), (name.start, tokens[cte.close].end), name.text)


def rendered_cte_query(sql: str, name: str, *, dialect: str) -> SelectedCte:
    """Isolate a literal authored name in one rendered statement, never the model's final query."""
    scanned = lex_sql(sql, dialect=dialect)
    statements = iter(statement_spans(scanned, dialect=dialect))
    statement = next(statements, None)
    if statement is None or next(statements, None) is not None:
        raise SqlError("A CTE preview requires one rendered SQL statement.")
    tokens = _tokens(scanned[statement.head:statement.stop], dialect)
    names = _tokens(lex_sql(name, dialect=dialect), dialect)
    if tokens[0].text.upper() == "WITH" and len(names) == 1 and names[0].kind in _IDENTIFIER:
        key = _key(names[0], dialect)
        spans = cte_spans(tokens)
        top = [s for s in spans if not s.depth]
        matches = [s for s in top if _key(tokens[s.name], dialect) == key]
        if len(matches) == 1:
            return _isolate(sql, tokens, top, matches[0], _bindings(tokens, spans, dialect), dialect)
    raise SqlError("This source CTE cannot be matched unambiguously in rendered SQL.")


def selected_cte_query(document: str, start: int, end: int, *, dialect: str, dbt: bool = False,
                       at_caret: bool = False) -> SelectedCte | None:
    """Identify a CTE selection. For Jinja, render its statement before resolving dependencies.

    None means ordinary explicit selection; never fall back to the selection on SqlError.
    A needs_render result is context, NOT executable SQL: isolate its name with rendered_cte_query.
    """
    start, end = sorted((start, end))
    if not 0 <= start <= end <= len(document):
        return None
    while start < end and document[start].isspace():
        start += 1
    while end > start and document[end - 1].isspace():
        end -= 1
    if start == end and not at_caret:
        return None
    tags: tuple = ()
    incomplete = False
    if dbt and _JINJA_OPEN.search(document):
        ext = get_dbt_extension()
        if ext is not None:
            try:
                tags = tuple(ext.jinja_tags(document, strict=True))
            except ProjectError:
                tags = tuple(ext.jinja_tags(document))  # Still distinguish an ordinary explicit SQL selection.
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
        tokens = _tokens(scanned[span.head:span.stop], dialect)
        detached_headers = bool(tags) and outer_with
        spans = cte_spans(tokens, detached_headers=detached_headers)
        top = [cte for cte in spans if not cte.depth]
        bindings = _bindings(tokens, spans, dialect) if top and outer_with else {}
        if at_caret:
            containing = [s for s in spans if tokens[s.name].start <= start < tokens[s.close].end]
            cte = containing[0] if outer_with and len(containing) == 1 and not containing[0].depth else None
        else:
            first = next((i for i, t in enumerate(tokens) if t.end > start), len(tokens))
            last = next((i for i in reversed(range(first, len(tokens))) if tokens[i].start < end), -1)
            complete = last >= first and not partial_tag and tokens[first].start >= start and tokens[last].end <= end
            cte = _target(tokens, spans, top, first, last, bindings) if outer_with and complete else None
        if cte is None:
            if not at_caret:
                _guard_fragment(document, start, end, tokens, spans, dialect, detached_headers=detached_headers)
            return None
        if incomplete:
            raise SqlError(_TEMPLATE_ERROR)
        if tags:
            lo, hi = scanned[preamble].start, len(document)
            if span.terminator is not None and any(t.kind not in _TRIVIA for t in scanned[span.terminator + 1:]):
                hi = scanned[span.terminator].start
            if any(t.kind in {"%", "raw"} and not lo <= t.start < hi for t in tags):
                raise SqlError("A CTE preview cannot detach a Jinja block across SQL statements.")
            if any(lo <= t.start < hi for t in tags):
                name = tokens[cte.name]
                if (name.text != document[name.start:name.end] or
                        sum(_key(tokens[s.name], dialect) == _key(name, dialect) for s in top) != 1):
                    raise SqlError(_TEMPLATE_ERROR)
                edits = ([(0, lo, 0)] if lo else []) + ([(hi, len(document), 0)] if hi < len(document) else [])
                return SelectedCte(document[lo:hi], tuple(edits), (name.start, tokens[cte.close].end), name.text, True)
        return _isolate(document, tokens, top, cte, bindings, dialect)
    return None
