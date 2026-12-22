"""Offline checks for generated dbt SQL. Never render, compile or resolve a name."""
from __future__ import annotations

import re
from itertools import pairwise

from jinja2 import TemplateSyntaxError

from datapug.completion.context import _scan
from datapug_dbt.dbt import DbtError, has_query_jinja
from datapug_dbt.dbt_analysis import _DbtParser, _JINJA, _tag_call
from datapug_dbt.dbt_index import _tags

_TEXT_LITERAL = "'{{ dbt.escape_single_quotes(var(\"name\") | string) }}'"
JINJA_GUIDANCE = (
    "In dbt SQL, use standalone relation expressions such as {{ ref('model') }} and "
    "{{ source('schema', 'table') }} without SQL quotes around the braces. Put the short SQL alias "
    "after the closing braces (FROM {{ ref('orders') }} AS o); never abbreviate the ref or source name. "
    "Single or double quotes inside a Jinja call are both valid. Use {{ var('name') }} directly for "
    "a trusted SQL expression or numeric value. For a text literal, explicitly escape its contents: "
    + _TEXT_LITERAL + ". Preserve intentional interpolation, filters and raw blocks."
)
_CALL = re.compile(r"\{\{[-+]?\s*(?:ref|source|var)\s*\(")
_MARK = "\x01"
_QUOTED_MARK = re.compile(r'''(?:[eE]?'\s*\x01\s*'|"\s*\x01\s*"|`\s*\x01\s*`|\[\s*\x01\s*\]|(\$(?:[A-Za-z_]\w*)?\$)\s*\x01\s*\1)''')
_LITERAL_OPEN = re.compile(r'''([eE]?'|"|`|\[|\$(?:[A-Za-z_]\w*)?\$)\s*''')


class DbtJinjaError(DbtError):
    """A correctable, credential-safe error in provider-generated SQL/Jinja."""


def _syntax_error(line: int) -> DbtJinjaError:
    return DbtJinjaError(f"Invalid dbt Jinja on line {line}. Check the expression, call arguments, "
                         "matching delimiters and closing block tags.")


def validate_dbt_sql(sql: str, dialect: str, *, dbt_file: bool = True) -> None:
    """In an unlinked query leave SQL literals/comments opaque except for a whole wrapped call."""
    if not has_query_jinja(sql, dbt_file=True):
        return
    template = dbt_file or has_query_jinja(sql, dialect=dialect)
    check_wrapping = bool(_CALL.search(sql))
    if not (template or check_wrapping):
        return
    if len(sql) > 128_000:
        raise DbtJinjaError("The dbt Jinja exceeds the offline validation limit.")
    try:
        if template:
            _DbtParser(_JINJA, sql).parse()
            if check_wrapping:
                _check_wrapping(sql, dialect)
        else:
            _check_query_literals(sql, dialect)
    except TemplateSyntaxError as exc:
        raise _syntax_error(exc.lineno) from None
    except DbtJinjaError:
        raise
    except (RecursionError, ValueError):
        raise DbtJinjaError("The dbt Jinja is too complex to validate offline. Simplify the expression.") from None


def _wrapped_error(name: str, line: int) -> DbtJinjaError:
    message = f"dbt Jinja on line {line}: remove the surrounding SQL quotes from the standalone {name}() expression."
    if name == "var":
        message += " For an intentional text literal use " + _TEXT_LITERAL + "."
    return DbtJinjaError(message)


def _check_query_literals(sql: str, dialect: str) -> None:
    # A scratch page can intentionally show incomplete template syntax in an SQL
    # comment or unrelated string. Isolate only calls at the start of a SQL literal.
    openings = {}
    for token in _scan(sql, dialect):
        if token.kind not in {"string", "dollar_string", "quoted_identifier"}:
            continue
        opening = _LITERAL_OPEN.match(sql, token.start)
        if opening and _CALL.match(sql, opening.end()):
            delimiter = opening[1]
            openings[opening.end()] = "]" if delimiter == "[" else delimiter.lstrip("Ee")
    if not openings:
        return
    # Bound each scan at the next literal. Incomplete braces in an unrelated
    # SQL string/comment must neither mask this call nor taint its diagnosis.
    for start, stop in pairwise((*openings, len(sql))):
        fragment = sql[start:stop]
        tag = next(_tags(fragment), None)
        if tag is None:
            raise DbtJinjaError("The dbt Jinja is too complex to validate offline. Simplify the expression.")
        closing = openings[start]
        try:
            _DbtParser(_JINJA, fragment[:tag.end]).parse()
        except TemplateSyntaxError as exc:
            raise _syntax_error(sql.count("\n", 0, start) + exc.lineno) from None
        words = [t.text for t in tag.tokens]
        if not words or not _tag_call(words, words[0]):
            continue
        end = start + tag.end
        while end < len(sql) and sql[end].isspace():
            end += 1
        if sql.startswith(closing, end) and not (closing in {"'", '"', "`"} and sql.startswith(closing * 2, end)):
            raise _wrapped_error(words[0], sql.count("\n", 0, start) + 1)


def _check_wrapping(sql: str, dialect: str) -> None:
    # Mask each expression before lexing SQL. Its argument strings, even if spelled
    # with the same quotes as the enclosing SQL, must not split the SQL token.
    parts = []
    calls = {}
    size = start_line = 0
    words: list[str] = []
    for line, kind, value in _JINJA.lex(sql):
        if kind == "data":  # Includes the literal contents of a Jinja raw block.
            parts.append(value)
            size += len(value)
        elif kind == "variable_begin":
            words = []
            start_line = line
        elif kind == "variable_end":
            if words and words[0] in {"ref", "source", "var"} and _tag_call(words, words[0]):
                calls[size] = (words[0], start_line)
            parts.append(_MARK)
            size += 1
            start_line = 0
        elif start_line and kind != "whitespace":
            words.append(value)
    if not calls:
        return
    for token in _scan("".join(parts), dialect):
        if token.kind not in {"string", "quoted_identifier", "dollar_string"} or not _QUOTED_MARK.fullmatch(token.text):
            continue
        call = calls.get(token.start + token.text.index(_MARK))
        if call is not None:
            raise _wrapped_error(*call)
