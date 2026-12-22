"""Validate bounded dbt queries and safely render authored editor SQL/Jinja."""
from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import uuid4

from jinja2 import TemplateError

from datapug.cte_selection import rendered_cte_query, selected_cte_query
from datapug_dbt.dbt import DbtError, _JINJA_OPEN, _render_project_template, _variable_owner, _yaml, has_query_jinja
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import _calls, _tags
from datapug_dbt.dbt_profiles import DbtTarget
from datapug.sql import SqlError, Token, _relation_sites, lex_sql, statement_ranges

_READ = frozenset({"SELECT", "WITH", "VALUES", "TABLE"})
_WRITE = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE", "INTO"})
_CTE_COMPILE_HINT = "Use Preview CTE to explicitly compile the saved model for this target."


def _literal_sql(sql: str) -> str:
    # The string value is emitted once; even '{% endraw %}' stays SQL data.
    return "{{ " + json.dumps(sql, ensure_ascii=False) + " }}"


def _tokens(sql: str, dialect: str) -> tuple[Token, ...]:
    return tuple(token for token in lex_sql(sql, dialect=dialect) if token.kind not in {"comment", "whitespace"})


def _read_bounds(sql: str, dialect: str) -> tuple[int, int, tuple[Token, ...]]:
    spans = iter(statement_ranges(sql, dialect=dialect))
    span = next(spans, None)
    if span is None or next(spans, None) is not None:
        raise DbtError("dbt preview requires one compiled query.")
    start, end = span
    tokens = _tokens(sql[start:end], dialect)
    if (not tokens or tokens[0].text.upper() not in _READ or
            any(t.text == ";" or t.kind == "word" and t.text.upper() in _WRITE for t in tokens)):
        raise DbtError("dbt preview requires a query without SQL writes. Use Run or Build for materialization.")
    return start, end, tokens


# A ref to an ephemeral model would compile its project SQL. Preview only an
# existing relation, and refuse a project alias that renders as SQL syntax.
_IDENT = r'(?:[A-Za-z_][A-Za-z0-9_$]*|"(?:[^"]|"")+")'
_RELATION_PATTERN = json.dumps(rf'{_IDENT}(?:\.{_IDENT}){{0,2}}')
_RELATION_OUTPUT = ("{{ r if not execute or (not r.is_cte and modules.re.fullmatch(" + _RELATION_PATTERN +
                    ", r|string)) else exceptions.raise_compiler_error('Preview requires an existing SQL relation') }}")


def _restore_opaque_sql(sql: str, opaque: dict[str, Token], prefix: str, dialect: str) -> str:
    """Restore SQL data only where rendering has not changed its lexical boundaries."""
    pieces = []
    expected = {}
    cursor = size = 0
    for match in re.finditer(re.escape(prefix) + r"\d+_", sql):
        token = opaque.get(match[0])
        if token is None:
            raise DbtError("The rendered query contains an invalid opaque SQL token.")
        before = sql[cursor:match.start()]
        size += len(before)
        expected[size] = token
        pieces.extend((before, token.text))
        size += len(token.text)
        cursor = match.end()
    pieces.append(sql[cursor:])
    restored = "".join(pieces)
    for token in lex_sql(restored, dialect=dialect):
        if original := expected.pop(token.start, None):
            if token.kind != original.kind or token.text != original.text:
                raise DbtError("Jinja expansion changed an opaque SQL token boundary.")
    if expected:
        raise DbtError("Jinja expansion crossed an opaque SQL token boundary.")
    return restored


def query_preview_inline(query: str, project: DbtFiles, target: DbtTarget, vars_override: str, *,
                         cte_name: str | None = None) -> str:
    """Render locally, optionally isolate one CTE, then emit only bounded SQL and built-in relation calls."""
    dialect = target.adapter
    if dialect not in {"postgres", "sqlite", "duckdb"}:
        raise DbtError("Query preview supports PostgreSQL, SQLite and DuckDB targets only.")
    try:
        # Ordinary SQL snippets treat literals/comments as data. An authored dbt
        # model templates the whole document, including var() in a SQL literal.
        masked = query
        hidden = [] if cte_name is not None else [
            t for t in lex_sql(query, dialect=dialect, allow_incomplete=True)
            if t.kind in {"comment", "string", "quoted_identifier", "dollar_string"} and _JINJA_OPEN.search(t.text)]
        if hidden:
            chars = list(query)
            for token in hidden:
                chars[token.start:token.end] = _JINJA_OPEN.sub("__", token.text)
            masked = "".join(chars)
        tags = tuple(_tags(masked, strict=True))
        calls = {c.tag_start: c for c in _calls(tags) if c.standalone and not c.dynamic}
        dynamic = len(calls) != len(tags)
        variables = {}
        overrides = None
        if dynamic:
            separate = project.read("vars.yml", missing=True)
            _, variables = _variable_owner(project.config, _yaml(separate.text, Path("vars.yml"), allow_empty=True)
                                           if separate.revision else None)
            overrides = _yaml(vars_override, Path("variable overrides")) if vars_override else None
        prefix = f"datapug_ref_{uuid4().hex}_" if calls else ""
        substitutions = {}
        replacements = []
        opaque = {}
        opaque_prefix = ""
        if dynamic and hidden:
            opaque_prefix = f"datapug_opaque_{uuid4().hex}_"
            inputs = query + repr(variables) + repr(overrides)
            while opaque_prefix in inputs:
                opaque_prefix += "_"
            tag_index = 0
            for token in hidden:
                while tag_index < len(tags) and tags[tag_index].end <= token.start:
                    tag_index += 1
                # Strings inside a genuine Jinja tag belong to the sandbox,
                # not to SQL (e.g. config(post_hook='{{ macro() }}')).
                if tag_index < len(tags) and tags[tag_index].start < token.end:
                    continue
                marker = opaque_prefix + str(len(opaque)) + "_"
                opaque[marker] = token
                replacements.append((token.start, token.end, marker))
        for tag in tags:
            call = calls.get(tag.start)
            if not call:
                continue
            controlled = tag.body_start != tag.start + 2 or tag.body_end != tag.end - 2
            if query[tag.start:tag.end] != masked[tag.start:tag.end] or controlled and cte_name is None:
                raise DbtError("Use a literal ref() or source() without nested templates or whitespace controls.")
            marker = prefix + str(len(substitutions))
            args = [json.dumps(a, ensure_ascii=False) for a in call.args]
            args.extend(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in call.kwargs.items())
            substitutions[marker] = "{% set r = builtins." + call.kind + "(" + ", ".join(args) + ") %}" + _RELATION_OUTPUT
            if cte_name is not None:
                # Preserve Jinja's whitespace semantics, including trimming that could fuse SQL tokens.
                replacements.append((tag.body_start, tag.body_end, json.dumps(marker)))
            else:
                replacements.append((tag.start, tag.end, f" {marker} "))
        pieces = []
        cursor = 0
        for start, end, replacement in sorted(replacements):
            pieces.extend((query[cursor:start], replacement))
            cursor = end
        pieces.append(query[cursor:])
        sql = "".join(pieces)
        if dynamic or cte_name is not None and calls:
            try:
                # No project macros, adapter or ref/source functions are exposed.
                sql = _render_project_template(sql, project.name, variables, overrides)
            except (TemplateError, ArithmeticError, LookupError, RecursionError, TypeError, ValueError) as exc:
                if cte_name is not None:
                    raise DbtError("Cannot safely render this model offline. " + _CTE_COMPILE_HINT) from None
                raise DbtError("Cannot preview this template offline. Use literal ref()/source() and safe variables or select native SQL.") from exc
            if opaque:
                sql = _restore_opaque_sql(sql, opaque, opaque_prefix, dialect)
            if has_query_jinja(sql, dialect=dialect):
                hint = " " + _CTE_COMPILE_HINT if cte_name is not None else ""
                raise DbtError("The rendered query still contains unsupported Jinja." + hint)
        if cte_name is not None:
            sql = rendered_cte_query(sql, cte_name, dialect=dialect).sql
        if len(sql) > 24_000 or "\0" in sql:
            raise DbtError("Rendered SQL must fit the inline dbt preview limit and contain no NUL characters.")
        start, end, tokens = _read_bounds(sql, dialect)
        sql = sql[start:end]
        if not substitutions:
            return _literal_sql(sql)
        pieces.clear()
        cursor = matches = 0
        for index in _relation_sites(tokens, dialect=dialect):
            token = tokens[index]
            if template := substitutions.get(token.text):
                if cte_name is not None and index + 1 < len(tokens) and tokens[index + 1].text in {"(", "."}:
                    raise DbtError("A preview ref() or source() must name a complete relation, not a function or qualifier.")
                pieces.extend((_literal_sql(sql[cursor:token.start]), template))
                cursor = token.end
                matches += 1
        if matches != sql.count(prefix):
            raise DbtError("A preview ref() or source() must be a standalone FROM or JOIN relation.")
        pieces.append(_literal_sql(sql[cursor:]))
        return "".join(pieces)
    except SqlError:
        if cte_name is not None:
            raise DbtError("Cannot isolate the highlighted CTE as one read-only query. " + _CTE_COMPILE_HINT) from None
        raise DbtError("Cannot find safe SQL preview boundaries in this query.") from None


def dbt_preview_query(compiled: str, dialect: str, *, source: str = "",
                      selection: tuple[int, int] | None = None) -> tuple[str, str]:
    """Preview a model or map an authored selection (a collapsed selection is a caret) to compiled SQL."""
    try:
        if selection is None:
            start, end, _ = _read_bounds(compiled, dialect)
            return compiled[start:end], "Model"
        start, end = selection
        cte = selected_cte_query(source, start, end, dialect=dialect, dbt=True, at_caret=start == end)
        if cte is None:
            raise DbtError("Select a top-level CTE or place the caret inside its declaration in the dbt source.")
        result = rendered_cte_query(compiled, cte.name, dialect=dialect)
        return result.sql, f"CTE {result.name}"
    except SqlError as exc:
        raise DbtError(str(exc)) from None
