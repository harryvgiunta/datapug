"""Explicit, offline Jinja rendering without a dbt adapter or template loader."""
from __future__ import annotations

import re

from jinja2 import StrictUndefined, TemplateRuntimeError, TemplateSyntaxError, nodes, pass_context
from jinja2.sandbox import ImmutableSandboxedEnvironment

_MAX_TEMPLATE = 128_000
_MAX_SQL = 2 * 1024 * 1024
_MAX_ITERATIONS = 20_000


def syntax_span(text: str, error: TemplateSyntaxError) -> tuple[tuple[int, int] | None, bool]:
    """Jinja lexes normalized newlines; its parser reports only a line."""
    start = normalized_start = 0
    if type(error.lineno) is not int or error.lineno < 1:
        return None, False
    endings = iter(re.finditer(r'\r\n?|\n', text))
    for _ in range(error.lineno - 1):
        ending = next(endings, None)
        if ending is None:
            return None, False
        normalized_start += ending.start() - start + 1
        start = ending.end()
    ending = next(endings, None)
    end = ending.start() if ending else len(text)
    if error.message and (match := re.fullmatch(r'unexpected char .* at ([0-9]{1,10})', error.message, re.DOTALL)):
        point = start + int(match[1]) - normalized_start
        if start <= point < end:
            return (point, point + 1), True
    return (start, end), False


class _RenderLimit(TemplateRuntimeError):
    def __init__(self) -> None:
        super().__init__("Jinja render limit exceeded")


class _SqlEnvironment(ImmutableSandboxedEnvironment):
    intercepted_binops = frozenset({"*", "**"})

    def _parse(self, source, name, filename):
        tree = super()._parse(source, name, filename)
        # These constructs concatenate into a private buffer before generate()
        # yields anything. Leave them to dbt rather than counting only final SQL.
        buffered = (nodes.AssignBlock, nodes.FilterBlock, nodes.Macro, nodes.CallBlock, nodes.Block)
        if next(tree.find_all(buffered), None) is not None:
            raise TemplateRuntimeError("Buffered Jinja blocks require dbt compilation")
        # Bound the work even in nested loops that don't emit any SQL.
        for loop in tree.find_all(nodes.For):
            if loop.recursive:
                raise TemplateRuntimeError("Recursive Jinja loops require dbt compilation")
            loop.iter = nodes.Filter(loop.iter, "_datapug_iter", [], [], None, None, lineno=loop.lineno)
        return tree

    def call_binop(self, context, operator, left, right):
        if operator == "*":
            sequence, count = (right, left) if isinstance(left, int) else (left, right)
            if isinstance(sequence, (str, list, tuple)) and isinstance(count, int):
                if len(sequence) * count > _MAX_SQL:
                    raise _RenderLimit()
        elif isinstance(right, (int, float)) and abs(right) > 1000:
            raise _RenderLimit()
        return super().call_binop(context, operator, left, right)


def render_template(template: str, **context) -> str:
    if len(template) > _MAX_TEMPLATE:
        raise _RenderLimit()
    environment = _SqlEnvironment(
        undefined=StrictUndefined, keep_trailing_newline=True,
        newline_sequence="\r\n" if "\r\n" in template else "\n",
        extensions=["jinja2.ext.do", "jinja2.ext.loopcontrols"],
    )
    remaining = _MAX_ITERATIONS

    @pass_context
    def bounded_iter(_context, values):
        def iterate():
            nonlocal remaining
            for value in values:
                remaining -= 1
                if remaining < 0:
                    raise _RenderLimit()
                yield value
        return iterate()

    environment.filters["_datapug_iter"] = bounded_iter
    chunks = []
    size = 0
    for chunk in environment.from_string(template).generate(context):
        size += len(chunk)
        if size > _MAX_SQL:
            raise _RenderLimit()
        chunks.append(chunk)
    return "".join(chunks)
