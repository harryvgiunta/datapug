"""Bounded, tolerant SQL scope discovery for editor completion only.

This module deliberately does not validate, compile, rewrite, or execute SQL.
Unknown expression names/types stay unknown rather than becoming schema facts.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import lru_cache
import re

from datapug.sql import RoutineDef, SchemaContext, Token, lex_sql, parameter_types
from .models import Call, Context, Field, Relation
from .catalog import continuations_for, functions_for, keywords_for, types_for
from .index import completion_table
from .statements import _POST_RELATION_WORDS, _after_set_op, split_tolerant_statements

_MAX_CHARS = 200_000
_MAX_TOKENS = 24_000
_MAX_DEPTH = 24
_MAX_FIELDS = 16_384
_IDS = frozenset({"word", "quoted_identifier", "parameter"})
_STOP = frozenset("SELECT FROM WHERE JOIN LEFT RIGHT FULL INNER OUTER CROSS NATURAL ON USING GROUP ORDER HAVING LIMIT OFFSET FETCH UNION INTERSECT EXCEPT RETURNING SET VALUES WINDOW QUALIFY INSERT UPDATE DELETE INTO AS WITH RECURSIVE LATERAL TABLESAMPLE FOR WHEN THEN ELSE END AND OR ASC DESC NULLS BY OVER PARTITION ROWS RANGE GROUPS CALL".split())
_ALIAS_STOP = _STOP | frozenset({"CREATE", "ALTER", "DROP", "TRUNCATE", "MERGE", "EXPLAIN", "BEGIN", "COMMIT", "ROLLBACK", "PIVOT", "UNPIVOT"})
_COMPARISONS = frozenset({"=", "<", ">", "<=", ">=", "<>", "!="})


def _scan(text: str, dialect: str) -> tuple[Token, ...]:
    return lex_sql(text, dialect=dialect, allow_incomplete=True)


def command_span(document: str, offset: int, *, dialect: str = "postgres") -> tuple[int, int, str] | None:
    """Return only the command word at the caret, never SQL trivia or literals."""
    if len(document) > _MAX_CHARS:
        return None
    match = re.search(r"\\([A-Za-z-]*)\Z", document[:offset])
    if match is None:
        return None
    dialect = "sqlite" if dialect.lower() in {"sqlite", "d1"} else dialect.lower()
    for token in _scan(document, dialect):
        if token.start <= match.start() < token.end:
            if token.kind in {"string", "dollar_string", "comment", "quoted_identifier"}:
                return None
            break
    tail = re.match(r"[A-Za-z-]*", document[offset:])
    assert tail is not None
    return match.start(), offset + tail.end(), match.group(1)


def _name(token: Token) -> str:
    value = token.text
    if token.kind == "quoted_identifier":
        quote = value[0]
        close = "]" if quote == "[" else quote
        value = value[1:]
        if value.endswith(close):
            value = value[:-1]
        return value.replace(close * 2, close)
    return value.lower()


def _decode_key(text: str, dialect: str) -> tuple[str, ...]:
    parts = tuple(_name(t) for t in _scan(text, dialect) if t.kind in _IDS)
    return parts if dialect == "postgres" else tuple(part.lower() for part in parts)


_cached_key = lru_cache(maxsize=8192)(_decode_key)


def _key(text: str, dialect: str) -> tuple[str, ...]:
    # Cache only short names, not arbitrarily large unfinished SQL fragments.
    return (_cached_key if len(text) <= 512 else _decode_key)(text, dialect)


def _indirect(field: Field) -> Field:
    return replace(field, table=None, column=None, values=None, occurrence=None)


def _merge(local: tuple[Relation, ...], outer: tuple[Relation, ...], dialect: str) -> tuple[Relation, ...]:
    names = {_key(r.reference, dialect) for r in local}
    return local + tuple(replace(r, outer=True) for r in outer if _key(r.reference, dialect) not in names)


@dataclass(frozen=True)
class _Source:
    start: int
    body_end: int  # Exclusive token indices, before and after an optional alias.
    end: int
    alias: int | None
    relation: Relation
    join_group: int
    predicate_only: bool  # DuckDB SEMI/ANTI right input; still binds in its own ON/USING.


def _join_left(sources: list[_Source], group: int) -> tuple[Relation, ...]:
    return tuple(s.relation for s in sources if s.join_group == group and not s.predicate_only)


@dataclass
class _Scope:
    lo: int
    hi: int
    start: int
    end: int
    relations: tuple[Relation, ...] = ()
    ctes: tuple[Relation, ...] = ()
    outputs: tuple[Field, ...] = ()
    projection_slots: tuple[Field, ...] | None = None
    editable_stars: set[int] = field(default_factory=set)  # Token start offsets.
    children: list[_Scope] = field(default_factory=list)
    # Relation source positions make JOIN ON/USING visibility left-to-right.
    sources: list[_Source] = field(default_factory=list)
    # Cursor offsets at which the next legal part of a WITH declaration changes.
    cte_steps: list[tuple[int, str]] = field(default_factory=list)
    insert_open: int | None = None
    conflict: int | None = None
    projection_span: tuple[int, int] | None = None


@dataclass
class _Budget:
    tokens: int
    fields: int

    def take_fields(self, count: int) -> bool:
        self.fields -= count
        return self.fields >= 0


@dataclass(slots=True)
class _ParenFrame:
    opening: int
    is_query: bool
    allow_from: bool
    seen_from: bool = False


_FROM_CALLS = {"EXTRACT", "TRIM", "SUBSTRING", "OVERLAY"}
_UNCLOSED_CLAUSE_STOPS = {
    "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT",
    "WINDOW", "QUALIFY", "UNION", "INTERSECT", "EXCEPT", "RETURNING", "INTO",
}


class _Model:
    def __init__(self, text: str, tokens: tuple[Token, ...], schema: SchemaContext, dialect: str,
                 depth: int = 0, bindings: dict[str, Field] | None = None,
                 budget: _Budget | None = None):
        self.text, self.tokens, self.schema, self.dialect = text, tokens, schema, dialect
        self.depth, self.bindings = depth, bindings or {}
        self.native_routines: dict[tuple[str, ...], RoutineDef] | None = None
        self.unclosed_cte_stops: dict[int, int] = {}
        self.pairs: dict[int, int] = {}
        stack: list[int] = []
        for i, token in enumerate(tokens):
            if token.kind == "symbol" and token.text in {"(", "["}:
                stack.append(i)
            elif token.kind == "symbol" and token.text in {")", "]"} and stack and tokens[stack[-1]].text == (
                    "(" if token.text == ")" else "["):
                opening = stack.pop()
                self.pairs[opening] = i
        if stack:
            # Unbalanced delimiters: keep an unclosed call like `max(x. FROM t)`
            # from stealing a surrounding CTE or subquery closing parenthesis.
            self.pairs = self._recover_unbalanced_pairs(tokens)
        self.budget = budget if budget is not None else _Budget(_MAX_TOKENS * 4, _MAX_FIELDS)

    @staticmethod
    def _recover_unbalanced_pairs(tokens: tuple[Token, ...]) -> dict[int, int]:
        pairs: dict[int, int] = {}
        stack: list[_ParenFrame] = []
        for i, token in enumerate(tokens):
            if token.kind == "symbol" and token.text in {"(", "["}:
                is_query = (token.text == "(" and i + 1 < len(tokens)
                            and tokens[i + 1].kind == "word"
                            and tokens[i + 1].text.upper() in {"SELECT", "WITH", "VALUES"})
                allow_from = (token.text == "(" and i > 0 and tokens[i - 1].kind == "word"
                              and tokens[i - 1].text.upper() in _FROM_CALLS)
                stack.append(_ParenFrame(i, is_query, allow_from))
            elif token.kind == "symbol" and token.text in {")", "]"}:
                want = "(" if token.text == ")" else "["
                if want == "(":
                    while (len(stack) > 1 and tokens[stack[-1].opening].text == "("
                           and not stack[-1].is_query and stack[-1].seen_from
                           and any(frame.is_query for frame in stack[:-1])):
                        pairs[stack.pop().opening] = len(tokens)
                if stack and tokens[stack[-1].opening].text == want:
                    pairs[stack.pop().opening] = i
            elif (token.kind == "word" and token.text.upper() == "FROM"
                  and stack and tokens[stack[-1].opening].text == "("
                  and not stack[-1].is_query and not stack[-1].allow_from
                  and not (i > 0 and tokens[i - 1].kind == "word" and tokens[i - 1].text.upper() == "DISTINCT")):
                stack[-1].seen_from = True
        for frame in stack:
            pairs[frame.opening] = len(tokens)
        return pairs

    def _unclosed_stop(self, opening: int, hi: int) -> int:
        if (self.tokens[opening].text != "(" or self.pairs.get(opening, opening) < len(self.tokens)
                or self.upper(opening + 1) in {"SELECT", "WITH", "VALUES"}):
            return min(self.pairs.get(opening, hi), hi)
        prev = self.upper(opening - 1)
        allow_from = prev in _FROM_CALLS
        allow_where = prev == "FILTER"
        allow_order = prev in {"OVER", "GROUP"} or (self.tokens[opening - 1].kind in _IDS if opening > 0 else False)
        j = opening + 1
        while j < hi:
            if self.tokens[j].text in {"(", "["}:
                close = self.pairs.get(j, j)
                j = (close + 1) if close < hi else (j + 1)
                continue
            word = self.upper(j)
            if word in _UNCLOSED_CLAUSE_STOPS:
                if word == "FROM" and (allow_from or self.upper(j - 1) == "DISTINCT"):
                    j += 1
                    continue
                if word == "WHERE" and allow_where:
                    j += 1
                    continue
                if word == "ORDER" and allow_order:
                    j += 1
                    continue
                return j
            j += 1
        return hi

    def _step(self, i: int, hi: int) -> int:
        if i in self.unclosed_cte_stops:
            return min(self.unclosed_cte_stops[i], hi)
        if self.tokens[i].text == "(" and self.pairs.get(i, i) >= len(self.tokens):
            stop = self._unclosed_stop(i, hi)
            return stop if stop < hi else hi
        return self.pairs.get(i, i) + 1

    def _paren_open_at(self, opening: int, scope_hi: int, offset: int) -> bool:
        if opening in self.unclosed_cte_stops:
            stop = min(self.unclosed_cte_stops[opening], scope_hi)
            return stop >= scope_hi or self.tokens[stop].start >= offset
        close = self.pairs.get(opening, scope_hi)
        if close < len(self.tokens):
            return self.tokens[close].start >= offset
        stop = self._unclosed_stop(opening, scope_hi)
        return stop >= scope_hi or self.tokens[stop].start >= offset

    def upper(self, i: int) -> str:
        return self.tokens[i].text.upper() if 0 <= i < len(self.tokens) and self.tokens[i].kind == "word" else ""

    def top(self, lo: int, hi: int):
        while lo < hi:
            yield lo
            lo = self._step(lo, hi)

    def split(self, lo: int, hi: int) -> list[tuple[int, int]]:
        parts, start = [], lo
        for i in self.top(lo, hi):
            if self.tokens[i].text == ",":
                parts.append((start, i))
                start = i + 1
        parts.append((start, hi))
        return parts

    def identifier(self, i: int, hi: int) -> tuple[str, int]:
        if i >= hi or self.tokens[i].kind not in _IDS:
            return "", i
        start = i
        i += 1
        while i + 1 < hi and self.tokens[i].text == "." and self.tokens[i + 1].kind in _IDS:
            i += 2
        return self.text[self.tokens[start].start:self.tokens[i - 1].end], i

    def relation(self, name: str, ctes: tuple[Relation, ...]) -> Relation | None:
        relation = next((r for r in reversed(ctes) if _key(r.reference, self.dialect) == _key(name, self.dialect)), None)
        if relation is not None:
            # Two references to one CTE are two input row occurrences. Keep
            # composite key components together within each reference only.
            fields = relation.projection_slots if relation.projection_slots is not None else relation.fields
            if not self.budget.take_fields(len(fields)):
                return Relation(name, name)
            bindings = {origin: object() for origin in {f.occurrence for f in fields} if origin is not None}
            if bindings:
                fields = tuple(replace(f, occurrence=bindings[f.occurrence]) if f.occurrence is not None else f
                               for f in fields)
            return replace(relation, reference=name, fields=tuple(f for f in fields if f.name),
                           projection_slots=fields if relation.projection_slots is not None else None)
        table = completion_table(self.schema, name, self.dialect)
        if table is not None:
            if not self.budget.take_fields(len(table.columns)):
                return Relation(name, name, table=table.name, doc=table.doc)
            occurrence = object()
            fields = tuple(Field(c.name, c.type, table.name, c.name, c.doc, c.values, occurrence)
                           for c in table.columns)
            return Relation(name, name, fields, table.name, table.doc, projection_slots=fields or None)
        return None

    def resolve(self, lo: int, hi: int, relations: tuple[Relation, ...]) -> Field | None:
        while lo < hi and self.tokens[lo].text == "(" and self.pairs.get(lo) == hi - 1:
            lo, hi = lo + 1, hi - 1
        if hi == lo + 1 and self.tokens[lo].kind == "parameter":
            return self.bindings.get(self.tokens[lo].text[1:].lower())
        name, end = self.identifier(lo, hi)
        if not name or end != hi:
            return None
        parts = _key(name, self.dialect)
        if not parts:
            return None
        leaf = parts[-1]
        candidates = []
        unknown_locals = []
        for relation in relations:
            if len(parts) > 1 and _key(relation.reference, self.dialect) != parts[:-1]:
                continue
            if not relation.outer and relation.projection_slots is None:
                unknown_locals.append(relation)
            for column in relation.fields:
                # PostgreSQL folds the reference, never a quoted catalog name.
                actual = column.name if self.dialect == "postgres" else column.name.lower()
                expected = leaf if self.dialect == "postgres" else leaf.lower()
                if actual == expected:
                    candidates.append((relation, column))
        local = [(r, f) for r, f in candidates if not r.outer]
        matches = local or candidates
        if len(matches) != 1:
            return None
        owner, column = matches[0]
        # An unresolved local source may bind this name instead, including
        # when the only known column is from a correlated outer query.
        if column.table and any(r is not owner for r in unknown_locals):
            return _indirect(column)
        return column

    def native(self, name: str) -> RoutineDef | None:
        if self.native_routines is None:
            self.native_routines = {}
            for routine in self.schema.routines:
                self.native_routines.setdefault(_key(routine.name, self.dialect), routine)
        return self.native_routines.get(_key(name, self.dialect))

    def expression(self, lo: int, hi: int, relations: tuple[Relation, ...]) -> Field | None:
        if lo >= hi:
            return None
        direct = self.resolve(lo, hi, relations)
        if direct is not None:
            return direct
        top = list(self.top(lo, hi))
        casts = [i for i in top if self.tokens[i].text == "::" or (
            self.tokens[i].text == ":" and i + 1 < hi and self.tokens[i + 1].text == ":")]
        if casts:
            at = casts[-1]
            begin = at + (2 if self.tokens[at].text == ":" else 1)
            typ = self.text[self.tokens[begin].start:self.tokens[hi - 1].end] if begin < hi else ""
            return Field("", typ)
        first = self.tokens[lo]
        if self.upper(lo) == "CAST" and lo + 1 < hi and self.tokens[lo + 1].text == "(":
            close = min(self.pairs.get(lo + 1, hi), hi)
            as_at = next((i for i in self.top(lo + 2, close) if self.upper(i) == "AS"), None)
            if as_at is not None and as_at + 1 < close:
                typ = self.text[self.tokens[as_at + 1].start:self.tokens[close - 1].end]
                return Field("", typ)
        if hi == lo + 1:
            if first.kind in {"string", "dollar_string"}:
                return Field("", "text")
            if first.kind == "number":
                return Field("", "numeric" if any(c in first.text.lower() for c in ".e") else "integer")
            if self.upper(lo) in {"TRUE", "FALSE"}:
                return Field("", "boolean")
        name, end = self.identifier(lo, hi)
        if name and end < hi and self.tokens[end].text == "(":
            routine = self.native(name)
            if routine:
                return Field("", routine.return_type)
            if name.lower() == "count":
                return Field("", "bigint")
            if name.lower() in {"min", "max", "sum", "avg", "coalesce", "nullif"}:
                args = self.split(end + 1, min(self.pairs.get(end, hi), hi))
                original = self.expression(*args[0], relations) if args else None
                if original:
                    return Field("", original.type)
        return None

    def projection_parts(self, lo: int, hi: int):
        for start, end in self.split(lo, hi):
            if start >= end:
                continue
            alias = None
            top = list(self.top(start, end))
            as_at = next((i for i in reversed(top) if self.upper(i) == "AS"), None)
            if as_at is not None and as_at + 1 < end and self.tokens[as_at + 1].kind in _IDS:
                alias, end = _name(self.tokens[as_at + 1]), as_at
            elif (end - start > 1 and self.tokens[end - 1].kind in _IDS
                  and self.upper(end - 1) not in _STOP and self.upper(end - 1) not in keywords_for(self.dialect)):
                previous = self.tokens[end - 2]
                if previous.text not in {".", "::", ":", "+", "-", "*", "/", "=", "||"} and previous.end < self.tokens[end - 1].start:
                    alias, end = _name(self.tokens[end - 1]), end - 1
            yield start, end, alias

    def projection(self, lo: int, hi: int, relations: tuple[Relation, ...], *, merged_star: bool,
                   editable_stars: set[int]):
        result: list[Field] = []
        ordered = True
        for start, end, alias in self.projection_parts(lo, hi):
            if end <= start:
                continue
            if self.tokens[end - 1].text == "*":
                bare = end == start + 1
                if bare or self.tokens[end - 2].text == ".":
                    if bare:
                        sources = tuple(r for r in relations if not r.outer)
                    else:
                        qualifier, after = self.identifier(start, end - 2)
                        sources = tuple(r for r in relations if qualifier and after == end - 2
                                        and _key(r.reference, self.dialect) == _key(qualifier, self.dialect))
                    width = sum(len(r.projection_slots if r.projection_slots is not None else r.fields)
                                for r in sources)
                    if not self.budget.take_fields(width):
                        editable_stars.clear()
                        return (), None
                    if bare and merged_star:
                        # USING/NATURAL can merge and reorder output columns.
                        result.extend(_indirect(f) for r in sources for f in r.fields)
                        ordered = False
                    else:
                        complete = bool(sources) and (bare or len(sources) == 1) and all(
                            r.projection_slots is not None for r in sources)
                        ordered &= complete
                        if complete and alias is None:
                            editable_stars.add(self.tokens[end - 1].start)
                        for relation in sources:
                            slots = relation.projection_slots
                            result.extend(relation.fields if slots is None else slots)
                    continue
            if self.dialect == "duckdb":
                for i in range(start, end):
                    t = self.tokens[i]
                    if (t.text == "*" and (i == start or self.tokens[i - 1].text == ".")
                            or (t.kind in _IDS and _name(t).upper() in {"COLUMNS", "UNNEST"}
                                and i + 1 < end and self.tokens[i + 1].text == "(")):
                        ordered = False
                        break
            if not self.budget.take_fields(1):
                editable_stars.clear()
                return (), None
            value = self.expression(start, end, relations)
            if value is None and alias is None and self.upper(end - 1) not in keywords_for(self.dialect):
                # A bare projected identifier names the CTE output even if its
                # input has no schema. That supplies neither a type nor lineage.
                name, stop = self.identifier(start, end)
                if name and stop == end and self.tokens[end - 1].kind != 'parameter':
                    parts = _key(name, self.dialect)
                    sources = [r for r in relations if len(parts) == 1 or _key(r.reference, self.dialect) == parts[:-1]]
                    if len(sources) == 1 and sources[0].projection_slots is None:
                        value = Field(_name(self.tokens[end - 1]))
                        ordered = False  # Not evidence for a catalog-backed star edit.
            value = value or Field('')
            result.append(replace(value, name=alias) if alias is not None else value)
        return tuple(f for f in result if f.name), tuple(result) if ordered else None

    def grouping(self, scope: _Scope, start: int, end: int, clause: str, anchor: int):
        """Retain SQL expressions, not output names, for a complete GROUP BY edit."""
        if scope.projection_span is None:
            return (), (), "", False, False, False
        native = keywords_for(self.dialect)
        routines = self.schema.routines or functions_for(self.dialect)
        kinds: dict[tuple[str, ...], set[str]] = {}
        for routine in routines:
            if routine.kind not in {"aggregate", "window"}:
                continue
            name = _key(routine.name, self.dialect)
            kinds.setdefault(name, set()).add(routine.kind)
            kinds.setdefault(name[-1:], set()).add(routine.kind)

        def quoted(name: str) -> str:
            if re.fullmatch(r"[a-z_][a-z_0-9$]*", name) and name.upper() not in native:
                return name
            return '"' + name.replace('"', '""') + '"'

        def expression_key(a: int, b: int) -> tuple:
            while a < b and self.tokens[a].text == "(" and self.pairs.get(a) == b - 1:
                a, b = a + 1, b - 1
            name, after = self.identifier(a, b)
            if name and after == b and self.resolve(a, b, scope.relations) is not None:
                parts = _key(name, self.dialect)
                matches = [(r, f) for r in scope.relations for f in r.fields
                           if (f.name if self.dialect == "postgres" else f.name.lower()) == parts[-1]
                           and (len(parts) == 1 or _key(r.reference, self.dialect) == parts[:-1])]
                local = [(r, f) for r, f in matches if not r.outer]
                relation, column = (local or matches)[0]
                return ("field", _key(relation.reference, self.dialect), column.name)
            return tuple((t.kind, t.text.lower() if t.kind == "word" else t.text) for t in self.tokens[a:b])

        pending: dict[tuple, str] = {}
        aliases: dict[str, tuple] = {}
        outputs: list[Field] = []
        ordinals: list[tuple | None] = []
        unknown_star = False
        has_aggregate = False
        for a, b, alias in self.projection_parts(*scope.projection_span):
            if a >= b:
                continue
            star = self.tokens[b - 1].text == "*" and (b == a + 1 or self.tokens[b - 2].text == ".")
            if star:
                qualifier = self.text[self.tokens[a].start:self.tokens[b - 2].start] if b > a + 1 else ""
                sources = [r for r in scope.relations if not r.outer
                           and (not qualifier or _key(r.reference, self.dialect) == _key(qualifier, self.dialect))]
                unknown_star |= self.tokens[b - 1].start not in scope.editable_stars
                if not self.budget.take_fields(sum(len(r.fields) for r in sources)):
                    return (), (), "", False, False, False
                for relation in sources:
                    for column in relation.fields:
                        key = ("field", _key(relation.reference, self.dialect), column.name)
                        pending.setdefault(key, relation.reference + "." + quoted(column.name))
                        outputs.append(column)
                        ordinals.append(key)
                continue
            ordinals.append(None)
            row_expression, excluded = False, False
            references: list[tuple[int, int]] = []
            i = a
            while i < b:
                word = self.upper(i)
                if word == "SELECT":
                    # A subquery owns a different grouping scope.
                    references.clear()
                    excluded = True
                    break
                if word == "OVER":
                    excluded = True
                if self.tokens[i].kind not in _IDS:
                    i += 1
                    continue
                name, after = self.identifier(i, b)
                if after < b and self.tokens[after].text == "(":
                    routine_kinds = kinds.get(_key(name, self.dialect), set())
                    if routine_kinds & {"aggregate", "window"}:
                        excluded = True
                        close = min(self.pairs.get(after, b), b)
                        tail = close + 1
                        if self.upper(tail) == "WITHIN" and self.upper(tail + 1) == "GROUP":
                            tail = min(self.pairs.get(tail + 2, b), b) + 1
                        if self.upper(tail) == "FILTER":
                            tail = min(self.pairs.get(tail + 1, b), b) + 1
                        if "aggregate" in routine_kinds and self.upper(tail) != "OVER":
                            # Aggregate inputs (including FILTER/ordered-set keys)
                            # do not become grouping keys. Window inputs do.
                            has_aggregate = True
                            i = tail
                            continue
                elif self.resolve(i, after, scope.relations) is not None:
                    row_expression = True
                    references.append((i, after))
                elif (not any(r.fields for r in scope.relations) and word not in native
                      and word not in {"NULL", "TRUE", "FALSE", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP",
                                       "LOCALTIME", "LOCALTIMESTAMP", "CURRENT_USER", "SESSION_USER", "SYSTEM_USER", "CURRENT_ROLE", "CURRENT_SCHEMA"}
                      and self.tokens[i].kind != "parameter"
                      and (i == a or self.tokens[i - 1].text not in {"::", ":"}) and self.upper(i - 1) != "AS"):
                    # Before FROM is written, retain explicit unknown field references.
                    row_expression = True
                    references.append((i, after))
                i = after
            if excluded:
                for first, last in references:
                    pending.setdefault(expression_key(first, last),
                                       self.text[self.tokens[first].start:self.tokens[last - 1].end])
                continue
            if not row_expression:
                continue
            key = expression_key(a, b)
            ordinals[-1] = key
            pending.setdefault(key, self.text[self.tokens[a].start:self.tokens[b - 1].end])
            value = self.expression(a, b, scope.relations)
            if alias is not None:
                aliases[alias if self.dialect == "postgres" else alias.lower()] = key
                outputs.append(replace(value, name=alias) if value else Field(alias))
            elif value is not None and value.name:
                outputs.append(value)

        prefix, slot = "", False
        if clause == "group":
            begin = anchor + 1
            if self.upper(begin) == "BY" and self.tokens[begin].end <= start:
                begin += 1
                finish = next((i for i in self.top(begin, scope.hi)
                               if self.upper(i) in {"FROM", "HAVING", "ORDER", "LIMIT", "OFFSET", "WINDOW", "QUALIFY"}), scope.hi)
                for a, b in self.split(begin, finish):
                    if a == b or (self.tokens[a].start >= start and self.tokens[a].start <= end):
                        slot = True
                        continue
                    key = expression_key(a, b)
                    if b == a + 1 and self.tokens[a].kind in _IDS:
                        key = aliases.get(_name(self.tokens[a]), key)
                    elif b == a + 1 and self.tokens[a].kind == "number" and self.tokens[a].text.isdigit():
                        digits = self.tokens[a].text.lstrip("0") or "0"
                        ordinal = int(digits) if len(digits) <= len(str(len(ordinals))) else 0
                        if not unknown_star and 0 < ordinal <= len(ordinals):
                            key = ordinals[ordinal - 1]
                    if key is not None:
                        pending.pop(key, None)
            else:
                prefix, slot = "BY ", True
        has_non_agg = bool(pending) or unknown_star
        return (() if unknown_star else tuple(pending.values())), tuple(outputs), prefix, slot, has_aggregate, has_non_agg

    def renamed(self, relation: Relation, opening: int, hi: int) -> tuple[Relation, int]:
        close = min(self.pairs.get(opening, hi), hi)
        names = [_name(self.tokens[a]) for a, b in self.split(opening + 1, close)
                 if b == a + 1 and self.tokens[a].kind in _IDS]
        slots = relation.projection_slots
        if not self.budget.take_fields(max(len(names), len(slots or ()))):
            return replace(relation, fields=(), projection_slots=None), min(close + 1, hi)
        if slots is None:
            if names:
                relation = replace(relation, fields=tuple(Field(name) for name in names))
        else:
            renamed = tuple(replace(slots[i], name=name) if i < len(slots) else Field(name)
                            for i, name in enumerate(names)) + slots[len(names):]
            relation = replace(relation, fields=tuple(f for f in renamed if f.name), projection_slots=renamed)
        return relation, min(close + 1, hi)

    def _unclosed_cte_end(self, pos: int, hi: int) -> int:
        """Stop an unclosed CTE body before a subsequent main query statement."""
        j = pos + 1
        seen_query = False
        started_from = self.dialect == "duckdb" and self.upper(j) == "FROM"
        while j < hi:
            tok = self.tokens[j]
            if tok.text in {"(", "["}:
                j = self._step(j, hi)
                continue
            word = self.upper(j)
            if j > pos + 1 and self.tokens[j - 1].text == "." and self.tokens[j - 1].end == tok.start:
                j += 1
                continue
            if word in {"SELECT", "VALUES", "TABLE"}:
                if not seen_query:
                    seen_query = True
                elif word == "SELECT" and (
                    _after_set_op(self.tokens, j, pos + 1, hi, self.dialect)
                    or (started_from and not any(self.upper(k) == "SELECT" for k in range(pos + 1, j)))
                ):
                    pass
                else:
                    return j
            elif seen_query and word in {"INSERT", "UPDATE", "DELETE", "MERGE"}:
                prev = self.upper(j - 1)
                if prev not in {"FOR", "KEY", "ON", "DO", "THEN", "AS"}:
                    return j
            j += 1
        return hi

    def query(self, lo: int, hi: int, ctes: tuple[Relation, ...] = (),
              outer: tuple[Relation, ...] = (), depth: int = 0, *, recursive_self: Relation | None = None) -> _Scope:
        start = self.tokens[lo].start if lo < hi else (self.tokens[lo - 1].end if lo else 0)
        end = self.tokens[hi].start if hi < len(self.tokens) else len(self.text)
        scope = _Scope(lo, hi, start, end, ctes=ctes)
        self.budget.tokens -= hi - lo
        if depth + self.depth >= _MAX_DEPTH or self.budget.tokens < 0:
            return scope
        consumed: set[int] = set()
        main = lo
        if main < hi and self.upper(main) == "WITH":
            def after(index: int, clause: str) -> None:
                scope.cte_steps.append((self.tokens[index].end, clause))

            after(main, "cte_first_name")
            main += 1
            recursive = self.upper(main) == "RECURSIVE"
            if recursive:
                after(main, "cte_name")
            main += int(recursive)
            declarations = []
            while main < hi:
                explicit = None
                recovered = self.tokens[main].text == "("
                if recovered:
                    # Recover an authored body-first CTE only when the closing
                    # delimiter, AS name and following declaration boundary agree.
                    # This is advisory completion, not a native SQL production.
                    pos = main
                    close = self.pairs.get(pos, hi)
                    name_at = close + 2
                    next_main = name_at + 1
                    if (self.upper(pos + 1) not in {"SELECT", "WITH", "VALUES", "TABLE"}
                            and not (self.dialect == "duckdb" and self.upper(pos + 1) == "FROM")):
                        break
                    if (name_at >= hi or self.upper(close + 1) != "AS"
                            or self.tokens[name_at].kind not in {"word", "quoted_identifier"}
                            or self.upper(name_at) in _STOP
                            or (self.tokens[name_at].kind == "quoted_identifier"
                                and not _closed_identifier(self.tokens[name_at].text))
                            or (next_main < hi and self.tokens[next_main].text != ","
                                and self.upper(next_main) not in {"SELECT", "INSERT", "UPDATE", "DELETE", "VALUES", "TABLE", "FROM"})):
                        break
                    name = self.tokens[name_at].text
                    after(close, "cte_name")
                else:
                    name, pos = self.identifier(main, hi)
                    if not name and self.dialect == "sqlite" and self.tokens[main].kind == "string":
                        # SQLite also accepts a single-quoted CTE name in a declaration.
                        raw = self.tokens[main].text
                        if len(raw) >= 2 and raw[0] == raw[-1] == "'":
                            name = '"' + raw[1:-1].replace("''", "'").replace('"', '""') + '"'
                            pos = main + 1
                    if not name:
                        break
                    after(pos - 1, "cte_as")
                    explicit = pos if pos < hi and self.tokens[pos].text == "(" else None
                    if explicit is not None:
                        after(explicit, "cte_name")
                        if self.pairs[explicit] < hi:
                            after(self.pairs[explicit], "cte_as")
                        pos = min(self.pairs.get(pos, hi) + 1, hi)
                    if self.upper(pos) != "AS":
                        break
                    after(pos, "cte_open")
                    pos += 1
                    if self.upper(pos) == "NOT":
                        after(pos, "cte_materialized")
                        pos += 1
                    if self.upper(pos) == "MATERIALIZED":
                        after(pos, "cte_paren")
                        pos += 1
                    if pos >= hi or self.tokens[pos].text != "(":
                        break
                    raw_close = self.pairs.get(pos, hi)
                    if raw_close < hi:
                        close = raw_close
                        next_main = close + 1
                    else:
                        close = self._unclosed_cte_end(pos, hi)
                        if close < hi:
                            self.unclosed_cte_stops[pos] = close
                        next_main = close
                declarations.append((name, explicit, pos, close, recovered))
                if close < hi and next_main > close:
                    after(next_main - 1, "cte_main")
                elif close < hi:
                    scope.cte_steps.append((self.tokens[close].start, "cte_main"))
                main = next_main
                if main < hi and self.tokens[main].text == ",":
                    after(main, "cte_name")
                    main += 1
                else:
                    break
            if self.dialect == "sqlite" or recursive and self.dialect == "postgres":
                # A later CTE shadows the catalog before its output is known.
                ctes += tuple(Relation(name, name) for name, _, _, _, recovered in declarations if not recovered)
            for name, explicit, pos, close, recovered in declarations:
                relation = Relation(name, name)
                if explicit is not None:
                    relation, _ = self.renamed(relation, explicit, hi)
                visible = tuple(r for r in ctes if _key(r.reference, self.dialect) != _key(name, self.dialect))
                self_visible = (recursive or self.dialect == "sqlite") and not recovered
                body_ctes = visible + (relation,) if self_visible else ctes
                child = self.query(pos + 1, close, body_ctes, outer, depth + 1,
                                   recursive_self=relation if self_visible and explicit is None else None)
                child.start = self.tokens[pos].end
                child.cte_steps.insert(0, (child.start, "cte_body"))
                scope.children.append(child)
                consumed.add(pos)
                if recovered:
                    # The draft names these outputs, but has no legal binding yet.
                    # Do not attach physical lineage or claim a complete projection.
                    outputs = (tuple(_indirect(f) for f in child.outputs)
                               if self.budget.take_fields(len(child.outputs)) else ())
                    relation = replace(relation, fields=outputs,
                                       doc="Incomplete CTE declaration; use name AS (...)")
                else:
                    relation = replace(relation, fields=child.outputs, projection_slots=child.projection_slots)
                    if explicit is not None:
                        relation, _ = self.renamed(relation, explicit, hi)
                ctes = visible + (relation,)
            scope.ctes = ctes
        # Set-operation branches are sibling scopes, never alias providers.
        sets = [i for i in self.top(main, hi) if self.upper(i) in {"UNION", "INTERSECT", "EXCEPT"}]
        if sets:
            begin = main
            for stop in sets + [hi]:
                child = self.query(begin, stop, ctes, outer, depth + 1)
                scope.children.append(child)
                if begin == main:
                    slots = child.projection_slots
                    fields = child.outputs if slots is None else slots
                    if self.budget.take_fields(len(fields)):
                        indirect = tuple(_indirect(f) for f in fields)
                        scope.projection_slots = None if slots is None else indirect
                        scope.outputs = tuple(f for f in indirect if f.name) if slots is not None else indirect
                    # Without an explicit column list, the seed SELECT names
                    # the fields visible to the recursive arm of UNION [ALL].
                    if recursive_self is not None:
                        ctes = tuple(replace(r, fields=scope.outputs, projection_slots=scope.projection_slots)
                                     if r is recursive_self else r for r in ctes)
                begin = stop + 1
                if self.upper(begin) in {"ALL", "DISTINCT"}:
                    begin += 1
                if self.dialect == "duckdb" and self.upper(begin) == "BY" and self.upper(begin + 1) == "NAME":
                    # Later branches can add columns absent from the first branch.
                    scope.projection_slots = None
                    begin += 2
            return scope
        local: list[Relation] = []
        join_group = 0
        incomplete_source = False
        predicate_only = False
        i, in_from, expect = main, False, False
        while i < hi:
            word = self.upper(i)
            is_update = word == "UPDATE" and i == main
            is_into = word == "INTO" and (
                self.upper(i - 1) in {"INSERT", "REPLACE", "MERGE"}
                or (self.upper(i - 3) == "INSERT" and self.upper(i - 2) == "OR")
            )
            if ((word in {"FROM", "JOIN"} and not (word == "FROM" and self.upper(i - 1) == "DISTINCT"))
                    or is_update or is_into):
                in_from, expect = True, True
                predicate_only = (self.dialect == "duckdb" and word == "JOIN" and self.upper(i - 1) in {"SEMI", "ANTI"}
                                  and bool(scope.sources) and scope.sources[-1].end <= i - 1)
                i += 1
                if is_update and self.dialect == "sqlite" and self.upper(i) == "OR":
                    i += 2
                continue
            if word in {"WHERE", "GROUP", "ORDER", "HAVING", "SET", "VALUES", "RETURNING", "LIMIT", "WINDOW", "QUALIFY"}:
                in_from, expect = False, False
            if in_from and self.tokens[i].text == ",":
                join_group += 1
                expect = True
                predicate_only = False
                i += 1
                continue
            if not expect:
                i = self._step(i, hi)
                continue
            lateral = word == "LATERAL" and self.dialect != "sqlite"
            if lateral or (word == "ONLY" and self.dialect == "postgres"):
                i += 1
                if i >= hi:
                    break
            source = i
            insert_target = self.upper(main) == "INSERT" and not local
            relation: Relation | None = None
            if self.tokens[i].text == "(":
                close = min(self.pairs.get(i, hi), hi)
                if self.upper(i + 1) in {"SELECT", "WITH", "VALUES"}:
                    correlate = lateral
                    if self.dialect == "duckdb" and self.upper(main) in {"SELECT", "FROM"}:
                        # DuckDB infers LATERAL, except across a join that cannot consume a left-side reference.
                        anchor = i - 2 if lateral else i - 1
                        modifier = anchor - 2 if self.upper(anchor - 1) == "OUTER" else anchor - 1
                        correlate = not predicate_only and (self.upper(anchor) != "JOIN" or
                                                            self.upper(modifier) not in {"RIGHT", "FULL"})
                    visible = _merge(tuple(local), outer, self.dialect) if correlate else ()
                    child = self.query(i + 1, close, ctes, visible, depth + 1)
                    child.start = self.tokens[i].end
                    scope.children.append(child)
                    consumed.add(i)
                    relation = Relation("", "", child.outputs, projection_slots=child.projection_slots)
                i = min(close + 1, hi)
            else:
                name, next_pos = self.identifier(i, hi)
                if not name:
                    incomplete_source = True
                    expect = False
                    i += 1
                    continue
                relation = self.relation(name, () if insert_target else ctes)
                i = next_pos
                if i < hi and self.tokens[i].text == "(" and not insert_target:
                    close = min(self.pairs.get(i, hi), hi)
                    relation = self.routine(name, i + 1, close, _merge(tuple(local), outer, self.dialect), depth)
                    i = min(close + 1, hi)
                if relation is None:
                    relation = Relation(name, name)
            if relation is None:
                incomplete_source = True
                expect = False
                continue
            body_end, alias = i, None
            explicit_as = self.upper(i) == "AS"
            if explicit_as:
                i += 1
            join_modifier = (self.dialect == "duckdb" and not explicit_as and
                             self.upper(i) in {"SEMI", "ANTI"} and self.upper(i + 1) == "JOIN")
            misspelled_clause = (
                not explicit_as and i > source and i + 1 < hi
                and ("\n" in self.text[self.tokens[i - 1].end:self.tokens[i].start]
                     or "\r" in self.text[self.tokens[i - 1].end:self.tokens[i].start])
                and "\n" not in self.text[self.tokens[i].end:self.tokens[i + 1].start]
                and "\r" not in self.text[self.tokens[i].end:self.tokens[i + 1].start]
                and self.tokens[i + 1].text not in {",", "(", ")", ";"}
                and self.upper(i + 1) not in _POST_RELATION_WORDS
            )
            if i < hi and not join_modifier and not misspelled_clause and (
                (self.tokens[i].kind in _IDS and self.upper(i) not in _ALIAS_STOP)
                or self.dialect == "sqlite" and self.tokens[i].kind == "string"
            ):
                alias = i
                reference = self.tokens[i].text
                relation = replace(relation, name=relation.name or reference, reference=reference)
                i += 1
                if i < hi and self.tokens[i].text == "(" and not insert_target:
                    relation, i = self.renamed(relation, i, hi)
            if insert_target and i < hi and self.tokens[i].text == "(":
                scope.insert_open = i
                i = min(self.pairs.get(i, hi) + 1, hi)
            if not predicate_only:
                local.append(relation)
            scope.sources.append(_Source(source, body_end, i, alias, relation, join_group, predicate_only))
            expect = False
        scope.relations = _merge(tuple(local), outer, self.dialect)
        top = list(self.top(main, hi))
        if self.dialect == "postgres" and self.upper(main) == "INSERT":
            scope.conflict = next((i for i in top if self.upper(i) == "ON" and self.upper(i + 1) == "CONFLICT"), None)
        select = next((i for i in top if self.upper(i) == "SELECT"), None)
        returning = next((i for i in top if self.upper(i) == "RETURNING"), None)
        projection = returning if returning is not None else select
        insert_select = self.upper(main) == "INSERT" and select is not None
        if insert_select and select is not None:
            stop = min(i for i in (returning, scope.conflict, hi) if i is not None)
            child = self.query(select, stop, ctes, (), depth + 1)
            scope.children.append(child)
            scope.relations = tuple(local[:1])
            scope.sources = scope.sources[:1]
            scope.outputs = child.outputs
            projection = returning
        if projection is not None:
            begin = projection + 1
            if self.upper(begin) in {"ALL", "DISTINCT"}:
                begin += 1
                if self.upper(begin) == "ON" and begin + 1 < hi and self.tokens[begin + 1].text == "(":
                    begin = self.pairs.get(begin + 1, hi) + 1
            stop = next((i for i in top if i > projection and self.upper(i) in {"FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "WINDOW", "QUALIFY", "INTO"}), hi)
            merged_star = (incomplete_source or expect or returning is not None and len(scope.sources) != 1
                           or any(self.upper(i) in {"USING", "NATURAL", "SEMI", "ANTI", "PIVOT", "UNPIVOT"}
                                  for i in top))
            scope.outputs, scope.projection_slots = self.projection(
                begin, stop, scope.relations, merged_star=merged_star, editable_stars=scope.editable_stars)
            scope.projection_span = (begin, stop)
        # Scalar/EXISTS subqueries correlate; ordinary expression parentheses do not make scopes.
        def children(a: int, b: int, level: int) -> None:
            if level >= _MAX_DEPTH:
                return
            for opening in self.top(a, b):
                if self.tokens[opening].text != "(" or opening in consumed:
                    continue
                close = min(self.pairs.get(opening, b), b)
                if self.upper(opening + 1) in {"SELECT", "WITH", "VALUES"}:
                    available = scope.relations
                    # ON subqueries cannot see relations introduced by later joins.
                    last_clause = self.clause(scope, self.tokens[opening].start)[0]
                    if last_clause in {"on", "using"}:
                        preceding = [s for s in scope.sources if s.start < opening]
                        if preceding:
                            rhs = preceding[-1]
                            available = _merge(_join_left(preceding[:-1], rhs.join_group) + (rhs.relation,),
                                               outer, self.dialect)
                    child = self.query(opening + 1, close, ctes, available, depth + 1)
                    child.start = self.tokens[opening].end
                    scope.children.append(child)
                else:
                    children(opening + 1, close, level + 1)
        children(main, select if insert_select and select is not None else hi, depth)
        if insert_select and returning is not None:
            children(returning, hi, depth)
        return scope

    def routine(self, name: str, lo: int, hi: int, relations: tuple[Relation, ...], depth: int) -> Relation:
        fn = self.schema.fn_by_name(name)
        if fn is not None and self.depth + depth + 1 < _MAX_DEPTH and self.budget.tokens > 0 and len(fn.body) <= _MAX_CHARS:
            arguments = self.split(lo, hi)
            bindings = {param.lower().lstrip("@"): value for param, span in zip(fn.params, arguments)
                        if (value := self.expression(*span, relations)) is not None}
            tokens = tuple(t for t in _scan(fn.body, self.dialect) if t.kind not in {"whitespace", "comment"})
            if len(tokens) <= _MAX_TOKENS:
                model = _Model(fn.body, tokens, self.schema, self.dialect, self.depth + depth + 1, bindings, self.budget)
                scope = model.query(0, len(tokens))
                return Relation(name, name, scope.outputs, doc=fn.doc, projection_slots=scope.projection_slots)
        native = next((r for r in self.schema.routines if _key(r.name, self.dialect) == _key(name, self.dialect) and r.columns), None)
        if native and self.budget.take_fields(len(native.columns)):
            fields = tuple(Field(c.name, c.type, doc=c.doc, values=c.values) for c in native.columns)
            return Relation(name, name, fields, doc=native.doc, projection_slots=fields)
        return Relation(name, name)

    def conditioned_join(self, scope: _Scope, anchor: int) -> bool:
        modifier = anchor - 1
        while modifier >= scope.lo and self.upper(modifier) in {"LEFT", "RIGHT", "FULL", "INNER", "OUTER"}:
            modifier -= 1
        return modifier < scope.lo or self.upper(modifier) not in {"CROSS", "NATURAL"}

    def source_slot(self, scope: _Scope, clause: str, tail: str, source: _Source,
                    last: int, current: Token | None, offset: int) -> tuple[str, bool]:
        """Distinguish replacing a relation/keyword prefix from appending after a source."""
        if current and current.end == offset and current.kind in _IDS and (
                current.kind != "quoted_identifier" or _closed_identifier(current.text)):
            # An accepted table edit lands immediately after its AS alias, with
            # no trailing space. Never replace that alias with the next keyword.
            if source.alias is not None and self.tokens[source.alias] == current:
                if (self.upper(source.alias - 1) == "AS" or not any(
                        phrase.startswith(current.text.upper()) for phrase in continuations_for(tail, self.dialect) or ())):
                    return tail, True
            elif (source.alias is None and self.tokens[source.body_end - 1] == current
                  and (source.relation.table or any(r.name == source.relation.name for r in scope.ctes))
                  and (source.body_end == scope.hi or self.tokens[source.body_end].text != ".")):
                return tail, True
        if last >= source.body_end:
            word = self.upper(last)
            if word == "AS":
                return "alias_name", False
            if word in {"LEFT", "RIGHT", "FULL"}:
                return "outer_join_modifier", False
            if word in {"INNER", "OUTER", "CROSS", "NATURAL"}:
                return "join_modifier", False
        return (tail if last in {source.body_end - 1, source.end - 1} else clause), False

    def expression_slot(self, clause: str, anchor: int, last: int) -> str:
        """Only a committed operand can introduce a following clause (not '=' or 'AND')."""
        if clause in {"order", "group"} and last == anchor:
            return "by_keyword"
        if clause == "using" and self.pairs.get(anchor + 1) == last:
            return "after_from"
        if clause not in {"select", "on", "where", "having", "group", "order"} or last <= anchor:
            return clause
        word = self.upper(last)
        if clause == "select" and word == "AS":
            return "alias_name"
        if clause == "order":
            if word in {"ASC", "DESC"}:
                return "after_direction"
            if word == "NULLS":
                return "nulls_order"
        if clause == "on" and word in {"LEFT", "RIGHT", "FULL", "INNER", "OUTER", "CROSS", "NATURAL"}:
            return "outer_join_modifier" if word in {"LEFT", "RIGHT", "FULL"} else "join_modifier"
        previous = self.tokens[last]
        star = clause == "select" and previous.text == "*" and (
            last == anchor + 1 or self.tokens[last - 1].text in {",", "."} or self.upper(last - 1) in {"ALL", "DISTINCT"})
        operand = (previous.kind in {"number", "string", "dollar_string", "quoted_identifier", "parameter"}
                   or previous.text == ")" or clause == "select" and previous.text == "]"
                   or word in {"END", "NULL", "TRUE", "FALSE"}
                   or word and (word not in keywords_for(self.dialect)
                                or clause == "select" and self.tokens[last - 1].text in {"::", ":"}))
        if star or operand:
            case_depth = 0
            between = False
            for i in self.top(anchor + 1, last + 1):
                part = self.upper(i)
                if part == "CASE":
                    case_depth += 1
                elif part == "END" and case_depth:
                    case_depth -= 1
                elif not case_depth and part in {"BETWEEN", "AND", "OR"}:
                    between = part == "BETWEEN"
            if case_depth:
                return clause
            if between and clause in {"on", "where", "having"}:
                return "between_bounds"
            return "after_" + clause
        return clause

    def clause(self, scope: _Scope, offset: int) -> tuple[str, int]:
        boundary, clause = next((step for step in reversed(scope.cte_steps) if step[0] <= offset),
                                (scope.start, "statement"))
        anchor = scope.lo
        names = {"SELECT": "select", "FROM": "from", "JOIN": "join", "ON": "on", "USING": "using",
                 "WHERE": "where", "GROUP": "group", "ORDER": "order", "HAVING": "having", "SET": "update_set",
                 "INSERT": "insert", "UPDATE": "update", "DELETE": "delete", "INTO": "insert",
                 "VALUES": "values", "RETURNING": "returning", "LIMIT": "limit", "WINDOW": "window", "QUALIFY": "where"}
        if self.dialect in {"postgres", "duckdb"}:
            names["CALL"] = "call"
        for i in self.top(scope.lo, scope.hi):
            if self.tokens[i].end > offset:
                break
            if self.tokens[i].start < boundary:
                continue
            word = self.upper(i)
            if word in names and not (word in {"ON", "FROM"} and self.upper(i - 1) == "DISTINCT"):
                clause, anchor = ("table" if word == "FROM" and clause == "delete" else names[word]), i
            elif word == "TABLE" and any(self.upper(at) in {"CREATE", "ALTER", "DROP", "TRUNCATE"}
                                         for at in range(scope.lo, i)):
                clause, anchor = "table", i
        if scope.insert_open is not None:
            opening = scope.insert_open
            close = self.pairs.get(opening, scope.hi)
            end = self.tokens[close].start if close < len(self.tokens) else len(self.text)
            if self.tokens[opening].end <= offset <= end:
                return "insert_columns", opening
        return clause, anchor


def _catalog_slot(model: _Model, scope: _Scope, previous: int) -> str:
    """Recognize a PostgreSQL object-name slot, not arbitrary expression words."""
    if previous >= scope.lo and model.upper(previous) == "COLLATE":
        return "catalog_collation"
    command, kind = model.upper(scope.lo), model.upper(scope.lo + 1)
    if (command not in {"ALTER", "DROP", "REINDEX"}
            or (command == "REINDEX" and kind != "INDEX")
            or kind not in {"INDEX", "COLLATION", "TYPE", "DOMAIN", "SEQUENCE", "EXTENSION"}):
        return ""
    pos = scope.lo + 2
    if kind == "INDEX" and command in {"DROP", "REINDEX"} and model.upper(pos) == "CONCURRENTLY":
        pos += 1
    if model.upper(pos) == "IF" and model.upper(pos + 1) == "EXISTS":
        pos += 2
    return "catalog_" + kind.lower() if previous + 1 == pos else ""


def _active(scope: _Scope, offset: int) -> _Scope:
    for child in scope.children:
        if child.start <= offset <= child.end:
            return _active(child, offset)
    return scope


def _closed_identifier(text: str) -> bool:
    close = "]" if text[0] == "[" else text[0]
    i = 1
    while i < len(text):
        if text[i] != close:
            i += 1
        elif close != "]" and i + 1 < len(text) and text[i + 1] == close:
            i += 2
        else:
            return True
    return False


def _recover_identifier(document: str, offset: int, scanned: tuple[Token, ...],
                        current: Token, dialect: str) -> tuple[tuple[Token, ...], Token]:
    """Separate an unfinished identifier from a recognizable same-line clause.

    Recovery is caret-local and only applies when no closing delimiter exists.
    Complete identifiers (including spaces, keywords and newlines) are never
    reinterpreted. The replacement keeps the stale identifier tail but excludes
    the suffix's whitespace; all returned offsets still address the original SQL.
    """
    if current.kind != "quoted_identifier" or _closed_identifier(current.text):
        return scanned, current
    suffix = re.search(r"[ \t]+(?=(?:FROM|JOIN|WHERE|HAVING|LIMIT|RETURNING|UNION|INTERSECT|EXCEPT)\b|(?:GROUP|ORDER)[ \t]+BY\b)",
                       document[offset:current.end], re.IGNORECASE)
    if suffix is None:
        return scanned, current
    boundary = offset + suffix.start()
    identifier = document[current.start:boundary]
    if "\n" in identifier or "\r" in identifier:
        return scanned, current
    tail = _scan(document[boundary:], dialect)
    significant = [t for t in tail if t.kind not in {"whitespace", "comment"}]
    if len(significant) < 2:
        return scanned, current
    if significant[0].text.upper() in {"FROM", "JOIN"} and significant[1].kind not in _IDS and significant[1].text != "(":
        return scanned, current
    recovered = Token("quoted_identifier", identifier, current.start, boundary)
    prefix = tuple(t for t in scanned if t.start < current.start)
    shifted = tuple(Token(t.kind, t.text, t.start + boundary, t.end + boundary) for t in tail)
    return prefix + (recovered,) + shifted, recovered


def analyze(document: str, offset: int, schema: SchemaContext, *, dialect: str = "postgres",
            parameters: tuple[str, ...] = (), infer_join_keys: bool = False) -> Context:
    """Return completion facts from the caret's statement and legal query scope.

    All offsets refer to the original document. Identifier and literal replacement
    spans include their delimiters; token/value_prefix contain only decoded text
    before the caret. Oversized input is deliberately blocked, not partially parsed.
    """
    offset = max(0, min(offset, len(document)))
    dialect = "sqlite" if dialect.lower() in {"sqlite", "d1"} else dialect.lower()
    if len(document) > _MAX_CHARS:
        return Context(offset, offset, blocked=True)
    scanned = _scan(document, dialect)
    if len(scanned) > _MAX_TOKENS:
        return Context(offset, offset, blocked=True)
    current = next((t for t in scanned if t.start < offset <= t.end and (
        t.kind in _IDS or t.kind in {"number", "string", "dollar_string", "comment"} or t.text == "*")), None)
    if current is None:
        current = next((t for t in scanned if t.start == offset and (
            t.kind in _IDS or t.kind in {"number", "string"} or t.text == "*")), None)
    if (current is not None and current.start == offset and current.kind == "word"
            and current.text.upper() in _STOP):
        current = None  # A following clause belongs to the suffix, not the replacement.
    if current is not None:
        scanned, current = _recover_identifier(document, offset, scanned, current, dialect)
        if len(scanned) > _MAX_TOKENS:
            return Context(offset, offset, blocked=True)
    start, end, token, quote = offset, offset, "", ""
    literal, blocked = False, False
    if current is not None:
        start, end = current.start, current.end
        token = document[start:offset]
        if current.kind == "quoted_identifier":
            quote = current.text[0]
            close = "]" if quote == "[" else quote
            token = token[1:]
            if offset == current.end and _closed_identifier(current.text):
                token = token[:-1]
            token = token.replace(close * 2, close)
        elif current.kind == "string":
            literal, quote = True, "'"
            token = token[2:] if current.text[:2].lower() == "e'" else token[1:]
            if offset == current.end and current.text.endswith("'") and len(current.text) > 1:
                token = token[:-1]
            token = token.replace("''", "'")
            blocked = True
        elif current.kind in {"comment", "dollar_string"}:
            blocked = True
    all_tokens = tuple(t for t in scanned if t.kind not in {"whitespace", "comment"})
    seg_lo, seg_hi, seg_start, seg_end = 0, len(all_tokens), 0, len(document)
    for i, item in enumerate(all_tokens):
        if item.text == ";":
            if item.end <= offset:
                seg_lo, seg_start = i + 1, item.end
            elif item.start >= offset:
                seg_hi, seg_end = i, item.start
                break
    pieces = split_tolerant_statements(document, all_tokens, seg_lo, seg_hi, dialect=dialect)
    if len(pieces) > 1:
        chosen_lo, chosen_hi = pieces[-1]
        statement_start, statement_end = all_tokens[chosen_lo].start, seg_end
        for idx, (p_lo, p_hi) in enumerate(pieces):
            p_start = seg_start if idx == 0 else all_tokens[p_lo].start
            p_end = seg_end if idx + 1 == len(pieces) else all_tokens[pieces[idx + 1][0]].start
            if p_start <= offset < p_end or (idx + 1 == len(pieces) and offset == p_end):
                chosen_lo, chosen_hi = p_lo, p_hi
                statement_start, statement_end = p_start, p_end
                break
        tokens = all_tokens[chosen_lo:chosen_hi]
    else:
        tokens = all_tokens[seg_lo:seg_hi]
        statement_start, statement_end = seg_start, seg_end
    lo, hi = 0, len(tokens)
    model = _Model(document, tokens, schema, dialect)
    root = model.query(lo, hi)
    root.start, root.end = statement_start, statement_end
    scope = _active(root, offset)
    clause, anchor = model.clause(scope, start)
    if (clause == "statement" and scope is root and scope.relations
            and (any(tokens[i].end <= start and tokens[i].text == "." for i in range(scope.lo, scope.hi))
                 or (scope.lo < scope.hi and tokens[scope.lo].end <= start))
            and any(model.upper(i) == "FROM" and tokens[i].start >= start for i in model.top(scope.lo, scope.hi))):
        clause = "select"
    if (literal and current is not None and dialect == "sqlite" and clause in {"from", "join"} and current.end == offset
            and _closed_identifier(current.text) and any(s.alias is not None and tokens[s.alias] == current for s in scope.sources)):
        # SQLite accepts a quoted string in a table-alias slot. This is not a value edit.
        start = end = offset
        token = quote = ""
        literal = blocked = False
        current = None
    from_keyword = (current is not None and current.kind == "word" and current.text.upper() == "FROM"
                    and model.clause(scope, current.end)[0] in {"from", "table"})
    from_committed = from_keyword and current is not None and current.end == offset
    if from_keyword and not from_committed:
        blocked = True  # The existing complete clause is not a partial keyword.
    if from_committed:
        clause, anchor = model.clause(scope, offset)
        start = end = offset
        token = quote = ""
        current = None
        # An existing relation is not an empty relation-name slot.
        if anchor + 1 < scope.hi:
            blocked = True
    if (clause in {"cte_first_name", "cte_name"} and current and current.end == offset
            and current.kind in {"word", "quoted_identifier"} and (not quote or _closed_identifier(current.text))
            and not (clause == "cte_first_name" and "RECURSIVE".startswith(token.upper()))
            and model.clause(scope, offset)[0] == "cte_as"):
        # AS ( is an insertion after the chosen name, not a replacement for it.
        clause, start, end, token, quote = "cte_as", offset, offset, "", ""
    before = [i for i in range(scope.lo, scope.hi) if tokens[i].end <= start]
    if clause == "update_set":
        assignment = anchor + 1
        for i in model.top(anchor + 1, scope.hi):
            if tokens[i].end > start:
                break
            if tokens[i].text == ",":
                assignment = i + 1
        if any(tokens[i].text == "=" for i in model.top(assignment, scope.hi) if tokens[i].end <= start):
            clause = "set_expression"
    qualifier = ""
    qualifier_start = start
    previous = before[-1] if before else scope.lo - 1
    if before and tokens[before[-1]].text == ".":
        stop, at = before[-1], before[-1] - 1
        while at >= scope.lo and tokens[at].kind in _IDS:
            if at - 1 >= scope.lo and tokens[at - 1].text == ".":
                at -= 2
            else:
                break
        if at >= scope.lo:
            qualifier = document[tokens[at].start:tokens[stop].start]
            qualifier_start = tokens[at].start
            previous = at - 1
    relations = scope.relations
    if clause in {"insert_columns", "update_set"}:
        relations = tuple(r for r in relations if not r.outer)[:1]
    join_target, join_left = None, ()
    source_tail = "after_from"
    join_condition_started = False
    visible_sources = [s for s in scope.sources if tokens[s.start].start < offset]
    if clause in {"on", "using"} and visible_sources:
        join_target = visible_sources[-1].relation
        join_left = _join_left(visible_sources[:-1], visible_sources[-1].join_group)
        relations = _merge(join_left + (join_target,), tuple(r for r in relations if r.outer), dialect)
        join_condition_started = (clause == "on" and anchor + 1 < scope.hi
                                  and tokens[anchor + 1].start < qualifier_start)
    elif clause == "join" and model.conditioned_join(scope, anchor):
        source_tail = "after_join"
        preceding = [s for s in visible_sources if s.start < anchor]
        join_left = _join_left(preceding, preceding[-1].join_group) if preceding else ()
    # The innermost open call supplies the active argument, not commas in children.
    call = None
    containing = [i for i in range(scope.lo, scope.hi) if tokens[i].text == "(" and tokens[i].end <= offset
                  and model._paren_open_at(i, scope.hi, offset)]
    if any(model.upper(i - 1) == "OVER" for i in containing):
        clause = "window"
    for opening in reversed(containing):
        if opening and tokens[opening - 1].kind in _IDS:
            word = model.upper(opening - 1)
            if word in {"OVER", "FILTER", "WITHIN"}:
                if word == "OVER":
                    clause = "window"
                continue
            if word in _STOP or word in {"IN", "EXISTS", "NOT"} or opening == scope.insert_open:
                continue
            begin = opening - 1
            while begin >= scope.lo + 2 and tokens[begin - 1].text == "." and tokens[begin - 2].kind in _IDS:
                begin -= 2
            name = document[tokens[begin].start:tokens[opening - 1].end]
            argument = sum(tokens[i].text == "," and tokens[i].start < offset
                           for i in model.top(opening + 1, min(model.pairs.get(opening, scope.hi), scope.hi)))
            separator = {"CAST": "AS", "EXTRACT": "FROM"}.get(word)
            if separator and any(model.upper(i) == separator and tokens[i].end <= offset
                                 for i in model.top(opening + 1, min(model.pairs.get(opening, scope.hi), scope.hi))):
                argument = 1
                if word == "CAST":
                    clause = "type"
            call = Call(name, argument, tokens[begin].start)
            fn = schema.fn_by_name(name)
            kinds = parameter_types(fn) if fn is not None else ()
            if argument < len(kinds) and kinds[argument] == "identifier":
                # Identifier arguments refer to supplied input relations, not the
                # call's output columns or unrelated surrounding FROM sources.
                inputs = []
                close = min(model.pairs.get(opening, scope.hi), scope.hi)
                for kind, (a, b) in zip(kinds[:argument], model.split(opening + 1, close)):
                    if kind != "relation":
                        continue
                    source, after = model.identifier(a, b)
                    if source and after == b:
                        relation = model.relation(source, scope.ctes)
                        if relation is not None:
                            inputs.append(relation)
                relations, clause = tuple(inputs), "identifier"
            break
    # A cast type follows :: even when the type token is only partly typed.
    if previous >= scope.lo and (tokens[previous].text == "::" or (
        previous > scope.lo and tokens[previous].text == tokens[previous - 1].text == ":")):
        clause = "type"
    projection_unbound = (
        clause == "select" and not containing and not blocked and scope.projection_span is not None
        and not relations and not scope.sources
        and not any(model.upper(i) in {"FROM", "INTO"} for i in model.top(scope.lo, scope.hi))
    )
    projection_source_start = None
    if projection_unbound and scope.projection_span is not None:
        begin, finish = scope.projection_span
        if (not qualifier and ((current is None and begin == finish)
                or (current is not None and current.kind in {"word", "quoted_identifier"}
                    and finish == begin + 1 and tokens[begin] == current))):
            projection_source_start = start
        elif (qualifier and finish == begin + 2 + int(current is not None)
                and tokens[begin].start == qualifier_start and tokens[begin + 1].text == "."
                and (current is None or (tokens[finish - 1] == current
                    and (current.kind in {"word", "quoted_identifier"} or current.text == "*")))
                and any(_key(r.reference, dialect) == _key(qualifier, dialect) for r in scope.ctes)
                and not any(t.kind == "comment" and qualifier_start <= t.start < end for t in scanned)):
            # Replace the full CTE reference when a generated alias changes it.
            projection_source_start = qualifier_start

    if not containing and not blocked:
        last = before[-1] if before else scope.lo - 1
        if clause in {"from", "join"} and visible_sources and visible_sources[-1].start > anchor:
            source = visible_sources[-1]
            clause, append = model.source_slot(scope, clause, source_tail, source, last, current, offset)
            if (infer_join_keys and source_tail == "after_join" and current is not None
                    and current.end == offset and source.alias is not None and current == tokens[source.alias]
                    and (current.kind == "word" or _closed_identifier(current.text))):
                # A bare dbt alias such as `o` can also prefix ON. Keep the
                # authored identifier when offering a predicate immediately after it.
                clause, append = source_tail, True
            if append:
                start = end = offset
                token = qualifier = quote = ""
            if clause == "after_join":
                join_target = source.relation
                if source.alias is not None and tokens[source.alias].end > start:
                    join_target = replace(join_target, reference=join_target.name)
        elif clause == "select" and token == "*" and scope.projection_span is not None:
            begin, finish = scope.projection_span
            # A final wildcard without a source is a completed projection, not
            # a column-name prefix. Keep the star span when an existing FROM
            # makes expansion possible (even if its schema is still unknown).
            if (begin < finish and tokens[finish - 1] == current and not scope.sources
                    and projection_source_start is None
                    and (finish == scope.hi or model.upper(finish) not in {"FROM", "INTO"})
                    and model.split(begin, finish)[-1][0] == previous + 1):
                clause, start, end, token, qualifier = "after_select", offset, offset, "", ""
        elif clause == "select":
            # Classify before the whole identifier, including its qualifier. A
            # partial `m.col` after an operand is not a new projection slot.
            if scope.projection_span and previous >= scope.projection_span[0]:
                clause = model.expression_slot(clause, anchor, previous)
            following = last + 1 + int(current is not None)
            if clause == "after_select":
                # Clauses may continue an unfinished query, but not split an
                # authored projection, alias, operator or following clause.
                blocked = following < scope.hi or current is not None and offset < current.end
            elif (clause == "select" and current is not None and current.end == offset
                  and following < scope.hi and tokens[following].text not in {".", "("}
                  and (not quote or _closed_identifier(current.text))):
                # An exact bound field at its right edge is complete. Mid-token
                # edits, partial names and ambiguous unqualified fields are not.
                blocked = (current.kind == "number" or model.upper(last + 1) in {"END", "NULL", "TRUE", "FALSE"}
                           or model.resolve(previous + 1, following, relations) is not None)
        elif (clause == "type" and scope.projection_span and current is not None and offset == current.end
              and scope.projection_span[0] <= previous < scope.projection_span[1] and last + 2 < scope.hi
              and any(t.casefold() == token.casefold() for t in types_for(dialect))):
            blocked = True  # Finished postfix cast before the rest of the projection or query.
        elif not qualifier and not quote and token != "*":
            clause = model.expression_slot(clause, anchor, last)
    # A complete field is the left operand of a comparison only when no
    # comparison or arithmetic has already been written in its predicate.
    predicate_field = None
    join_equality = None
    raw_clause = model.clause(scope, start)[0]
    if raw_clause in {"on", "where", "having"} and not containing and not blocked:
        field_stop = next((i for i in range(anchor + 1, scope.hi) if tokens[i].end > offset), scope.hi)
        begin = anchor + 1
        for i in model.top(begin, field_stop):
            if model.upper(i) in {"AND", "OR", "NOT"}:
                begin = i + 1
        suffix = tokens[field_stop] if field_stop < scope.hi else None
        if (begin < field_stop and tokens[field_stop - 1].end <= offset
                and (current is None or current.end == offset)
                and (suffix is None or suffix.start >= offset and (
                    suffix.text in {",", ")", ";"} or model.upper(field_stop) in _STOP))):
            predicate_field = model.resolve(begin, field_stop, relations)
            if infer_join_keys and raw_clause == "on" and join_target is not None and predicate_field is None:
                _, equal = model.identifier(begin, field_stop)
                if equal > begin and equal < field_stop and tokens[equal].text == "=":
                    left = model.resolve(begin, equal, relations)
                    right = model.resolve(equal + 1, field_stop, relations)
                    # Never offer a cast for part of an arithmetic expression.
                    if left and (right or equal + 1 == field_stop or previous == equal):
                        join_equality = (left, right, tokens[field_stop - 1].end)
            if predicate_field is None and raw_clause == "having":
                name, opening = model.identifier(begin, field_stop)
                if name and opening < field_stop and model.pairs.get(opening) == field_stop - 1:
                    predicate_field = model.expression(begin, field_stop, relations)
            if predicate_field is not None:
                clause, start, end, token, qualifier, quote = "predicate_operator", offset, offset, "", "", ""
    conflict_table = None
    if dialect == "postgres" and not blocked:
        if slot := _catalog_slot(model, scope, previous):
            clause = slot
        if scope.conflict is not None and scope.sources and not qualifier:
            if previous == scope.conflict + 1 and start == end:
                clause, conflict_table = "conflict_target", scope.sources[0].relation.table
            elif previous == scope.conflict + 2 and tokens[previous].text == "(":
                clause, conflict_table = "conflict_keys", scope.sources[0].relation.table
    value_field = None
    value_operator = ""
    rhs = before[-1] if before else -1
    # Include a unary sign in the replaceable literal, never leave `-` in
    # front of a newly selected positive value. Recognize a just-typed sign too.
    sign_start = None
    if rhs >= scope.lo and tokens[rhs].end == start and (current is None or current.kind == "number"):
        op = tokens[rhs].text
        if op in {"-", "+"}:
            sign_start, rhs = tokens[rhs].start, rhs - 1
        elif op[-1:] in {"-", "+"} and op[:-1] in _COMPARISONS:
            sign_start = tokens[rhs].end - 1  # The lexer groups the operator in `id=-1`.
    # IN lists retain their field across commas; nested calls retain their own context.
    in_open = next((i for i in reversed(containing) if model.upper(i - 1) == "IN"), None)
    if (in_open is not None and containing[-1] == in_open
            and (rhs == in_open or (rhs >= 0 and tokens[rhs].text == ","))):
        rhs = in_open - 1
    array_open = next((i for i in reversed(range(scope.lo, scope.hi))
                       if tokens[i].text == "[" and tokens[i].end <= offset
                       and (model.pairs.get(i, scope.hi) >= len(tokens)
                            or tokens[model.pairs[i]].start >= offset)), None)
    if (array_open is not None and call is None and rhs >= 0 and (rhs == array_open or tokens[rhs].text == ",")
            and (dialect == "duckdb" or dialect == "postgres" and model.upper(array_open - 1) == "ARRAY")):
        rhs = array_open - (2 if model.upper(array_open - 1) == "ARRAY" else 1)
    if rhs >= scope.lo and model.upper(rhs) == "NOT" and model.upper(rhs - 1) == "IS":
        rhs -= 1
    field_end = None
    operator = model.upper(rhs) or (tokens[rhs].text if rhs >= scope.lo else "")
    if sign_start is not None and rhs >= scope.lo and sign_start < tokens[rhs].end:
        operator = operator[:-1]
    if rhs >= scope.lo and model.upper(rhs) == "FROM" and model.upper(rhs - 1) == "DISTINCT":
        field_end = rhs - 2
        if model.upper(field_end) == "NOT":
            field_end -= 1
        if model.upper(field_end) != "IS":
            field_end = None
    elif rhs >= scope.lo and model.upper(rhs) == "AND":
        # Only the second bound of BETWEEN, not an unrelated boolean AND.
        for i in reversed(before[:-1]):
            if model.upper(i) == "BETWEEN":
                field_end = i
                break
            if model.upper(i) in {"AND", "OR", "WHERE", "ON", "HAVING"}:
                break
    elif rhs >= scope.lo and (operator in _COMPARISONS or operator in {"LIKE", "ILIKE", "IN", "IS", "BETWEEN"}
                              or array_open is not None and operator in {"@>", "<@", "&&"}):
        field_end = rhs
    if field_end is not None:
        value_operator = operator
        if in_open is not None and rhs == in_open - 1:
            value_operator = "IN_LIST"
        elif array_open is not None and rhs == array_open - (2 if model.upper(array_open - 1) == "ARRAY" else 1):
            value_operator = "ARRAY_ELEMENT"
        if model.upper(field_end - 1) == "NOT":
            field_end -= 1
        field_start = field_end - 1
        while field_start >= scope.lo + 2 and tokens[field_start - 1].text == "." and tokens[field_start - 2].kind in _IDS:
            field_start -= 2
        # An expression ending in a column is not that physical column's
        # value (e.g. `price * quantity = ...`). Preserve ordinary predicates
        # in grouped boolean expressions and CASE WHEN clauses.
        direct_left = (raw_clause != "where" or model.upper(field_start - 1) in {
            "WHERE", "QUALIFY", "WHEN", "AND", "OR", "NOT"} or
            field_start > scope.lo and tokens[field_start - 1].text == "(")
        if field_start >= scope.lo and direct_left:
            value_field = model.resolve(field_start, field_end, relations)
            if value_field is not None and sign_start is not None:
                start = sign_start
                token = document[start:offset]
    if literal and value_field is not None:
        blocked = False
    used: list[str] = []
    if clause in {"insert_columns", "update_set", "using"}:
        begin = anchor + 1
        finish = next((i for i in model.top(begin, scope.hi) if model.upper(i) in {"WHERE", "RETURNING", "VALUES", "FROM"}), scope.hi)
        if clause in {"insert_columns", "using"}:
            if clause == "using" and begin < scope.hi and tokens[begin].text == "(":
                begin += 1
            finish = min(finish, model.pairs.get(anchor if clause == "insert_columns" else anchor + 1, finish))
        for a, b in model.split(begin, finish):
            if a < b and tokens[a].kind in _IDS and not (tokens[a].start <= offset <= tokens[a].end):
                used.append(_name(tokens[a]))
    projected: list[Field] = []
    if clause == "select" and not containing and not blocked and scope.projection_span is not None:
        for a, b, _ in model.projection_parts(*scope.projection_span):
            if a >= b or tokens[a].start <= start < tokens[b - 1].end:
                continue
            if field := model.resolve(a, b, relations):
                projected.append(field)
            if projection_unbound:
                name, after = model.identifier(a, b)
                if name and after == b:
                    used.append(_key(name, dialect)[-1])
    if clause != "select" or blocked:
        projection_unbound, projection_source_start = False, None
    identifiers = tuple(dict.fromkeys([r.reference for r in relations] + [r.reference for r in scope.ctes] + list(parameters)))
    group_expressions, group_outputs, group_prefix, group_slot = (), None, "", False
    missing_group_by = False
    has_group_by = any(model.upper(i) == "GROUP" for i in model.top(scope.lo, scope.hi))
    if clause in {"group", "by_keyword"} and model.upper(anchor) == "GROUP":
        group_expressions, group_outputs, group_prefix, group_slot, _, _ = model.grouping(
            scope, start, end, "group" if clause == "by_keyword" else clause, anchor)
    elif not has_group_by and (
            clause in {"after_from", "after_on", "after_where"}
            or (clause == "predicate_operator" and raw_clause == "where" and predicate_field is not None
                and "bool" in predicate_field.type.casefold())):
        exprs, outs, gprefix, gslot, has_aggregate, has_non_agg = model.grouping(
            scope, start, end, clause, anchor)
        missing_group_by = has_aggregate and has_non_agg
        wants_group = (not token and missing_group_by) or (bool(token) and "group by".startswith(token.lower()))
        if wants_group:
            group_expressions, group_outputs, group_prefix, group_slot = exprs, outs, gprefix, gslot
    statement_relation_start = None
    if clause == "statement" and scope is root:
        relation_start = qualifier_start
        if not any(tokens[i].start < relation_start for i in range(lo, hi)):
            statement_relation_start = relation_start
    at_select_start = (clause == "select" and not containing and array_open is None and previous == anchor)
    return Context(start, end, token, qualifier, quote, clause, blocked, relations, scope.ctes, scope.outputs,
                   join_target, join_left, call, value_field, token if value_field else "", literal,
                   tuple(used), statement_start, statement_end, identifiers,
                   group_outputs, group_expressions, group_prefix, group_slot, statement_relation_start, conflict_table,
                   tuple(projected), predicate_field, value_operator,
                   projection_unbound, projection_source_start, join_equality, start in scope.editable_stars,
                   projection_after_comma=(clause == "select" and not containing and array_open is None
                                           and previous > anchor and tokens[previous].text == ","),
                   join_condition_started=join_condition_started,
                   at_select_start=at_select_start,
                   missing_group_by=missing_group_by)
