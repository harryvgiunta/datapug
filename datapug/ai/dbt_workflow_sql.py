"""Exact, non-rendering template slices used by multi-model workflow guards."""
from __future__ import annotations

import re

from jinja2 import Environment, TemplateSyntaxError, nodes
from sqlglot import Dialect, exp, parse_one
from sqlglot.errors import ParseError, TokenError

from datapug.dbt import DbtError
from datapug.dbt_analysis import _MAX_CHARS, _MAX_TOKENS, _OpaqueCommand, _editor_parser
from datapug.dbt_index import template_calls
from datapug.sql import lex_sql

_JINJA = Environment(keep_trailing_newline=True)
_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}\Z")
_TEXT_GUIDE = ("A string var is not a SQL expression. An unquoted ISO date is subtraction. "
               "For a fixed date use a quoted SQL date literal; for a text parameter use "
               "'{{ dbt.escape_single_quotes(cutoff | string) }}' in the date expression.")
_RESERVED = {'dbt', 'ref', 'source', 'config', 'this', 'is_incremental', 'var', 'builtins', 'context',
             'true', 'false', 'none', 'True', 'False', 'None', 'namespace', 'self', 'loop'}
_INCREMENTAL = {('if', 'is_incremental', '(', ')'): True, ('if', 'not', 'is_incremental', '(', ')'): False}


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


def _default(words: tuple[str, ...]) -> tuple[str, bool]:
    """Accept a literal var name and a small string or unsigned decimal integer default only."""
    if (len(words) != 6 or words[:2] != ('var', '(') or words[3] != ',' or words[-1] != ')'
            or words[2][0] not in "'\"" or not _NAME.fullmatch(words[2][1:-1])):
        raise DbtError('Dynamic binding: use var("name", literal_default).')
    value = words[4]
    if re.fullmatch(r'0|[1-9][0-9]{0,8}', value):
        return value, False
    if (value[0] in "'\"" and len(value) <= 258 and value.isprintable()
            and not any(c in value for c in ('\\', '{', '}'))):
        return value[1:-1].replace("'", "''"), True
    raise DbtError('Use a bounded literal string or integer var default, not dynamic SQL.')


def _scalar(words, bindings):
    escaped = words[:4] == ('dbt', '.', 'escape_single_quotes', '(') and words[-1:] == (')',)
    integer = words[-2:] == ('|', 'int')
    operand = words[4:-1] if escaped else words[:-2] if integer else words
    if escaped and operand[-2:] == ('|', 'string'):
        operand = operand[:-2]
    if operand[:1] == ('var',):
        value, string = _default(operand)
    elif len(operand) == 1 and operand[0] in bindings:
        value, string = bindings[operand[0]]
    else:
        raise DbtError('Unresolved or dynamic scalar, macro or relation; only static template bindings are provable.')
    if string and not escaped:
        subject = f"{operand[0]}: " if len(operand) == 1 else ''
        raise DbtError(subject + _TEXT_GUIDE)
    if not string and not integer:
        raise DbtError('Use a bounded integer var default and | int so an override cannot become SQL.')
    return value, string


def _static_config(tag: str) -> bool:
    output = _JINJA.parse(tag).body
    if len(output) != 1 or not isinstance(output[0], nodes.Output) or len(output[0].nodes) != 1:
        return False
    call = output[0].nodes[0]
    return (isinstance(call, nodes.Call) and isinstance(call.node, nodes.Name) and call.node.name == 'config'
            and not call.dyn_args and not call.dyn_kwargs
            and all(isinstance(node, (nodes.Const, nodes.List, nodes.Tuple, nodes.Dict, nodes.Pair, nodes.Keyword))
                    for arg in (*call.args, *call.kwargs) for node in (arg, *arg.find_all(nodes.Node))))


def _literal_sites(sql, sites, dialect):
    # A pair of adjacent quote characters is not proof: they could be inside a comment,
    # quoted identifier, escape string or a FROM position. Match the complete parser literal.
    if len(sql) > _MAX_CHARS or sum(t.kind not in {'comment', 'whitespace'}
                                    for t in lex_sql(sql, dialect=dialect, allow_incomplete=True)) > _MAX_TOKENS:
        raise DbtError('Scalar proof exceeds the offline SQL analysis limit.')
    try:
        grammar = Dialect.get_or_raise(dialect)
        trees = _editor_parser(grammar.parser_class)(dialect=grammar).parse(grammar.tokenize(sql), sql)
    except (ParseError, TokenError, RecursionError, _OpaqueCommand):
        trees = ()
    if len(trees) == 1 and isinstance(tree := trees[0], exp.Query):
        for literal in tree.find_all(exp.Literal):
            span = (literal.meta.get('start'), literal.meta.get('end'), literal.is_string)
            if span not in sites:
                continue
            if literal.is_string and (sql[span[0]] != "'" or sql[span[1]] != "'" or
                                      sql[max(0, span[0] - 2):span[0]].lower() == 'u&'):
                continue
            parent = literal.parent
            if (isinstance(parent, (exp.Select, exp.Binary, exp.Limit, exp.Offset))
                    or isinstance(parent, (exp.Cast, exp.Alias)) and literal.arg_key == 'this'):
                sites.remove(span)
    if sites:
        raise DbtError('Bind a var only as a whole scalar SQL literal, never a relation, identifier or ordinal. '
                       + _TEXT_GUIDE)


def _variant(slices, incremental, dialect):
    bindings, stack, output, shadow, sites = {}, [], [], [], set()
    size, active = 0, True
    for kind, _, _, words, token in slices:
        if kind == 'block_begin':
            if words in _INCREMENTAL:
                stack.append((active, False))
                active = active and incremental == _INCREMENTAL[words]
            elif words == ('else',) and stack and not stack[-1][1]:
                parent, _ = stack[-1]
                stack[-1] = (parent, True)
                active = parent and not active
            elif words == ('endif',) and stack:
                active, _ = stack.pop()
            elif (not stack and words[:1] == ('set',) and words[2:3] == ('=',) and _NAME.fullmatch(words[1])
                  and words[1] not in bindings and words[1] not in _RESERVED):
                bindings[words[1]] = _default(words[3:])
            else:
                raise DbtError('Dynamic, shadowed or unbalanced template binding/control flow is not provable.')
            continue
        if not active:
            continue
        proof = token
        if kind == 'comment_begin':
            proof = ''
        elif kind == 'variable_begin':
            if words[:1] == ('config',) and _static_config(token):
                if stack:
                    raise DbtError('Conditional config cannot prove one materialization.')
                proof = ''
            elif words == ('this',):
                proof = '"__dbt_current"'
            elif words[:1] in {('ref',), ('source',), ('builtins',)}:
                calls = template_calls(token, strict=True)
                if len(calls) != 1 or calls[0].dynamic or not calls[0].standalone:
                    raise DbtError('Dynamic relation: use a standalone literal ref() or source().')
                proof = '"__dbt_input"'
            else:
                token, string = _scalar(words, bindings)
                proof = token
                # An int filter may emit a negative value. Immediately after '-' it can open a SQL comment.
                if not string and shadow and shadow[-1].endswith('-'):
                    raise DbtError('Separate the integer var from the preceding minus sign with whitespace.')
                sites.add((size - int(string), size + len(token) - 1 + int(string), string))
        elif kind != 'data':
            raise DbtError('Opaque template blocks cannot prove SQL evidence.')
        output.append(token)
        if proof:
            shadow.append(proof)
            size += len(proof)
            if size > _MAX_CHARS:
                raise DbtError('Scalar proof exceeds the offline SQL analysis limit.')
    if stack:
        raise DbtError('Unclosed incremental template branch.')
    if sites:
        _literal_sites(''.join(shadow), sites, dialect)
    return ''.join(output)


def incremental_variants(text: str, dialect: str = 'postgres') -> tuple[str, ...]:
    """Build analysis-only SQL for both incremental modes, never render a template."""
    if len(text) > _MAX_CHARS:
        raise DbtError('Model exceeds the offline SQL analysis limit.')
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    if not re.search(r'\{[{%#]', text):
        return (text,)
    slices = tuple(template_slices(text))
    modes = (False, True) if any(words in _INCREMENTAL for kind, _, _, words, _ in slices
                                 if kind == 'block_begin') else (False,)
    try:
        return tuple(dict.fromkeys(_variant(slices, mode, dialect) for mode in modes))
    except DbtError:
        raise
    except (TemplateSyntaxError, RecursionError, ValueError):
        raise DbtError('Invalid or overly complex model template.') from None


def proof_index_sql(text: str, dialect: str) -> str:
    """An unsupported project neighbour supplies no SQL evidence, not a global diagnostic."""
    try:
        return incremental_variants(text, dialect)[0]
    except DbtError:
        return ''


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
    text = proof_index_sql(text, dialect)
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