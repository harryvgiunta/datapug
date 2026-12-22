"""Prove an authored JOIN operand against native scope, then build offline relation edits."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import lru_cache

from datapug.completion.catalog import keywords_for
from datapug.completion.context import _MAX_TOKENS, _Model, _active, _scan
from datapug.completion.engine import _Offers, _alias, _following, _following_alias, _identifier
from datapug.completion.index import completion_table, parts, table_index
from datapug.completion.matching import name_match
from datapug.completion.models import DEFAULT_COMPLETION_STYLE, Completion, CompletionStyle, Context, Suggestion
from datapug_dbt.dbt_index import DbtIndex, _REF_KINDS
from datapug.sql import SchemaContext


# Only a cheap gate. Never use a textual match to classify the slot or construct the edit.
JOIN_HINT = re.compile(r"\bjoin(?:\s+[\w$]*)?\Z", re.I)
_MODIFIERS = {(), ('INNER',), ('CROSS',), ('NATURAL',), ('NATURAL', 'INNER')}
_MODIFIERS.update((natural + (side,) + outer) for natural in ((), ('NATURAL',))
                  for side in ('LEFT', 'RIGHT', 'FULL') for outer in ((), ('OUTER',)))
_MODIFIER_WORDS = {word for modifier in _MODIFIERS for word in modifier}
_BOUNDARY = re.compile(r"(?:ON|USING|WHERE|JOIN|INNER|LEFT|RIGHT|FULL|CROSS|NATURAL|GROUP|ORDER|HAVING|LIMIT|OFFSET|"
                       r"FETCH|UNION|INTERSECT|EXCEPT|WINDOW|QUALIFY)\b|[,;)]", re.I)


def quote_literal(name: str, quote: str = "'") -> str:
    return quote + name.replace("\\", "\\\\").replace(quote, "\\" + quote) + quote


def alias_end(document: str, end: int, dialect: str) -> int:
    """A PostgreSQL/DuckDB alias may include a list of renamed columns."""
    suffix = _following(document, end)
    if dialect not in {"postgres", "duckdb"} or not suffix.startswith("("):
        return end
    want_name = True
    for token in _scan(suffix[1:], dialect):
        if token.kind in {"whitespace", "comment"}:
            continue
        if not want_name and token.text == ")":
            return len(document) - len(suffix) + 1 + token.end
        if not (token.kind in {"word", "quoted_identifier"} if want_name else token.text == ","):
            break
        want_name = not want_name
    return end


@dataclass(frozen=True)
class JoinSlot:
    context: Context
    join_end: int
    alias_end: int
    has_alias: bool
    has_as: bool


def join_slot(text: str, document: str, offset: int, dialect: str, schema: SchemaContext) -> JoinSlot | None:
    scanned = _scan(text, dialect)
    if len(scanned) > _MAX_TOKENS or any(t.start < offset <= t.end and t.kind in {
            'string', 'dollar_string', 'quoted_identifier', 'comment'} for t in scanned):
        return None
    tokens = tuple(t for t in scanned if t.kind not in {'whitespace', 'comment'})
    at = next((i for i, t in enumerate(tokens) if t.end >= offset), len(tokens))
    if at == len(tokens) or tokens[at].start >= offset:
        at -= 1
    if at < 0 or tokens[at].kind != 'word':
        return None
    word = tokens[at]
    start = end = offset
    if word.text.upper() != 'JOIN':
        if not word.start < offset <= word.end or word.text.upper() in keywords_for(dialect):
            return None
        start, end = word.start, word.end
        at -= 1
    if at < 1 or tokens[at].kind != 'word' or tokens[at].text.upper() != 'JOIN' or tokens[at].end > start:
        return None
    # Offsets inside a template shadow or on the far side of an emitting expression aren't authored slots.
    if text[tokens[at].start:end] != document[tokens[at].start:end]:
        return None
    lo = next((i + 1 for i in range(at - 1, -1, -1) if tokens[i].text == ';'), 0)
    hi = next((i for i in range(at + 1, len(tokens)) if tokens[i].text == ';'), len(tokens))
    model = _Model(text, tokens, SchemaContext(), dialect)
    scope = _active(model.query(lo, hi), tokens[at].start)
    if scope.projection_span is None or at not in model.top(scope.lo, scope.hi):
        return None
    first = at
    while first > scope.lo and model.upper(first - 1) in _MODIFIER_WORDS:
        first -= 1
    if tuple(model.upper(i) for i in range(first, at)) not in _MODIFIERS:
        return None
    prior = next((s for s in reversed(scope.sources) if s.start < first), None)
    clause, anchor = model.clause(scope, tokens[first].start)
    if prior is None or clause not in {'from', 'join', 'on', 'using'}:
        return None
    if clause in {'from', 'join'}:
        if prior.end != first or prior.start <= anchor or model.upper(first - 1) == 'AS':
            return None
    elif model.expression_slot(clause, anchor, first - 1) not in {'after_on', 'after_from'}:
        return None
    if start < end and offset == end and (any(r.name.casefold() == word.text.casefold() for r in scope.ctes)
                                         or completion_table(schema, word.text, dialect) is not None):
        return None  # A complete native relation owns its native continuations.
    tail = _following(text, end)
    has_as = bool(re.match(r'AS\b', tail, re.I))
    alias = _following_alias(text, end) if start < end or has_as else None
    if alias and alias[0].upper() in keywords_for(dialect):
        alias = None  # AS immediately before ON/WHERE leaves the alias itself unwritten.
    stop = end
    if alias:
        stop = alias_end(text, alias[1], dialect)
    elif has_as:
        stop = len(text) - len(tail) + 2
    following = _following(text, stop)
    if following and not _BOUNDARY.match(following):
        return None  # A filled operand, call, qualified identifier, or unknown suffix.
    if re.match(r'(?:ON|USING)\b', following, re.I) and not model.conditioned_join(scope, at):
        return None
    if stop > end and text[end:stop] != document[end:stop]:
        return None  # Never absorb an alternative arm, a tag, or a generated identifier.
    relations = tuple(s.relation for s in scope.sources if s.start != at + 1)
    identifiers = tuple(r.reference for r in (*scope.ctes, *relations)) + tuple(r.reference for r in scope.relations if r.outer)
    return JoinSlot(Context(start, end, document[start:offset], clause='join', relations=relations,
                            ctes=scope.ctes, identifiers=identifiers), tokens[at].end, stop, bool(alias), has_as)


@lru_cache(maxsize=1)
def _resource_calls(index: DbtIndex):
    calls = []
    for item in index.resources.values():
        if item.kind == 'source':
            args = (item.source, item.name)
            if index.resolve('source', args, {}) is not item:
                continue
            call = 'source(' + ', '.join(map(quote_literal, args)) + ')'
        elif item.kind in _REF_KINDS:
            kwargs = {'version': item.version} if item.version else {}
            args = (item.package, item.name) if item.package and item.package != index.package else (item.name,)
            if index.resolve('ref', args, kwargs) is not item:
                continue
            version = ''
            if item.version:
                literal = item.version if re.fullmatch(r'0|[1-9]\d*', item.version) else quote_literal(item.version)
                version = ', version=' + literal
            call = 'ref(' + ', '.join(map(quote_literal, args)) + version + ')'
        else:
            continue
        calls.append((item, call))
    return tuple(calls)


def relation_menu(index: DbtIndex | None, document: str, schema: SchemaContext, dialect: str,
                  slots: list[JoinSlot], reserved: set[str],
                  *, style: CompletionStyle | None = None) -> Completion | None:
    slot = slots[0]
    c = slot.context
    if any((s.context.start, s.context.end, s.join_end, s.alias_end, s.has_alias, s.has_as) !=
           (c.start, c.end, slot.join_end, slot.alias_end, slot.has_alias, slot.has_as) for s in slots[1:]):
        return None
    # A CTE must be visible on every path, but an alias must avoid names from *any* path.
    names = {r.name for r in c.ctes}
    for s in slots[1:]:
        names.intersection_update(r.name for r in s.context.ctes)
    context = replace(c, ctes=tuple(r for r in c.ctes if r.name in names),
                      identifiers=tuple(reserved.union(*(s.context.identifiers for s in slots))))
    lead = ' ' if c.start == slot.join_end else ''
    tail = document[c.end:slot.alias_end]
    after = document[slot.alias_end:slot.alias_end + 1]
    separator = ' ' if after and (after.isalnum() or after == '_') else ''
    offers = _Offers(context, {})

    def add(label: str, insert: str, name: str, detail: str, kind: str, rank: int) -> None:
        offers.add(Suggestion(label, insert, detail, kind, table=name), name=name, relevance=rank)

    for relation in context.ctes:
        name = parts(relation.name, dialect)[-1]
        add(relation.name, _identifier(name, dialect), name, 'common table expression', 'cte', 0)
    for resource, call in _resource_calls(index) if index is not None else ():
        if name_match(context.token, resource.name) is not None:
            add(call, '{{ ' + call + ' }}', resource.name, resource.label, resource.kind, 1)
    for table, components in table_index(schema, dialect).entries:
        if name_match(context.token, components[-1]) is not None:
            insert = '.'.join(_identifier(part, dialect) for part in components)
            add(table.name, insert, components[-1], table.doc or table.kind, 'table', 2)
    items = []
    kw_case = (style or DEFAULT_COMPLETION_STYLE).keyword_case
    as_kw = 'as' if kw_case == 'lower' else 'AS'
    for item in offers.result():
        assert item.table is not None
        alias = '' if slot.has_alias else (' ' if slot.has_as else f' {as_kw} ') + _identifier(_alias(item.table, context), dialect)
        items.append(replace(item, insert=lead + item.insert + tail + alias + separator, table=None,
                             end=slot.alias_end, cursor_back=len(separator)))
    return Completion(Context(c.start, c.end, c.token, clause='join'), tuple(items))
