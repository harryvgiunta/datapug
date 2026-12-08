"""Exact, non-rendering template slices used by multi-model workflow guards."""
from __future__ import annotations

from jinja2 import Environment, TemplateSyntaxError
from sqlglot import exp, parse_one
from sqlglot.errors import ParseError, TokenError

from datapug.dbt import DbtError
from datapug.dbt_index import template_calls
from datapug.sql import lex_sql

_JINJA = Environment()


def template_slices(text: str):
    """Yield normalized literal data or complete template tags with exact boundaries."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cursor, start, words, opening = 0, 0, [], ""
    try:
        for _, kind, value in _JINJA.lex(text):
            at = text.find(value, cursor)
            if at < 0:
                raise DbtError("Cannot locate exact template boundaries.")
            cursor = at + len(value)
            if kind in {"variable_begin", "block_begin", "comment_begin", "raw_begin"}:
                start, words, opening = at, [], kind
            elif kind in {"variable_end", "block_end", "comment_end", "raw_end"}:
                yield opening, start, cursor, tuple(words), text[start:cursor]
            elif kind == "data":
                yield kind, at, cursor, (), value
            elif kind not in {"whitespace", "comment"}:
                words.append(value)
    except TemplateSyntaxError:
        raise DbtError("Invalid model template syntax.") from None


def incremental_variants(text: str) -> tuple[str, ...]:
    """Inspect both literal is_incremental branches; other expressions stay unknown."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    tags = [(a, b, words) for kind, a, b, words, _ in template_slices(text) if kind == "block_begin"]
    if not tags:
        return (text,)
    starts = {("if", "is_incremental", "(", ")"): True,
              ("if", "not", "is_incremental", "(", ")"): False}
    if any(words not in starts and words not in {("else",), ("endif",)} for _, _, words in tags):
        return (text,)
    variants = []
    for incremental in (False, True):
        stack, chunks, cursor = [], [], 0
        for start, end, words in tags:
            if all(stack):
                chunks.append(text[cursor:start])
            if words in starts:
                stack.append(incremental == starts[words])
            elif words == ("else",) and stack:
                stack[-1] = not stack[-1]
            elif words == ("endif",) and stack:
                stack.pop()
            else:
                raise DbtError("Unbalanced incremental template branches.")
            cursor = end
        if stack:
            raise DbtError("Unclosed incremental template branch.")
        chunks.append(text[cursor:])
        variants.append("".join(chunks))
    return tuple(dict.fromkeys(variants))


def this_relation(text: str) -> tuple[str, bool]:
    slices = tuple(template_slices(text))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    replaced = False
    for kind, start, end, words, _ in reversed(slices):
        if kind == "variable_begin" and words == ("this",):
            text = text[:start] + '"__datapug_current_model"' + text[end:]
            replaced = True
    return text, replaced


def protected_sections(text: str, dialect: str) -> tuple[str, ...]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    pieces, stack = [], []
    for kind, start, end, words, token in template_slices(text):
        if kind == "block_begin" and words:
            if words[0] in {"if", "for", "macro", "call", "filter", "block", "with"}:
                stack.append((words[0], start))
            elif stack and words[0] == "end" + stack[-1][0]:
                _, beginning = stack.pop()
                if not stack:
                    pieces.append(text[beginning:end])
                continue
        if stack:
            continue
        if kind == "data":
            pieces.extend(t.text for t in lex_sql(token, dialect=dialect, allow_incomplete=True) if t.kind == "comment")
        else:
            calls = template_calls(token)
            if not (len(calls) == 1 and calls[0].standalone):
                pieces.append(token)
    return tuple(pieces)


def grain_signature(text: str, dialect: str):
    text = incremental_variants(text)[0]
    for kind, start, end, words, _ in reversed(tuple(template_slices(text))):
        if kind == "variable_begin" and words[:2] == ("config", "("):
            text = text[:start] + text[end:]
    for call in reversed(template_calls(text)):
        if call.standalone:
            text = text[:call.tag_start] + '"__dbt_input"' + text[call.tag_end:]
    try:
        tree = parse_one(text, dialect=dialect)
    except (ParseError, TokenError):
        return None
    if tree is None:
        return None
    structural = tuple((type(node).__name__, node.sql()) for node in tree.walk()
                       if isinstance(node, (exp.Group, exp.Distinct, exp.Join, exp.Union, exp.Intersect, exp.Except)))
    aggregations = tuple(any(aggregate.find_ancestor(exp.Select) is select and
                            aggregate.find_ancestor(exp.Window) is None for aggregate in select.find_all(exp.AggFunc))
                         for select in tree.find_all(exp.Select))
    return structural, aggregations