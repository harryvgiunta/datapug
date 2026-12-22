"""Bounded editor intelligence for dbt drafts. Nothing here renders or runs SQL."""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache
from itertools import islice, product
from pathlib import PurePosixPath
import re
from typing import Literal

from jinja2 import Environment, TemplateSyntaxError, nodes
from jinja2.ext import Extension
from jinja2.parser import Parser
from sqlglot import Dialect, exp
from sqlglot.expressions.dml import DML as _DML
from sqlglot.errors import OptimizeError, ParseError, TokenError
from sqlglot.parser import Parser as SqlParser
from sqlglot.optimizer.scope import Scope, traverse_scope, walk_in_scope
from sqlglot.tokenizer_core import Token, TokenType
import yaml

from datapug.completion.statements import split_tolerant_statements
from datapug.dbt import DbtError, _UniqueLoader, _refine_yaml_error, yaml_error_hint
from datapug.dbt_index import DbtCall, DbtIndex, DbtResource, _calls, _tags, template_calls
from datapug.dbt_jinja import syntax_span
from datapug.dbt_lint import call_warnings, projection_problems, select_warnings, types_incompatible
from datapug.dbt_source_edits import MissingSource
from datapug.dml_diagnostics import dml_binding_problems
from datapug.sql import (
    ColumnDef, SchemaContext, SqlError, TableDef, Token as NativeToken, _relation_end, _relation_sites,
    cte_declarations, lex_sql, quote_identifier, relation_parts, statement_spans,
)


@dataclass(frozen=True)
class Diagnostic:
    start: int
    end: int
    message: str
    source: str
    severity: str = "error"
    line_only: bool = False
    replacement: str | None = None  # One exact edit, never a parser recovery suggestion.


@dataclass(frozen=True)
class Insight:
    start: int
    end: int
    text: str
    title: str = ""
    fields: tuple[ColumnDef, ...] = ()
    resource_key: str = ""
    note: str = ""
    definition: tuple[int, int] | None = None  # Half-open span in the authored draft.
    alias: str = ""  # Exact token spelling at the relation alias declaration.
    catalog_name: str = ""  # Exact TableDef.name, never an inferred project path.
    column_reference_start: int | None = None  # Full authored reference; start/end identify the field token.
    missing_source: MissingSource | None = None
    alias_definition: tuple[int, int] | None = None  # Half-open authored span of the alias declaration token.
    alias_relation: tuple[int, int] | None = None  # Half-open authored span of the aliased relation clause.


@dataclass(frozen=True)
class StarExpansion:
    start: int
    end: int
    columns: tuple[str, ...]
    replacement: str = ""


@dataclass(frozen=True)
class ColumnOrigin:
    key: str
    relation: str
    column: str


@dataclass(frozen=True)
class ColumnDefinition:
    start: int
    end: int
    alias_at: int | None = None  # Inherited names can be renamed by introducing an alias.


@dataclass(frozen=True)
class ColumnUse:
    start: int
    end: int
    source: ColumnOrigin
    implicit: bool = False


@dataclass(frozen=True)
class ColumnLineage:
    column: ColumnDef
    origins: tuple[ColumnOrigin, ...]
    # Value lineage includes transformations and explicit aliases. Only this
    # edge says the output's *name* belongs to an upstream column.
    name_from: ColumnOrigin | None = None
    definition: ColumnDefinition | None = None
    transformation: str = 'passthrough'
    operation: str = ''  # Outer AST operator only, never SQL text, arguments or literal values.


@dataclass(frozen=True)
class _FieldEvidence(ColumnLineage):
    """Display-only value provenance; never a rename edge or a star-edit proof."""

    kind: str = 'Field'
    partial: bool = False
    # Preserved through CTEs/aliases/stars, reset when wrapping a ref() as a new input.
    local_expression: str = ''
    declared_only: bool = False  # An authored YAML name alone cannot expand a partial star.


@dataclass(frozen=True)
class RowInfluence:
    """Structural row/filter/grain influence (strictly separate from value-origin ColumnLineage)."""

    kind: Literal["join", "filter", "aggregation"]
    detail: str
    relation: str = ""
    join_type: str = ""
    fanout_risk: bool = False
    predicates: tuple[str, ...] = ()
    group_by: tuple[str, ...] = ()
    line: int | None = None


@dataclass(frozen=True)
class DbtAnalysis:
    diagnostics: tuple[Diagnostic, ...] = ()
    hovers: tuple[Insight, ...] = ()
    stars: tuple[StarExpansion, ...] = ()
    columns: tuple[ColumnLineage, ...] = ()
    uses: tuple[ColumnUse, ...] = ()
    complete: bool = False
    coverage_note: str = ""  # Diagnostic coverage, independent of output-column lineage.
    dynamic_jinja_constructs: tuple[str, ...] = ()
    row_influences: tuple[RowInfluence, ...] = ()

    def output_at(self, offset: int) -> ColumnLineage | None:
        for point in (offset, offset - 1):
            for field in self.columns:
                site = field.definition
                if site is not None and site.start <= point < site.end:
                    return field
        return None


_MAX_CHARS = 128_000
_MAX_TOKENS = 12_000
_MAX_FIELDS = 512
_MAX_RELATIONS = 32
_MAX_SCOPES = 128
_MAX_DEPTH = 10
_MAX_UPSTREAM = 24
_MAX_UPSTREAM_CHARS = 384_000
_NEWLINE = re.compile(r"\r\n?|\n")
_ASCII_FOLD = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
_ABSENT = ColumnDef("", "")
_IMPLICIT_COLUMNS = {
    'postgres': {'tableoid', 'xmin', 'cmin', 'xmax', 'cmax', 'ctid'},
    'duckdb': {'rowid'},
    'sqlite': {'rowid', '_rowid_', 'oid'},
}


class _DbtBlock(Extension):
    tags = {"test", "snapshot", "materialization", "docs"}

    def parse(self, parser: Parser) -> nodes.Macro:
        tag = next(parser.stream)
        name = parser.parse_assign_target(name_only=True).name
        node = nodes.Macro(name, [], [], [], lineno=tag.lineno)
        if tag.value == "test":
            parser.parse_signature(node)
        elif tag.value == "materialization":
            while parser.stream.skip_if("comma"):
                option = parser.stream.expect("name")
                if option.value in {"adapter", "supported_languages"}:
                    parser.stream.expect("assign")
                    parser.parse_expression()
                elif option.value != "default":
                    parser.fail(f"Unknown materialization option {option.value!r}", option.lineno)
        node.body = parser.parse_statements((f"name:end{tag.value}",), drop_needle=True)
        return node


class _DbtParser(Parser):
    """dbt extends the otherwise standard Jinja signature grammar with types."""

    def parse_signature(self, node: nodes.Macro | nodes.CallBlock) -> None:
        node.args, node.defaults = [], []
        self.stream.expect("lparen")
        while self.stream.current.type != "rparen":
            if node.args:
                self.stream.expect("comma")
            arg = self.parse_assign_target(name_only=True)
            arg.set_ctx("param")
            if self.stream.skip_if("colon"):
                self._type_name()
            if self.stream.skip_if("assign"):
                node.defaults.append(self.parse_expression())
            elif node.defaults:
                self.fail("non-default argument follows default argument")
            node.args.append(arg)
        self.stream.expect("rparen")

    def _type_name(self) -> None:
        self.stream.expect("name")
        if self.stream.skip_if("lbracket"):
            if self.stream.current.type != "rbracket":
                self._type_name()
                while self.stream.skip_if("comma"):
                    self._type_name()
            self.stream.expect("rbracket")


_JINJA = Environment(extensions=[_DbtBlock, "jinja2.ext.do", "jinja2.ext.loopcontrols"],
                     keep_trailing_newline=True)


class _MarkedUniqueLoader(_UniqueLoader):
    """Use the project loader's duplicate policy, attaching the offending mark."""

    def construct_object(self, node: yaml.Node, deep: bool = False) -> object:
        try:
            return super().construct_object(node, deep=deep)
        except DbtError as exc:
            mark = node.start_mark
            if isinstance(node, yaml.MappingNode):
                seen = set()
                for key, _ in node.value:
                    if key.tag == "tag:yaml.org,2002:merge":
                        continue
                    value = self.construct_object(key)
                    try:
                        if value in seen:
                            mark = key.start_mark
                            break
                        seen.add(value)
                    except TypeError:
                        mark = key.start_mark
                        break
            raise yaml.MarkedYAMLError(problem=str(exc), problem_mark=mark) from exc
        except (TypeError, ValueError) as exc:
            raise yaml.MarkedYAMLError(problem="Invalid YAML scalar value.", problem_mark=node.start_mark) from exc


def _problem(text: str, start: int, end: int, message: str, source: str, severity: str = 'error') -> Diagnostic:
    end = max(0, min(len(text), end))
    start = max(0, min(start, end))
    return Diagnostic(start, end, message, source, severity)


class _Warnings:
    def __init__(self, text: str) -> None:
        self.text = text
        self.items: set[Diagnostic] = set()

    def add(self, start: int, end: int, message: str, source: str = 'SQL') -> None:
        self.items.add(_problem(self.text, start, end, message, source, 'warning'))


def _yaml_analysis(text: str) -> DbtAnalysis:
    if not text.strip():
        return DbtAnalysis(coverage_note="Not analyzed: empty YAML draft.")
    loader = None
    try:
        loader = _MarkedUniqueLoader(text)
        node = loader.get_single_node()
        # Count expanded alias occurrences before construction: merge keys can
        # otherwise multiply SafeLoader's work on a small document.
        todo = [(node, 0)] if node is not None else []
        count = 0
        while todo:
            item, depth = todo.pop()
            count += 1
            if depth > 100 or count > _MAX_TOKENS * 2:
                return DbtAnalysis(coverage_note="Not analyzed: YAML exceeds the offline analysis limit.")
            if isinstance(item, yaml.MappingNode):
                todo.extend((child, depth + 1) for pair in item.value for child in pair)
            elif isinstance(item, yaml.SequenceNode):
                todo.extend((child, depth + 1) for child in item.value)
        value = loader.construct_document(node) if node is not None else None
    except yaml.YAMLError as exc:
        exc = _refine_yaml_error(text, exc)
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        offset = mark.index if mark else getattr(exc, "position", None)
        if type(offset) is not int or not 0 <= offset <= len(text):
            return DbtAnalysis(coverage_note="Partial: invalid YAML has no authored error location.")
        message = f"Invalid YAML. {yaml_error_hint(exc)}"
    except RecursionError:
        return DbtAnalysis(coverage_note="Not analyzed: YAML exceeds the offline nesting limit.")
    else:
        if node is None or isinstance(value, dict):
            return DbtAnalysis()
        offset = node.start_mark.index
        message = "A dbt YAML file must contain a mapping."
    finally:
        if loader is not None:
            loader.dispose()
    return DbtAnalysis(diagnostics=(_problem(text, offset, offset + 1, message, "YAML"),))


@dataclass(frozen=True)
class _Piece:
    start: int
    original_start: int
    original_end: int
    synthetic: bool


class _Shadow:
    """Translate half-open parser spans without losing Jinja or CRLF offsets."""

    def __init__(self, original: str) -> None:
        self.original = original
        self.parts: list[str] = []
        self.pieces: list[_Piece] = []
        self.starts: list[int] = []
        self.length = 0
        self.refs: dict[str, tuple[DbtResource | None, Insight]] = {}
        self.this_tables: dict[str, TableDef] = {}
        self.configs: list[tuple[int, int]] = []
        self.opaque: list[int] = []  # Shadow offsets of unrendered template fragments.
        self.synthetic_prefix = ""

    def append(self, start: int, end: int, substitute: str | None = None) -> None:
        part = self.original[start:end] if substitute is None else substitute
        if part:
            self.parts.append(part)
            self.starts.append(self.length)
            self.pieces.append(_Piece(self.length, start, end, substitute is not None))
            self.length += len(part)

    def hide(self, start: int, end: int) -> None:
        self.opaque.append(self.length + 1)
        self.append(start, end, ' __dynamic__ ')

    @property
    def text(self) -> str:
        return "".join(self.parts)

    def span(self, start: int, end: int) -> tuple[int, int]:
        if not self.pieces:
            return 0, 0
        if start >= self.length:
            return self.pieces[-1].original_end, self.pieces[-1].original_end
        first = self.pieces[bisect_right(self.starts, max(start, 0)) - 1]
        last = self.pieces[bisect_right(self.starts, min(max(start, end - 1), self.length - 1)) - 1]
        return (first.original_start if first.synthetic else first.original_start + start - first.start,
                last.original_end if last.synthetic else last.original_start + end - last.start)


def _column_text(column: ColumnDef) -> str:
    return f"{column.name}: {column.type}" if column.type else column.name


def _fields_text(title: str, fields: tuple[ColumnDef, ...]) -> str:
    shown = "\n".join(map(_column_text, fields))
    return f"{title}\n{shown}" if shown else title


def _relation_insight(start: int, end: int, title: str, fields: tuple[ColumnDef, ...],
                      resource_key: str = "", note: str = "") -> Insight:
    if len(fields) > _MAX_FIELDS:
        fields = fields[:_MAX_FIELDS]
        note = f"Preview limited to {_MAX_FIELDS} fields." + (f"\n{note}" if note else "")
    text = _fields_text(title, fields)
    return Insight(start, end, text + (f"\n{note}" if note else ""), title, fields, resource_key, note)


def _cte_ends(tokens: tuple[NativeToken, ...]) -> dict[int, int]:
    """Match declared CTE names to their body's closing parenthesis."""
    openings = {opening: tokens[name].start for name, opening in cte_declarations(tokens)}
    ends: dict[int, int] = {}
    stack: list[int] = []
    for i, token in enumerate(tokens):
        if token.kind != 'symbol':
            continue
        if token.text == '(':
            stack.append(i)
        elif token.text == ')' and stack:
            if (start := openings.get(stack.pop())) is not None:
                ends[start] = token.end
    return ends


def _derived_spans(tokens: list[Token]) -> dict[int, tuple[int, int]]:
    """Index a parenthesized body immediately before [AS] alias, using parser offsets."""
    openings: list[int] = []
    spans = {}
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.L_PAREN:
            openings.append(token.start)
        elif token.token_type == TokenType.R_PAREN and openings:
            start = openings.pop()
            j = i + 1
            if j < len(tokens) and tokens[j].token_type == TokenType.ALIAS:
                j += 1
            if j < len(tokens):
                spans[tokens[j].start] = start, token.end + 1
    return spans


def _tag_call(tokens: list[str], name: str) -> bool:
    if tokens[:2] != [name, "("] or tokens[-1:] != [")"]:
        return False
    depth = 0
    for i, token in enumerate(tokens[1:], 1):
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth == 0:
                return i == len(tokens) - 1
    return False


def _crlf_offsets(text: str) -> list[int]:
    return [m.start() - i for i, m in enumerate(re.finditer(r"\r\n", text))]


def _jinja_problem(text: str, exc: TemplateSyntaxError) -> Diagnostic | None:
    span, exact = syntax_span(text, exc)
    if span is None:
        return None
    if exact:
        message = "Unexpected character in Jinja expression."
    elif (exc.message or '').startswith('Unexpected end of template'):
        message = "Unclosed Jinja block. Check its closing tag."
    else:
        message = "Invalid Jinja syntax. Check delimiters, arguments and block tags."
    return Diagnostic(*span, message, "Jinja", line_only=not exact)


def _shadow_sql(
    index: DbtIndex | None, text: str, package: str | None, warnings: _Warnings | None,
) -> tuple[_Shadow | None, list[tuple[DbtCall, Insight]], Diagnostic | None]:
    shadow = _Shadow(text)
    first_tag = re.search(r"\{[{%#]", text)
    if first_tag is None:
        shadow.append(0, len(text))
        return shadow, [], None

    error = None
    try:
        _DbtParser(_JINJA, text).parse()
    except TemplateSyntaxError as exc:
        # Only complete SQL before the first template tag can still be trusted.
        shadow.append(0, first_tag.start())
        shadow.hide(first_tag.start(), len(text))
        error = _jinja_problem(text, exc)
    except (RecursionError, ValueError):
        shadow = None

    # The tolerant tag scanner can still identify complete calls on either side
    # of a broken tag. Do not infer warnings or source edits from broken Jinja.
    broken = shadow is None or bool(shadow.opaque)
    hovers: list[tuple[DbtCall, Insight]] = []
    calls: dict[int, tuple[DbtResource | None, Insight]] = {}
    for call in template_calls(text):
        if call.kind not in {"ref", "source"}:
            continue
        resource = index.resolve(call.kind, call.args, call.kwargs, package=package) if index and not call.dynamic else None
        authored = text[call.start:call.end]
        if resource is not None:
            insight = Insight(call.start, call.end, resource.label, resource_key=resource.key)
        elif broken:
            continue
        elif call.dynamic:
            insight = Insight(call.start, call.end, f"Dynamic dbt {call.kind} — not resolved offline")
        else:
            detail = f"{authored}\nNot resolved in the local dbt project"
            if index is not None and warnings is not None:
                warnings.add(call.start, call.end, f'Cannot resolve this literal {call.kind}() offline.', 'dbt')
            insight = Insight(call.start, call.end, detail)
            if (index is not None and call.kind == 'source' and len(call.args) == 2 and not call.kwargs
                    and index.missing_source(*call.args)):
                insight = replace(insight, title=authored, note='Not resolved in the local dbt project',
                                  missing_source=MissingSource(*call.args))
        if warnings is not None:
            hovers.append((call, insight))
        if call.standalone and not call.dynamic:
            calls[call.tag_start] = (resource, insight)
    if shadow is None or broken:
        return shadow, hovers, error

    # The raw lexer gives exact boundaries and models whitespace control. It
    # normalizes newlines, so map CRLF offsets back before copying any bytes.
    crlf = _crlf_offsets(text)

    def original(offset: int) -> int:
        return offset + bisect_right(crlf, offset - 1)

    normalized = _NEWLINE.sub("\n", text)
    occupied = set(re.findall(r"__datapug_relation_([0-9]+)_", text.lower()))
    family = 0
    while str(family) in occupied:
        family += 1
    prefix = f"__datapug_relation_{family}_"
    shadow.synthetic_prefix = prefix
    cursor = start = 0
    words: list[str] = []
    blocks: list[str] = []
    hidden_start = 0
    for _, kind, value in _JINJA.lex(normalized):
        offset = normalized.find(value, cursor)
        if offset < 0:
            return None, hovers, None
        cursor = offset + len(value)
        if kind == "data":
            if not blocks:
                shadow.append(original(offset), original(cursor))
        elif kind in {"variable_begin", "block_begin"}:
            start, words = original(offset), []
        elif kind in {"variable_end", "block_end"}:
            if kind == 'block_end' and words:
                tag = words[0]
                if blocks and tag == 'end' + blocks[-1]:
                    blocks.pop()
                    if not blocks:
                        shadow.hide(hidden_start, original(cursor))
                    continue
                if tag in {'if', 'for', 'macro', 'call', 'filter', 'block', 'with', 'autoescape',
                           'test', 'materialization', 'docs'} or (tag == 'set' and '=' not in words):
                    if not blocks:
                        hidden_start = start
                    blocks.append(tag)
                    continue
            if blocks:
                continue
            if kind == "variable_end" and start in calls:
                symbol = f"{prefix}{len(shadow.refs)}"
                shadow.refs[symbol] = calls[start]
                shadow.append(start, original(offset + len(value.rstrip())), symbol)
            elif kind == "variable_end":
                if _tag_call(words, 'config'):
                    shadow.configs.append((start, original(cursor)))
                else:
                    shadow.hide(start, original(cursor))
            elif not words or words[0] not in {'snapshot', 'endsnapshot'}:
                shadow.hide(start, original(cursor))
        elif kind == 'raw_begin' and not blocks:
            hidden_start = original(offset)
            blocks.append('raw')
        elif kind == 'raw_end' and blocks == ['raw']:
            blocks.pop()
            shadow.hide(hidden_start, original(cursor))
        elif kind in {"name", "operator", "string", "integer", "float"}:
            words.append(value)
    return (None if blocks else shadow), hovers, None


@dataclass(frozen=True)
class _Shape:
    fields: tuple[ColumnLineage, ...] = ()
    complete: bool = False
    resource_key: str = ""
    limited: bool = False
    star_safe: bool = True


_JINJA_TAG_OPEN = re.compile(r"\{[{%#]")


def _blank_lines(text: str) -> str:
    return re.sub(r"[^\r\n]+", lambda match: " " * len(match[0]), text)


def _templated_branches(text: str) -> tuple[tuple[str, tuple[tuple[int, int], ...]], ...]:
    """Enumerate up to 8 reachable branch variants preserving exact character offsets."""
    always: list[tuple[int, int]] = []
    groups: list[list[tuple[int, int]]] = []
    stack: list[tuple[list[tuple[int, int]], int, bool]] = []
    captures: list[tuple[str, int]] = []
    last = 0
    for tag in _tags(text):
        last = tag.end
        if not tag.closed or tag.broken:
            return ()
        if tag.kind == "#":
            always.append((tag.start, tag.end))
            continue
        if tag.kind == "raw":
            if _JINJA_TAG_OPEN.search(text, tag.body_start, tag.body_end):
                return ()
            always.extend(((tag.start, tag.body_start), (tag.body_end, tag.end)))
            continue
        if tag.kind != "%":
            continue
        word = tag.tokens[0].text if tag.tokens else ""
        if word in {"macro", "docs", "test", "snapshot", "materialization"} or (
                word == "set" and not any(t.text == "=" for t in tag.tokens)):
            captures.append((word, tag.start))
        elif captures:
            if word == "end" + captures[-1][0]:
                _, start = captures.pop()
                always.append((start, tag.end))
        elif word == "if":
            stack.append(([], tag.end, False))
        elif word in {"elif", "else", "endif"}:
            if not stack:
                return ()
            arms, start, has_else = stack.pop()
            arms.append((start, tag.start))
            if word == "endif":
                if not has_else:
                    arms.append((tag.start, tag.start))
                groups.append(arms)
            elif not has_else:
                stack.append((arms, tag.end, word == "else"))
            else:
                return ()
        elif word not in {"set", "do"}:
            return ()
        always.append((tag.start, tag.end))
    if stack or captures or _JINJA_TAG_OPEN.search(text, last):
        return ()
    total = 1
    for arms in groups:
        total *= len(arms)
        if total > 8:
            return ()
    variants: list[tuple[str, tuple[tuple[int, int], ...]]] = []
    seen_texts: set[str] = set()
    for selected in product(*groups) if groups else ((),):
        raw_hidden = always + [arm for arms, kept in zip(groups, selected) for arm in arms if arm != kept]
        merged: list[tuple[int, int]] = []
        for a, b in sorted(raw_hidden):
            if a >= b:
                continue
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        if not merged:
            if text not in seen_texts:
                seen_texts.add(text)
                variants.append((text, ()))
            continue
        chunks: list[str] = []
        pos = 0
        for a, b in merged:
            chunks.append(text[pos:a])
            chunks.append(_blank_lines(text[a:b]))
            pos = b
        chunks.append(text[pos:])
        branch_text = "".join(chunks)
        if branch_text not in seen_texts:
            seen_texts.add(branch_text)
            variants.append((branch_text, tuple(merged)))
    return tuple(variants)


@dataclass(frozen=True)
class _Relation:
    parts: tuple[str, ...]
    qualifier: str
    shape: _Shape
    bindings: dict[str, ColumnLineage | None]
    label: str = ''
    # A right-hand input can coalesce these fields with the visible left side; None means NATURAL.
    using: frozenset[str] | None = frozenset()


def _coalesced(hits: list[_Relation], name: str) -> bool:
    return len(hits) > 1 and all(r.using is None or name in r.using for r in islice(hits, 1, None))


class _ColumnRewrite:
    def __init__(self, incoming: Mapping[tuple[str, str], str],
                 target: tuple[ColumnDefinition, str, str] | None) -> None:
        self.incoming = incoming
        self.target = target
        self.sources: dict[str, set[str]] = {}
        for key, name in incoming:
            self.sources.setdefault(key, set()).add(name)
        self.names = set(incoming.values()) | {name for _, name in incoming}
        self.edits: list[tuple[int, int, str]] = []

    def new_name(self, field: ColumnLineage) -> str:
        source = field.name_from
        return self.incoming.get((source.key, source.column), '') if source is not None else ''

    def check_output(self, shape: _Shape, dialect: str) -> None:
        if not self.incoming:
            return
        names: set[str] = set()
        changed: set[str] = set()
        duplicates: set[str] = set()
        for field in shape.fields:
            new = self.new_name(field)
            name = new or field.column.name
            if dialect != 'postgres':
                name = name.lower()
            if name in names:
                duplicates.add(name)
            names.add(name)
            if new:
                changed.add(name)
        if changed and (not shape.complete or changed & duplicates):
            raise DbtError('The new name could collide with another output column. Use explicit, unique projections.')


def _shape(columns: tuple[ColumnDef, ...], label: str, *, key: str = "",
           complete: bool = False, star_safe: bool = True) -> _Shape:
    limited = len(columns) > _MAX_FIELDS
    if limited:
        columns, complete = columns[:_MAX_FIELDS], False
    fields = []
    for column in columns:
        origin = ColumnOrigin(key, label, column.name)
        fields.append(ColumnLineage(column, (origin,), name_from=origin if key else None))
    return _Shape(tuple(fields), complete, key, limited, star_safe=star_safe)


def _deduplicate(origins: Iterable[ColumnOrigin]) -> tuple[ColumnOrigin, ...]:
    seen: dict[ColumnOrigin, None] = {}
    for origin in origins:
        seen[origin] = None
        if len(seen) > 128:
            return ()
    return tuple(seen)


class _Analysis:
    def __init__(self, index: DbtIndex | None, dialect: str, schema: SchemaContext, *, native: bool = False,
                 document: bool = False) -> None:
        self.index, self.schema = index, schema
        self.document = document
        self.native = native
        dialect = dialect.lower()
        self.dialect = {"d1": "sqlite", "postgresql": "postgres"}.get(dialect, dialect)
        self.parser = Dialect.get_or_raise(self.dialect)
        self.resources: dict[str, _Shape] = {}
        self.field_resources: dict[str, _Shape] = {}
        self.field_tables: dict[str, _Shape] = {}
        self.collect_fields = True
        self.active: set[str] = set()
        self.physical_resources: dict[tuple[str, ...], list[DbtResource]] | None = None
        self.physical_shapes: dict[tuple[str, ...], tuple[_Shape, str, TableDef | None]] = {}
        self.upstream_count = self.upstream_chars = 0

    def key(self, name: str) -> str:
        return name if self.dialect == "postgres" else name.lower()

    def relation_parts(self, name: str) -> tuple[str, ...] | None:
        parts = relation_parts(name, dialect=self.dialect)
        return tuple(map(self.key, parts)) if parts else None

    def alias_table(self, parts: tuple[str, ...]) -> TableDef | None:
        return self.schema.visible_table(parts, self.dialect)

    def resources_at(self, parts: tuple[str, ...]):
        if self.physical_resources is None:
            self.physical_resources = {}
            if self.index is not None:
                for resource in self.index.resources.values():
                    if resource.relation and (identity := self.relation_parts(resource.relation)):
                        self.physical_resources.setdefault(identity, []).append(resource)
        return self.physical_resources.get(parts, ())

    def physical(self, sql_name: str, parts: tuple[str, ...], label: str) -> tuple[_Shape, str, TableDef | None]:
        if parts in self.physical_shapes:
            return self.physical_shapes[parts]
        table = self.schema.table_by_name(sql_name, dialect=self.dialect)
        canonical = self.relation_parts(table.name) if table is not None else parts
        matches = self.resources_at(canonical or ())
        active_match = len(matches) == 1 and matches[0].key in self.active
        if len(matches) == 1 and not active_match:
            resource = matches[0]
            result = self.resource(resource), resource.label, table
        elif table is not None:
            result = _shape(table.columns, table.name, complete=self.schema.has_complete_columns(table)), table.name, table
        else:
            result = _Shape(), label, None
        if not active_match:
            self.physical_shapes[parts] = result
        return result

    def missing_physical_source(self, table: TableDef | None, parts: tuple[str, ...]) -> MissingSource | None:
        if self.index is None or table is None or self.alias_table(parts) is not table:
            return None
        identity = relation_parts(table.name, dialect=self.dialect)
        if identity and len(identity) == 1 and self.schema.default_schema:
            identity = (self.schema.default_schema, identity[0])
        if not identity or len(identity) != 2 or identity[0] == 'pg_temp' or re.fullmatch(r'pg_temp_\d+', identity[0]):
            return None
        if self.resources_at(tuple(map(self.key, identity))) or not self.index.missing_source(*identity):
            return None
        return MissingSource(*identity, physical=True)

    def enrich(self, shape: _Shape, declarations: tuple[ColumnDef, ...]) -> _Shape:
        by_name = {self.key(col.name): col for col in declarations}
        fields = []
        for field in shape.fields:
            column = field.column
            declared = by_name.get(self.key(column.name), _ABSENT)
            fields.append(replace(field, column=ColumnDef(column.name, column.type or declared.type,
                                                          declared.doc or column.doc)))
        return replace(shape, fields=tuple(fields))

    def enrich_types(self, shape: _Shape, table: TableDef) -> _Shape:
        by_name = {self.key(col.name): col for col in table.columns}
        fields = []
        for field in shape.fields:
            column = field.column
            physical = by_name.get(self.key(column.name))
            if physical is not None and not column.type and physical.type:
                field = replace(field, column=replace(column, type=physical.type))
            fields.append(field)
        return replace(shape, fields=tuple(fields))

    def catalog_table(self, resource: DbtResource, *, exact: bool = False) -> tuple[TableDef | None, bool]:
        if resource.relation:
            if exact:
                identity = self.relation_parts(resource.relation)
                table = self.alias_table(identity) if identity else None
            else:
                table = self.schema.table_by_name(resource.relation, dialect=self.dialect)
            if table is not None:
                proven = (
                    not resource.path.lower().endswith(".sql")
                    or self.index is None
                    or self.index.artifact_matches(resource)
                )
                return table, proven
        if resource.artifact_relation:
            identity = self.relation_parts(resource.artifact_relation)
            table = self.alias_table(identity) if identity else None
            proven = table is not None and (self.index is not None and self.index.artifact_matches(resource))
            return table, proven
        return None, False

    def resource(self, resource: DbtResource) -> _Shape:
        if resource.key in self.resources:
            return self.resources[resource.key]
        if resource.key in self.active:
            return _Shape()
        declared = resource.columns
        projected = _Shape()
        inspected: list[_Shape] = []
        is_sql = resource.path.lower().endswith(".sql")
        if (self.index is not None and is_sql
                and len(self.active) < _MAX_DEPTH and self.upstream_count < _MAX_UPSTREAM
                and self.upstream_chars < _MAX_UPSTREAM_CHARS):
            try:
                text = self.index.read(resource.path)
            except DbtError:
                pass
            else:
                self.upstream_count += 1
                self.upstream_chars += len(text)
                if len(text) <= _MAX_CHARS and self.upstream_chars <= _MAX_UPSTREAM_CHARS:
                    self.active.add(resource.key)
                    try:
                        projected, _ = self.sql(text, package=resource.package, project=True, inspected=inspected)
                    finally:
                        self.active.remove(resource.key)
        projected = self.enrich(projected, declared)
        star_safe = projected.star_safe
        if not is_sql:
            catalog, _ = self.catalog_table(resource, exact=False)
            if catalog is not None and not resource.columns_complete:
                projected = self.enrich(_shape(catalog.columns, resource.label,
                                              complete=self.schema.has_complete_columns(catalog)), declared)
                star_safe = projected.star_safe
        elif not self.document and self.collect_fields:
            catalog, proven = self.catalog_table(resource, exact=True)
            if catalog is not None:
                if projected.complete:
                    if proven:
                        projected = self.enrich_types(projected, catalog)
                elif not resource.columns_complete:
                    if proven:
                        projected = self.enrich(_shape(catalog.columns, resource.label,
                                                      complete=self.schema.has_complete_columns(catalog),
                                                      star_safe=False), declared)
                        star_safe = False
                    else:
                        existing = {self.key(field.column.name) for field in projected.fields}
                        extra = tuple(
                            ColumnLineage(col, (ColumnOrigin(resource.key, resource.label, col.name),))
                            for col in catalog.columns if self.key(col.name) not in existing
                        )
                        projected = self.enrich(replace(projected, fields=projected.fields + extra,
                                                        complete=False, star_safe=False), declared)
                        star_safe = False
        columns = tuple(field.column for field in projected.fields)
        if not projected.complete:
            names = {self.key(col.name) for col in columns}
            columns += tuple(col for col in declared if self.key(col.name) not in names)
        complete = projected.complete or resource.columns_complete
        result = _shape(columns, resource.label, key=resource.key, complete=complete)
        if not star_safe:
            result = replace(result, star_safe=False)
        if projected.limited:
            result = replace(result, complete=False, limited=True)
        if self.collect_fields:
            # Value evidence crosses the model boundary; the rename edge above
            # still stops at the referenced model's own output column.
            proof = self.enrich(inspected[0], declared) if len(inspected) == 1 else _Shape()
            if not (self.document and resource.kind == 'model'):
                exact, proven = self.catalog_table(resource, exact=True)
                if exact is not None:
                    if proof.complete:
                        if proven:
                            proof = self.enrich_types(proof, exact)
                    elif proven:
                        proof = self.enrich(_shape(exact.columns, exact.name,
                                                  complete=self.schema.has_complete_columns(exact),
                                                  star_safe=not is_sql), declared)
                    elif not proof.fields:
                        proof = self.enrich(_shape(exact.columns, exact.name,
                                                  complete=False, star_safe=False), declared)
            proven_fields = list(proof.fields)
            if not proof.complete:
                names = {self.key(f.column.name) for f in proven_fields}
                proven_fields.extend(islice((_FieldEvidence(col, (), partial=resource.kind == 'model', declared_only=True) for col in declared
                                      if self.key(col.name) not in names), _MAX_FIELDS + 1 - len(proven_fields)))
            evidence = []
            for upstream in proven_fields[:_MAX_FIELDS]:
                origin = ColumnOrigin(resource.key, resource.label, upstream.column.name)
                origins = _deduplicate((origin, *upstream.origins))
                evidence.append(_FieldEvidence(upstream.column, origins or (origin,),
                                               kind=getattr(upstream, 'kind', 'Field'),
                                               partial=not origins or getattr(upstream, 'partial', False),
                                               declared_only=getattr(upstream, 'declared_only', False)))
            self.field_resources[resource.key] = _Shape(tuple(evidence), (proof.complete or resource.columns_complete)
                                                       and len(proven_fields) <= _MAX_FIELDS, resource.key,
                                                       star_safe=proof.star_safe)
        self.resources[resource.key] = result
        return result

    def _templated_shadow(self, branch_text: str, package: str | None,
                          own_resource: DbtResource | None) -> _Shadow | None:
        tags = tuple(_tags(branch_text))
        if not tags:
            shadow = _Shadow(branch_text)
            shadow.append(0, len(branch_text))
            return shadow
        parts: list[str] = []
        pos = 0
        for tag in tags:
            if not tag.closed or tag.broken or tag.kind != "{":
                return None
            parts.extend((branch_text[pos:tag.start], "x" * (tag.end - tag.start)))
            pos = tag.end
        parts.append(branch_text[pos:])
        try:
            probe = lex_sql("".join(parts), dialect=self.dialect)
        except SqlError:
            return None
        shadow = _Shadow(branch_text)
        occupied = set(re.findall(r"__datapug_relation_([0-9]+)_", branch_text.lower()))
        family = 0
        while str(family) in occupied:
            family += 1
        prefix = f"__datapug_relation_{family}_"
        shadow.synthetic_prefix = prefix
        pos = 0
        tok_idx = 0
        for tag in tags:
            shadow.append(pos, tag.start)
            while tok_idx < len(probe) and probe[tok_idx].end <= tag.start:
                tok_idx += 1
            token = probe[tok_idx] if tok_idx < len(probe) else None
            if token is not None and token.kind in {"string", "dollar_string", "comment"}:
                shadow.append(tag.start, tag.end, _blank_lines(branch_text[tag.start:tag.end]))
            elif token is not None and token.kind == "quoted_identifier":
                shadow.append(tag.start, tag.end, "x" * (tag.end - tag.start))
            else:
                words = [t.text for t in tag.tokens]
                if _tag_call(words, "config"):
                    shadow.append(tag.start, tag.end, _blank_lines(branch_text[tag.start:tag.end]))
                else:
                    call = next((c for c in _calls((tag,)) if c.standalone and not c.dynamic), None)
                    if call is not None:
                        resource = (self.index.resolve(call.kind, call.args, call.kwargs, package=package)
                                    if self.index is not None else None)
                        symbol = f"{prefix}{len(shadow.refs)}"
                        authored = branch_text[call.start:call.end]
                        insight = (_relation_insight(call.start, call.end, resource.label, resource.columns, resource.key)
                                   if resource is not None else Insight(call.start, call.end, authored))
                        shadow.refs[symbol] = (resource, insight)
                        shadow.append(tag.start, tag.end, symbol)
                    elif words == ["this"]:
                        symbol = f"{prefix}{len(shadow.refs)}"
                        shadow.refs[symbol] = (None, Insight(tag.start, tag.end, branch_text[tag.start:tag.end]))
                        if own_resource is not None:
                            exact, proven = self.catalog_table(own_resource, exact=True)
                            if exact is not None and proven:
                                shadow.this_tables[symbol] = exact
                        shadow.append(tag.start, tag.end, symbol)
                    else:
                        shadow.append(tag.start, tag.end, " (NULL) ")
            pos = tag.end
        shadow.append(pos, len(branch_text))
        return shadow

    def _check_templated_bindings(
        self, text: str, package: str | None, own_resource: DbtResource | None,
        problems: list[Diagnostic], hovers: list[Insight], warnings: _Warnings | None,
    ) -> bool:
        branches = _templated_branches(text)
        if not branches:
            return False
        parser = _editor_parser(self.parser.parser_class)(dialect=self.parser)
        branch_records: list[tuple[
            tuple[tuple[int, int], ...],
            list[tuple[int, int]],
            dict[tuple[int, int, str, str, str], Diagnostic],
            dict[tuple[int, int], Insight],
        ]] = []
        any_relations = False
        for branch_text, hidden in branches:
            bshadow = self._templated_shadow(branch_text, package, own_resource)
            if bshadow is None:
                return False
            bsql = bshadow.text
            try:
                lexed = lex_sql(bsql, dialect=self.dialect)
            except SqlError:
                return False
            native = tuple(t for t in lexed if t.kind not in {"whitespace", "comment"})
            if not native or len(native) > _MAX_TOKENS:
                return False
            parsed_spans: list[tuple[int, int]] = []
            bproblems: dict[tuple[int, int, str, str, str], Diagnostic] = {}
            bhovers: dict[tuple[int, int], Insight] = {}
            cte_ends = _cte_ends(native) if any(t.kind == "word" and t.text.upper() == "WITH" for t in native) else {}
            for start, stop, _, mode, _ in _command_chunks(bsql, native, self.dialect):
                if mode != "parse":
                    continue
                begin, end = native[start].start, native[stop - 1].end
                if _unmatched_parenthesis(native, start, stop):
                    continue
                if self.dialect == "postgres" and any(
                    native[j].text.upper() == "RETURNING" and native[j + 1].text.upper() == "WITH"
                    and native[j + 2].text == "(" for j in range(start, stop - 2)
                ):
                    continue
                try:
                    chunk = self.parser.tokenize(bsql[begin:end])
                    if not chunk:
                        continue
                    for token in chunk:
                        token.start += begin
                        token.end += begin
                    if _list_syntax(chunk, self.dialect) is not None:
                        continue
                    parsed = parser.parse(chunk, bsql)
                except (ParseError, TokenError, _OpaqueCommand, RecursionError):
                    continue
                if len(parsed) != 1 or parsed[0] is None:
                    continue
                statement = parsed[0]
                if isinstance(statement, exp.Create):
                    body = statement.args.get("expression")
                    if not isinstance(body, exp.Query):
                        continue
                    statement = body
                if not isinstance(statement, exp.Query):
                    continue
                derived_spans = _derived_spans(chunk)
                local_warnings = _Warnings(text)
                local_hovers: list[Insight] = []
                query = _Projection(self, bshadow, local_hovers, None, None, None,
                                    local_warnings, cte_ends, derived_spans, templated=True)
                field_query = _FieldProjection(self, bshadow, None, None, None, None, None, cte_ends, derived_spans)
                field_query.insights = local_hovers
                binding_problems: list[Diagnostic] = []
                field_query.binding_problems = binding_problems
                try:
                    query.analyze(statement, field_query)
                except (OptimizeError, RecursionError):
                    continue
                stmt_has_relations = any(field_query.binding_inputs.values())
                if not stmt_has_relations:
                    continue
                any_relations = True
                parsed_spans.append(bshadow.span(begin, end))
                for diag in binding_problems:
                    bproblems[(diag.start, diag.end, diag.message, diag.source, diag.severity)] = diag
                for diag in local_warnings.items:
                    bproblems[(diag.start, diag.end, diag.message, diag.source, diag.severity)] = diag
                for item in local_hovers:
                    if item.column_reference_start is not None:
                        bhovers.setdefault((item.start, item.end), item)
            branch_records.append((hidden, parsed_spans, bproblems, bhovers))

        if not any_relations or not branch_records:
            return False

        def visible_in(start: int, end: int, hidden: tuple[tuple[int, int], ...]) -> bool:
            return not any(h_start < end and start < h_end for h_start, h_end in hidden)

        def covered_by(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
            return any(p_start <= start and end <= p_end for p_start, p_end in spans)

        existing_diag_spans = {(d.start, d.end) for d in problems}
        existing_hover_starts = {h.start for h in hovers if h.column_reference_start is not None}
        all_diag_keys: dict[tuple[int, int, str, str, str], Diagnostic] = {}
        all_hover_spans: dict[tuple[int, int], Insight] = {}
        for _, _, bproblems, bhovers in branch_records:
            all_diag_keys.update(bproblems)
            for span_key, item in bhovers.items():
                all_hover_spans.setdefault(span_key, item)

        added = False
        for key, diag in all_diag_keys.items():
            start, end = diag.start, diag.end
            if (start, end) in existing_diag_spans:
                continue
            relevant = [rec for rec in branch_records if visible_in(start, end, rec[0])]
            if relevant and all(covered_by(start, end, rec[1]) and key in rec[2] for rec in relevant):
                if diag.severity == "warning" and warnings is not None:
                    warnings.add(start, end, diag.message, diag.source)
                else:
                    problems.append(diag)
                existing_diag_spans.add((start, end))
                added = True

        for span_key, item in all_hover_spans.items():
            start, end = span_key
            if start in existing_hover_starts:
                continue
            relevant = [rec for rec in branch_records if visible_in(start, end, rec[0])]
            if relevant and all(
                covered_by(start, end, rec[1]) and (other := rec[3].get(span_key)) is not None
                and other.title == item.title and other.note == item.note
                for rec in relevant
            ):
                hovers.append(item)
                existing_hover_starts.add(start)
                added = True

        return added

    def _call_hovers(self, calls: list[tuple[DbtCall, Insight]]) -> Iterator[Insight]:
        """Resolve the literal itself, independently of any enclosing SQL or branch."""
        for call, hint in calls:
            if self.index is not None and hint.resource_key:
                resource = self.index.resources[hint.resource_key]
                shape = self.resource(resource)
                fields = tuple(f.column for f in shape.fields) or resource.columns
                note = f"Preview limited to {_MAX_FIELDS} fields." if shape.limited else ""
                hint = _relation_insight(call.start, call.end, resource.label, fields, resource.key, note)
                if call.standalone:
                    yield replace(hint, start=call.tag_start, end=call.tag_end)
            yield hint

    def _qualified_hovers(self, shadow: _Shadow, tokens: tuple[NativeToken, ...], hovers: list[Insight]) -> None:
        """Fill missing relation previews only. Never use lexical matches as scope or edit evidence."""
        text = shadow.original
        if '.' not in text or not (self.schema.tables or self.index):
            return
        if shadow.opaque:
            # The parser hides entire blocks, including their SQL. Mask only tags
            # for this scan, retaining newlines, SQL quoting and authored offsets.
            parts = []
            pos = 0
            for tag in _tags(text):
                parts.extend((text[pos:tag.start], _blank_lines(text[tag.start:tag.end])))
                pos = tag.end
            if _JINJA_TAG_OPEN.search(text, pos):
                return
            parts.append(text[pos:])
            tokens = tuple(t for t in lex_sql(''.join(parts), dialect=self.dialect, allow_incomplete=True)
                           if t.kind not in {'whitespace', 'comment'})
            if len(tokens) > _MAX_TOKENS:
                return
        known = {(h.start, h.end) for h in hovers}
        sites = set(_relation_sites(tokens, dialect=self.dialect))
        for i, token in enumerate(tokens):
            if token.kind not in {'word', 'quoted_identifier'} or i + 2 >= len(tokens) or tokens[i + 1].text != '.':
                continue
            # A broken query head or unmatched '(' can leave a FROM/JOIN without a query frame.
            if i not in sites and i and tokens[i - 1].text != ';' and not (
                    tokens[i - 1].kind == 'word' and tokens[i - 1].text.upper() in {'FROM', 'JOIN', 'TABLE', 'UPDATE', 'INTO'}):
                continue
            stop = _relation_end(tokens, i)
            if stop == i + 1 or stop < len(tokens) and tokens[stop].text in {'(', '.'}:
                continue
            start, end = token.start, tokens[stop - 1].end
            if not shadow.opaque:
                start, end = shadow.span(start, end)
            if (start, end) in known:
                continue
            name = text[start:end]
            identity = self.relation_parts(name)
            if not identity or len(identity) not in {2, 3}:
                continue
            shape, label, _ = self.physical(name, identity, name)
            if shape.fields:
                note = f"Preview limited to {_MAX_FIELDS} fields." if shape.limited else ""
                hovers.append(_relation_insight(start, end, label, tuple(f.column for f in shape.fields),
                                                shape.resource_key, note))

    def sql(self, text: str, *, package: str | None = None, warnings: _Warnings | None = None,
            rewrite: _ColumnRewrite | None = None, project: bool = False,
            inspected: list[_Shape] | None = None,
            own_resource: DbtResource | None = None) -> tuple[_Shape, DbtAnalysis]:
        present = warnings is not None
        if self.native and not project:
            shadow = _Shadow(text)
            shadow.append(0, len(text))
            calls, error = [], None
        else:
            shadow, calls, error = _shadow_sql(self.index, text, package, warnings)
        if shadow is None or (shadow.opaque and not present):
            if rewrite is not None:
                raise DbtError('Cannot verify column bindings in dynamic or invalid Jinja.')
            return _Shape(), DbtAnalysis(diagnostics=(error,) if error and present else (),
                                         hovers=tuple(self._call_hovers(calls)),
                                         coverage_note="Not analyzed: opaque Jinja prevents offline SQL inspection.")
        if rewrite is not None and shadow.configs:
            names = {name.lower() for name in rewrite.names}
            if rewrite.target:
                names.update(name.lower() for name in rewrite.target[1:])
            if any(names.intersection(re.findall(r'\w+', text[start:end].lower())) for start, end in shadow.configs):
                raise DbtError('An inline dbt config may name this column; move it to properties or update it manually.')
        sql = shadow.text
        if not sql.strip():
            if rewrite is not None:
                raise DbtError('Expected one authored SELECT query.')
            return _Shape(), DbtAnalysis(hovers=tuple(self._call_hovers(calls)),
                                         coverage_note="Not analyzed: no SQL statement.")
        problems: list[Diagnostic] = [error] if error and present else []
        invalid_sql = bool(shadow.opaque)
        unfinished = False
        try:
            lexed = lex_sql(sql, dialect=self.dialect)
        except SqlError as exc:
            if rewrite is not None:
                raise DbtError('Cannot verify column bindings in invalid SQL.') from None
            if not present or exc.span is None:
                return _Shape(), DbtAnalysis(coverage_note="Not analyzed: SQL lexer could not inspect this draft.")
            start, end = exc.span
            lexed = lex_sql(sql[:start], dialect=self.dialect)
            last_boundary = 0
            if shadow.opaque:
                for span in statement_spans(lexed, dialect=self.dialect):
                    if span.terminator is not None:
                        last_boundary = lexed[span.terminator].end
            if bisect_right(shadow.opaque, start) == bisect_right(shadow.opaque, last_boundary):
                problems.append(_problem(text, *shadow.span(start, end),
                                         ('Offline syntax check: ' if self.native else '') + str(exc), 'SQL'))
            invalid_sql = unfinished = True
        native = tuple(t for t in lexed if t.kind not in {'whitespace', 'comment'})
        if len(native) > _MAX_TOKENS:
            if rewrite is not None:
                raise DbtError('SQL exceeds the column analysis limit.')
            return _Shape(), DbtAnalysis(diagnostics=tuple(problems), hovers=tuple(self._call_hovers(calls)),
                                         coverage_note="Not analyzed: SQL exceeds the offline token limit.")
        standalone = not invalid_sql and not any(t.text == ';' for t in native[:-1])
        commands: list[tuple[exp.Expr, list[Token], bool]] = []
        parser = _editor_parser(self.parser.parser_class)(dialect=self.parser)
        for start, stop, terminated, mode, split_kind in _command_chunks(sql, native, self.dialect):
            if split_kind:
                invalid_sql = True  # Never derive a model shape or edits from unseparated statements.
                standalone = False
                if split_kind == 'continued' and not self.native and present:
                    problems.append(_problem(
                        text, *shadow.span(native[start].start, native[start].end),
                        "Expected ';' before this statement.", 'SQL',
                    ))
            if mode != 'parse':
                invalid_sql = True  # Never derive a model shape or edits from only part of a script.
                if mode == 'opaque':
                    continue
            begin, end = native[start].start, native[stop - 1].end
            if unfinished and not terminated:
                continue
            i = bisect_right(shadow.opaque, end - 1)
            if i and shadow.opaque[i - 1] >= begin:
                continue
            if bad := _unmatched_parenthesis(native, start, stop):
                if rewrite is not None:
                    raise DbtError('Cannot verify column bindings in invalid SQL.')
                if present:
                    message = "Expected ')' to close this '('." if bad.text == '(' else "Unexpected closing ')'."
                    a, b = shadow.span(bad.start, bad.end)
                    problem = _problem(text, a, b, ('Offline syntax check: ' if self.native else '') + message, 'SQL')
                    if (bad.text == ')' and text[a:b] == ')' and bad.end == end
                            and not shadow.opaque and not unfinished):
                        problem = replace(problem, replacement='')
                    problems.append(problem)
                invalid_sql = True
                continue
            if mode != 'parse':
                continue
            if self.dialect == 'postgres' and any(
                native[j].text.upper() == 'RETURNING' and native[j + 1].text.upper() == 'WITH'
                and native[j + 2].text == '(' for j in range(start, stop - 2)
            ):
                invalid_sql = True
                continue  # PostgreSQL 18 transition aliases are not in this parser's grammar.
            chunk: list[Token] = []
            try:
                chunk = self.parser.tokenize(sql[begin:end])
                if not chunk:
                    continue
                for token in chunk:
                    token.start += begin
                    token.end += begin
                issue = _list_syntax(chunk, self.dialect)
                parsed = [] if issue else parser.parse(chunk, sql)
                if len(parsed) == 1 and isinstance(update := parsed[0], exp.Update) and not update.expressions:
                    issue = chunk[-1], 'Expected a SET assignment for UPDATE.'
                if issue is not None:
                    token, message = issue
                    if rewrite is not None:
                        raise DbtError('Cannot verify column bindings in invalid SQL.')
                    if present:
                        problems.append(_problem(text, *shadow.span(token.start, token.end + 1),
                                                 ('Offline syntax check: ' if self.native else '') + message, 'SQL'))
                    invalid_sql = True
                    continue
                if len(parsed) == 1 and parsed[0] is not None:
                    commands.append((parsed[0], chunk, True))
            except ParseError as exc:
                if rewrite is not None:
                    raise DbtError('Cannot verify column bindings in invalid SQL.') from None
                invalid_sql = True
                if present:
                    problems.extend(_sql_problems(text, shadow, chunk, exc, native=self.native))
                    if (preview := _unfinished_preview(parser, chunk, sql, exc)) is not None:
                        commands.append((preview, chunk, False))
            except (TokenError, _OpaqueCommand, RecursionError):
                # The native lexer accepted it, but this grammar cannot inspect it safely.
                invalid_sql = True
                if rewrite is not None:
                    raise DbtError('Cannot verify column bindings in unsupported SQL.') from None
        if rewrite is not None and (not standalone or len(commands) != 1 or not isinstance(commands[0][0], exp.Query)):
            raise DbtError('Expected one authored SELECT query.')

        results: list[_Shape] = []
        limited_bindings = False
        stars: list[StarExpansion] = []
        uses: list[ColumnUse] = []
        hovers: list[Insight] = []
        cte_ends = _cte_ends(native) if present and any(t.kind == 'word' and t.text.upper() == 'WITH' for t in native) else {}
        for statement, tokens, original in commands:
            if present and original:
                for start, end, message in projection_problems(statement, self.dialect):
                    problems.append(_problem(text, *shadow.span(start, end), message, 'SQL'))
            wrapped = isinstance(statement, exp.Create)
            if wrapped:
                body = statement.args.get('expression')
                if not isinstance(body, exp.Query):
                    continue
                statement = body
            dml = isinstance(statement, _DML)
            if dml and original and present:
                for start, end, message in dml_binding_problems(statement, self.dialect, self.schema):
                    problems.append(_problem(text, *shadow.span(start, end), message, 'SQL'))
            if not isinstance(statement, exp.Query) and not (dml and (cte_ends or present)):
                continue
            feedback = present and not (dml or wrapped or invalid_sql)
            if warnings is not None and not self.native and original and not dml:
                for warning in call_warnings([statement], tokens, dialect=self.dialect, routines=self.schema.routines):
                    warnings.add(*shadow.span(warning.start, warning.end), warning.message)
            derived_spans = _derived_spans(tokens) if present else {}
            query = _Projection(self, shadow, hovers if present else None, stars if feedback else None,
                                uses if feedback else None, rewrite,
                                warnings if present and original and not dml else None, cte_ends, derived_spans)
            field_query = None
            binding_problems: list[Diagnostic] = []
            if self.collect_fields and not dml and (present or inspected is not None):
                field_query = _FieldProjection(self, shadow, None, None, None, None, None, cte_ends, derived_spans)
                field_query.insights = hovers if present else None
                if original and (present or self.document):
                    field_query.binding_problems = binding_problems
            try:
                result = query.analyze(statement, field_query)
                limited_bindings |= result.limited
                incomplete = bool(binding_problems) or query.unverified_input or (
                    field_query is not None and field_query.unverified_input)
                # Rename tracks the identity of authored output names, not the provenance
                # of their values. Its independent binding checks still guard every edit.
                if incomplete and self.collect_fields:
                    result = replace(result, complete=False)
                problems.extend(binding_problems)
                if inspected is not None and field_query is not None and standalone and not wrapped and original:
                    proof = field_query.outputs.get(id(statement.unnest()), _Shape())
                    inspected.append(replace(proof, complete=False) if incomplete else proof)
            except (OptimizeError, RecursionError):
                if rewrite is not None:
                    raise DbtError('Could not resolve SQL scopes safely.') from None
                result = _Shape()
                limited_bindings = True
            if not dml and not wrapped and not invalid_sql:
                results.append(result)
        templated_checked = False
        if (present and rewrite is None and not self.native and not self.document
                and shadow.opaque and error is None):
            templated_checked = self._check_templated_bindings(
                text, package, own_resource, problems, hovers, warnings)
        if invalid_sql:
            # Recovery is for inspection, never for lineage or edits.
            hovers = [h for h in hovers if h.column_reference_start is not None or h.alias or h.definition]
        if present:
            self._qualified_hovers(shadow, native, hovers)
            hovers.extend(self._call_hovers(calls))
        coverage = ''
        if shadow.opaque:
            if templated_checked and not commands:
                coverage = 'Partial: opaque Jinja hides parts of this query; column bindings checked offline.'
            else:
                coverage = ('Partial: ' if commands else 'Not analyzed: ') + 'opaque Jinja hides SQL from offline checks.'
        elif invalid_sql:
            coverage = ('Partial: some SQL could not be inspected offline.' if commands or problems else
                        'Not analyzed: statement not supported by offline checks.')
        elif not commands:
            coverage = 'Not analyzed: no SQL statement.'
        elif limited_bindings:
            coverage = 'Partial: SQL scopes or fields exceed offline binding limits.'
        return (results[0] if len(results) == 1 else _Shape(),
                DbtAnalysis(diagnostics=tuple(problems), coverage_note=coverage,
                            hovers=tuple(sorted(set(hovers), key=lambda item: (item.start, item.end, item.text)))
                            if present else (), stars=tuple(sorted(stars, key=lambda item: item.start)),
                            uses=tuple(sorted(set(uses), key=lambda item: (item.start, item.end, item.source.key,
                                                                         item.source.column)))))


class _OpaqueCommand(Exception):
    pass


@cache
def _editor_parser(parser_class: type[SqlParser]) -> type[SqlParser]:
    # SQLGlot's generic Command fallback logs authored text. Decline it locally;
    # do not change the process-wide logger or other users of this dialect.
    def reject_command(self: SqlParser) -> None:
        raise _OpaqueCommand

    def positioned_expression(self: SqlParser) -> exp.Expr | None:
        start = self._curr.start
        item = parser_class._parse_expression(self)
        if item is not None and not isinstance(item, exp.Column) and item.meta_get('start') is None:
            # Width checks need a site even for NULL and arithmetic, which have
            # no token metadata. Never treat a whole expression as a binding/edit span.
            item.meta['width_span'] = (start, self._prev.end + 1)
        return item

    return type('EditorParser', (parser_class,), {'_warn_unsupported': reject_command,
                                                 '_parse_expression': positioned_expression})


def _query_head(tokens: tuple[NativeToken, ...], start: int, stop: int, dialect: str) -> bool:
    head = tokens[start].text.upper()
    if head in {'SELECT', 'WITH', 'VALUES', '(', 'TABLE', 'INSERT', 'UPDATE', 'DELETE', 'MERGE'}:
        return True
    if dialect == 'duckdb' and head == 'FROM':
        return True
    if head != 'CREATE':
        return False
    i = start + 1
    if i + 1 < stop and tokens[i].text.upper() == 'OR' and tokens[i + 1].text.upper() == 'REPLACE':
        i += 2
    if i < stop and tokens[i].text.upper() in {'TEMP', 'TEMPORARY', 'UNLOGGED', 'MATERIALIZED'}:
        i += 1
    if i >= stop or tokens[i].text.upper() not in {'VIEW', 'TABLE'}:
        return False
    depth = 0
    for j in range(i + 1, stop - 1):
        word = tokens[j].text.upper()
        if word == 'AS' and not depth:
            return tokens[j + 1].text.upper() in {'SELECT', 'WITH', 'VALUES', '(', 'TABLE', 'FROM'}
        depth += (word == '(') - (word == ')')
    return False


def _indivisible_command(tokens: tuple[NativeToken, ...], start: int, stop: int, dialect: str) -> bool:
    head = tokens[start].text.upper() if start < stop and tokens[start].kind == 'word' else ''
    if head != 'CREATE':
        return False
    i = start + 1
    if i + 1 < stop and tokens[i].text.upper() == 'OR' and tokens[i + 1].text.upper() == 'REPLACE':
        i += 2
    while i < stop and tokens[i].text.upper() in {'TEMP', 'TEMPORARY', 'UNLOGGED', 'CONSTRAINT', 'EVENT'}:
        i += 1
    return i < stop and tokens[i].text.upper() in {'FUNCTION', 'PROCEDURE', 'TRIGGER', 'RULE', 'MACRO'}


def _command_chunks(
    sql: str, tokens: tuple[NativeToken, ...], dialect: str,
) -> Iterator[tuple[int, int, bool, str, str]]:
    """Token range, terminated flag, inspection mode (parse, delimiters, opaque), and implicit-split role."""
    for span in statement_spans(tokens, dialect=dialect):
        if _indivisible_command(tokens, span.head, span.stop, dialect):
            yield span.head, span.stop, span.terminator is not None, 'opaque', ''
            continue
        start = span.head
        while start < span.stop:
            if tokens[start].text == ';':
                start += 1
                continue
            if start > span.head and _indivisible_command(tokens, start, span.stop, dialect):
                tail = next(iter(statement_spans(tokens[start:span.stop], dialect=dialect)), None)
                if tail is None or tail.terminator is None:
                    yield start, span.stop, span.terminator is not None, 'opaque', ''
                    break
                yield start, start + tail.stop, True, 'opaque', ''
                start += tail.terminator + 1
                continue
            # Neither a query nor an ordinary table definition can contain a bare
            # semicolon. Recover subsequent commands after an unmatched '('.
            stop = next((i for i in range(start, span.stop) if tokens[i].text == ';'), span.stop)
            if stop > start:
                seg_terminated = stop < span.stop or span.terminator is not None
                pieces = split_tolerant_statements(sql, tokens, start, stop, dialect=dialect, split_unclosed_cte=True)
                implicit = len(pieces) > 1
                for idx, (p_start, p_stop) in enumerate(pieces):
                    p_terminated = seg_terminated or idx + 1 < len(pieces)
                    inspectable = _query_head(tokens, p_start, p_stop, dialect)
                    head = tokens[p_start].text.upper()
                    simple_ddl = (head in {'ALTER', 'CREATE', 'DROP'} and p_start + 1 < p_stop
                                  and tokens[p_start + 1].text.upper() in {'TABLE', 'VIEW', 'INDEX'})
                    mode = 'parse' if inspectable else 'delimiters' if simple_ddl else 'opaque'
                    split_kind = '' if not implicit else ('first' if idx == 0 else 'continued')
                    yield p_start, p_stop, p_terminated, mode, split_kind
            start = stop + 1


def _unmatched_parenthesis(tokens: tuple[NativeToken, ...], start: int, stop: int) -> NativeToken | None:
    openings: list[NativeToken] = []
    for i in range(start, stop):
        token = tokens[i]
        if token.text == '(':
            openings.append(token)
        elif token.text == ')':
            if not openings:
                return token
            openings.pop()
    return openings[-1] if openings else None


def _list_syntax(tokens: list[Token], dialect: str) -> tuple[Token, str] | None:
    depth = 0
    targets: set[int] = set()
    for i, token in enumerate(tokens):
        kind = token.token_type
        if kind == TokenType.GROUP_BY and (i + 1 == len(tokens) or tokens[i + 1].token_type in {
            TokenType.HAVING, TokenType.ORDER_BY, TokenType.R_PAREN,
        }):
            return token, 'Expected a grouping expression after GROUP BY.'
        # SQLite permits an empty IN list. A qualified name such as schema.in()
        # can be a function call rather than a membership test in PostgreSQL.
        if (kind == TokenType.IN and dialect in {'duckdb', 'postgres'} and i and i + 2 < len(tokens)
                and tokens[i - 1].token_type != TokenType.DOT
                and tokens[i + 1].token_type == TokenType.L_PAREN
                and tokens[i + 2].token_type == TokenType.R_PAREN):
            return tokens[i + 2], 'Expected an expression or query in the IN list.'
        if kind == TokenType.L_PAREN:
            depth += 1
        elif kind == TokenType.R_PAREN:
            targets.discard(depth)
            depth -= 1
        if kind == TokenType.COMMA and depth in targets:
            following = tokens[i + 1].token_type if i + 1 < len(tokens) else None
            if following == TokenType.COMMA:
                return tokens[i + 1], 'Expected a select-list expression between the commas.'
            if dialect != 'duckdb' and following in {None, TokenType.FROM, TokenType.R_PAREN}:
                return token, 'Expected a select-list expression after the comma.'
        if dialect == 'postgres' and kind == TokenType.COMMA and depth and i and i + 1 < len(tokens) and (
            tokens[i - 1].token_type in {TokenType.L_PAREN, TokenType.COMMA} or tokens[i + 1].token_type == TokenType.R_PAREN
        ):
            return token, 'Expected an expression in the comma-separated list.'
        if kind in _CLAUSE_AFTER_DOT and (not i or tokens[i - 1].token_type != TokenType.DOT):
            targets.discard(depth)
        if kind != TokenType.SELECT or (i and tokens[i - 1].token_type in {TokenType.DOT, TokenType.ALIAS}):
            continue
        targets.add(depth)
        j = i + 1
        if j < len(tokens) and tokens[j].token_type in {TokenType.DISTINCT, TokenType.ALL}:
            j += 1
        if j < len(tokens) and tokens[j].token_type == TokenType.COMMA:
            return tokens[j], 'Expected a select-list expression before the comma.'
        if dialect != 'postgres' and (j == len(tokens) or tokens[j].token_type in {TokenType.FROM, TokenType.R_PAREN}):
            return token, 'Expected a select-list expression after SELECT.'
    return None


_CLAUSE_AFTER_DOT = {
    TokenType.WHERE, TokenType.FROM, TokenType.JOIN, TokenType.GROUP_BY, TokenType.HAVING,
    TokenType.ORDER_BY, TokenType.LIMIT, TokenType.OFFSET, TokenType.QUALIFY,
    TokenType.UNION, TokenType.INTERSECT, TokenType.EXCEPT,
}


def _unfinished_qualifier(tokens: list[Token], at: int, description: str) -> tuple[Token, Token] | None:
    if description == f"Required keyword: 'this' missing for {exp.Column}":
        # At EOF SQLGlot points back to the dot; at a delimiter it points ahead.
        if at == len(tokens) - 1 and tokens[at].token_type == TokenType.DOT:
            dot = at
        elif tokens[at].token_type in {TokenType.COMMA, TokenType.R_PAREN}:
            dot = at - 1
        else:
            return None
    elif description in {"Expecting )", "Invalid expression / Unexpected token"}:
        # SQLGlot accepts keywords as fields after a dot. It can consume WHERE as
        # the column and then fail on the first token of its predicate. Do not
        # reinterpret attached keyword names (x.where) or errors farther afield.
        clause = at - 1
        if clause < 2 or tokens[clause].token_type not in _CLAUSE_AFTER_DOT:
            return None
        if tokens[at].token_type not in {
            TokenType.VAR, TokenType.IDENTIFIER, TokenType.STRING, TokenType.NUMBER, TokenType.TRUE,
            TokenType.FALSE, TokenType.NULL, TokenType.CASE, TokenType.EXISTS, TokenType.SELECT,
        }:
            return None
        dot = clause - 1
        if tokens[dot].end + 1 == tokens[clause].start:
            return None
    else:
        return None
    if (dot < 1 or tokens[dot].token_type != TokenType.DOT
            or tokens[dot - 1].token_type not in {TokenType.VAR, TokenType.IDENTIFIER}):
        return None
    return tokens[dot - 1], tokens[dot]


def _unfinished_preview(parser: SqlParser, tokens: list[Token], sql: str, error: ParseError) -> exp.Query | None:
    """Recover one missing field for inspection, without changing authored offsets."""
    if len(error.errors) != 1:
        return None
    entry = error.errors[0]
    location = entry.get('line'), entry.get('col')
    at = next((i for i, t in enumerate(tokens) if (t.line, t.col) == location), None)
    if at is None or (unfinished := _unfinished_qualifier(tokens, at, entry.get('description', ''))) is None:
        return None
    name, dot = unfinished
    pos = tokens.index(dot) + 1
    missing = Token(TokenType.IDENTIFIER, '__missing_field', dot.line, dot.col, dot.end + 1, dot.end)
    try:
        parsed = parser.parse([*tokens[:pos], missing, *tokens[pos:]], sql)
    except (ParseError, _OpaqueCommand, RecursionError):
        return None
    if len(parsed) != 1 or not isinstance(query := parsed[0], exp.Query):
        return None
    for column in query.find_all(exp.Column):
        qualifier = column.args.get('table')
        if (isinstance(qualifier, exp.Identifier) and _span(qualifier) == (name.start, name.end + 1)
                and _span(column.this) == (missing.start, missing.start)
                and (owner := column.find_ancestor(exp.Select)) is not None):
            owner.meta['incomplete_qualifier'] = True
            return query
    return None


def _sql_problems(text: str, shadow: _Shadow, tokens: list[Token],
                  error: ParseError, *, native: bool = False) -> tuple[Diagnostic, ...]:
    positions = {(token.line, token.col): i for i, token in enumerate(tokens)}
    problems: list[Diagnostic] = []
    for entry in error.errors:
        description = entry.get("description") or "Invalid SQL syntax."
        line, col = entry.get("line"), entry.get("col")
        at = positions.get((line, col)) if isinstance(line, int) and isinstance(col, int) else None
        if at is None:
            if tokens and not native:
                span = shadow.span(tokens[0].start, tokens[-1].end + 1)
                problems.append(Diagnostic(*span, 'Invalid SQL statement. No exact token was reported.',
                                           'SQL', line_only=True))
            continue
        start, end = tokens[at].start, tokens[at].end + 1
        if unfinished := _unfinished_qualifier(tokens, at, description):
            name, dot = unfinished
            start, end = dot.start, dot.end + 1
            # This identifier is from the authored document, not a library message.
            low, high = shadow.span(name.start, name.end + 1)
            description = f"Expected a column name after {text[low:high]}."
        elif issue := _operand_problem(tokens, at):
            token, description = issue
            start, end = token.start, token.end + 1
        elif native:
            continue  # A grammar coverage gap is not evidence of a native error.
        elif description.startswith("Required keyword:"):
            description = "An expression or clause is missing a required argument."
        elif description not in {"Expecting )", "Expecting ]", "Expecting }", "Invalid expression / Unexpected token"}:
            description = "Invalid SQL syntax. Check clause order, commas and matching delimiters."
        problems.append(_problem(text, *shadow.span(start, end), ('Offline syntax check: ' if native else '') + description, 'SQL'))
    return tuple(dict.fromkeys(problems))


_OPERAND_CLAUSES = frozenset({'FROM', 'JOIN', 'WHERE', 'ON', 'AND', 'OR', 'ORDER BY', 'GROUP BY', 'HAVING',
                              'LIMIT', 'OFFSET', 'SET', 'INTO', 'RETURNING', 'BETWEEN', 'IS', 'IN', 'WHEN',
                              'THEN', 'ELSE', 'AS'})
_BINARY_OPERATORS = frozenset({'=', '!=', '<>', '<', '>', '>=', '<=', '+', '-', '/', '%', '*', '||', '::'})
_MISSING_OPERAND_TOKENS = _OPERAND_CLAUSES | _BINARY_OPERATORS


def _operand_problem(tokens: list[Token], at: int) -> tuple[Token, str] | None:
    def spelling(token: Token) -> str:
        return '' if token.token_type in {TokenType.IDENTIFIER, TokenType.STRING} else token.text.upper()

    token = tokens[at]
    value = spelling(token)
    if at and (value in _OPERAND_CLAUSES or token.token_type in {TokenType.COMMA, TokenType.R_PAREN}):
        previous = tokens[at - 1]
        if spelling(previous) in _MISSING_OPERAND_TOKENS and not (
            previous.token_type == TokenType.STAR and value == 'FROM'
            and (at < 3 or tokens[at - 2].token_type in {TokenType.SELECT, TokenType.COMMA, TokenType.DOT})
        ):
            token, value = previous, spelling(previous)
        else:
            if at < len(tokens) - 1:
                return None
    elif at != len(tokens) - 1:
        return None
    if value in _MISSING_OPERAND_TOKENS:
        return token, f'Expected {"a relation" if value in {"FROM", "JOIN", "INTO"} else "an expression"} after {token.text}.'
    return None


def _span(node: exp.Expr) -> tuple[int, int] | None:
    start, end = node.meta_get("start"), node.meta_get("end")
    return (start, end + 1) if isinstance(start, int) and isinstance(end, int) else None


def _renamed(shape: _Shape, names: list[str]) -> _Shape:
    if not names:
        return shape
    if not shape.complete or len(names) > len(shape.fields):
        return _Shape()
    return replace(shape, fields=tuple(
        replace(field, column=replace(field.column, name=names[i]), name_from=None, definition=None,
                transformation=('renamed' if field.transformation in {'passthrough', 'renamed'}
                                and names[i] != field.column.name else field.transformation))
        if i < len(names) else field
        for i, field in enumerate(shape.fields)
    ))


class _Projection:
    field_only = False

    def __init__(self, analysis: _Analysis, shadow: _Shadow,
                 hovers: list[Insight] | None, stars: list[StarExpansion] | None,
                 uses: list[ColumnUse] | None,
                 rewrite: _ColumnRewrite | None, warnings: _Warnings | None, cte_ends: dict[int, int],
                 derived_spans: dict[int, tuple[int, int]], *, templated: bool = False) -> None:
        self.analysis, self.shadow = analysis, shadow
        self.hovers, self.stars = hovers, stars
        self.cte_ends = cte_ends
        self.derived_spans = derived_spans
        self.uses, self.rewrite = uses, rewrite
        self.warnings = warnings
        self.templated = templated
        self.outputs: dict[int, _Shape] = {}
        self.unverified_input = False
        self.original_names: dict[int, str] = {}

    def unsupported(self) -> _Shape:
        self.unverified_input = True
        if self.rewrite is not None:
            raise DbtError('Unsupported or incomplete SQL scope; column bindings cannot be verified.')
        return _Shape()

    def analyze(self, statement: exp.Expr, field_query: _FieldProjection | None = None) -> _Shape:
        ctes: list[exp.CTE] = []
        recursive = False
        for i, node in enumerate(statement.walk()):
            if i >= _MAX_TOKENS * 2:
                return self.unsupported()
            if isinstance(node, exp.With) and node.recursive:
                if self.hovers is None or self.rewrite is not None:
                    return self.unsupported()
                recursive = True
            elif self.cte_ends and isinstance(node, exp.CTE):
                ctes.append(node)
            if self.rewrite is not None and isinstance(node, exp.Column) and any(
                not isinstance(part, (exp.Identifier, exp.Star)) for part in node.parts
            ):
                return self.unsupported()
            if isinstance(node, exp.Identifier):
                if (self.shadow.refs and self.shadow.synthetic_prefix in node.name.lower()
                        and not (isinstance(node.parent, exp.Table) and node.parent.this is node
                                 and len(node.parent.parts) == 1 and node.name in self.shadow.refs)):
                    return self.unsupported()
                self.original_names[id(node)] = node.name
                self.analysis.parser.normalize_identifier(node)
                original = self.original_names[id(node)]
                if field_query is not None and not original.isascii() and node.name not in (
                    original, original.translate(_ASCII_FOLD)
                ):
                    field_query = None  # The parser's Unicode fold is not an identifier identity proof.

        statement = statement.unnest() if isinstance(statement, exp.Subquery) else statement
        scopes = traverse_scope(statement)
        if len(scopes) > _MAX_SCOPES:
            self.binding_hovers(ctes, [], statement=statement)
            return self.unsupported()
        if recursive:
            self.binding_hovers(ctes, scopes, statement=statement)
            if field_query is not None and field_query.binding_problems is not None:
                _SelectBindings(field_query, field_query.binding_problems).check(scopes, {})
            return _Shape()  # Do not use recursive output guesses for lineage, lint or star edits.
        self.project_scopes(scopes)
        self.binding_hovers(ctes, scopes, statement=statement)
        if field_query is not None:
            field_query.original_names = self.original_names
            try:
                field_query.project_scopes(scopes)
            except (OptimizeError, RecursionError):
                field_query.outputs.clear()  # Inspection must not change edit or projection authority.
        return self.outputs.get(id(statement), _Shape())

    def project_scopes(self, scopes: list[Scope]) -> None:
        for scope in scopes:
            expr = scope.expression
            outer_names = scope.outer_columns
            alias = expr.parent.args.get("alias") if isinstance(expr.parent, (exp.CTE, exp.Subquery)) else None
            if isinstance(alias, exp.TableAlias) and all(isinstance(p, exp.Identifier) for p in alias.columns):
                outer_names = [self.name(identifier) for identifier in alias.columns]
            if expr.meta_get('incomplete_qualifier'):
                result = _Shape()  # The temporary field is not an authored output.
            elif isinstance(expr, exp.Select):
                result = self.select(scope, expr, outer_names)
            elif isinstance(expr, exp.Values) and self.analysis.dialect == 'postgres':
                result = self.literal_values(expr)
                outer_names = []  # The range alias is part of the verified VALUES shape.
            elif isinstance(expr, exp.Union) and not expr.args.get("by_name"):
                result = self.union(scope)
                if self.rewrite is not None:
                    names = self.rewrite.names | set(self.rewrite.target[1:] if self.rewrite.target else ())
                    if any(isinstance(node, exp.Column) and node.name in names for node in scope.walk()):
                        raise DbtError('Cannot verify a named reference in a set operation clause; use its column position.')
            elif isinstance(expr, exp.Subquery):
                result = self.outputs.get(id(expr.this), _Shape())
            else:
                result = self.unsupported()
            self.outputs[id(expr)] = _renamed(result, outer_names)
            if self.rewrite is not None:
                self.rewrite.check_output(self.outputs[id(expr)], self.analysis.dialect)

    def binding_hovers(self, ctes: list[exp.CTE], scopes: list[Scope], *, statement: exp.Expr | None = None) -> None:
        if self.hovers is None:
            return
        by_body: dict[int, Insight] = {}
        sites: dict[tuple[int, int], Insight] = {}
        declared: set[tuple[int, str]] = set()
        duplicates: set[tuple[int, str]] = set()
        for cte in ctes:
            key = id(cte.parent), cte.alias
            if key in declared:
                duplicates.add(key)
            declared.add(key)
        for cte in ctes:
            alias = cte.args.get('alias')
            if not isinstance(alias, exp.TableAlias) or not isinstance(alias.this, exp.Identifier):
                continue
            span = _span(alias.this)
            if span is None or (end := self.cte_ends.get(span[0])) is None:
                continue
            start, stop = self.shadow.span(*span)
            definition = self.shadow.span(span[0], end)
            shape = self.outputs.get(id(cte.this), _Shape())
            fields = tuple(field.column for field in shape.fields)
            if not fields:
                fields = tuple(ColumnDef(self.name(col), '') for col in alias.columns if isinstance(col, exp.Identifier))
            note = ''
            if shape.limited:
                note = f'Preview limited to {_MAX_FIELDS} fields.'
            elif not shape.complete:
                note = 'Only known output columns are shown.' if fields else 'Output columns could not be inferred.'
            title = f'CTE {self.shadow.original[start:stop]}'
            insight = replace(_relation_insight(start, stop, title, fields, note=note), definition=definition)
            sites[start, stop] = insight
            if (id(cte.parent), cte.alias) in duplicates:
                continue  # Keep each declaration, but do not choose a body for references.
            by_body[id(cte.this)] = insight
            if isinstance(cte.this, exp.SetOperation) and isinstance(cte.parent, exp.With) and cte.parent.recursive:
                # SQLGlot binds a recursive self-reference to the seed arm.
                by_body[id(cte.this.this)] = insight

        for scope in scopes:
            if not scope.cte_sources:
                continue
            tables = scope.tables
            if isinstance(scope.expression, exp.Table):  # FROM/USING of a WITH-prefixed write.
                tables = [scope.expression, *tables]
            for table in tables:
                if not isinstance(table.this, exp.Identifier) or table.db or table.catalog:
                    continue  # Qualified relation names and function calls cannot refer to a CTE.
                source = scope.cte_sources.get(table.name)
                if not isinstance(source, Scope) or (insight := by_body.get(id(source.expression))) is None:
                    continue
                if (span := _span(table.this)) is not None:
                    start, end = self.shadow.span(*span)
                    sites[start, end] = replace(insight, start=start, end=end)
        self.alias_hovers(scopes, by_body, sites, statement=statement)
        if sites:
            self.hovers[:] = [hover for hover in self.hovers if (hover.start, hover.end) not in sites]
            self.hovers.extend(islice(sites.values(), _MAX_TOKENS - len(self.hovers)))

    def alias_target(self, relation: exp.Expr, scope: Scope | None, ctes: dict[int, Insight]) -> Insight | None:
        alias = relation.args.get('alias')
        if not isinstance(alias, exp.TableAlias) or not isinstance(alias.this, exp.Identifier):
            return None
        span = _span(alias.this)
        if span is None:
            return None
        start, end = self.shadow.span(*span)
        spelling = self.shadow.original[start:end]
        label, note, resource_key, catalog_name = 'Unresolved relation', '', '', ''
        definition = None
        alias_relation: tuple[int, int] | None = (start, end)
        missing_source = None
        fields: tuple[ColumnDef, ...] = ()
        complete = limited = False
        body = relation.this if isinstance(relation, exp.Lateral) else relation
        if isinstance(body, exp.Subquery) and isinstance(body.unnest(), exp.Query):
            label = 'Derived query'
            if (bounds := self.derived_spans.get(span[0])) is not None:
                definition = self.shadow.span(*bounds)
                alias_relation = (definition[0], end)
            shape = self.outputs.get(id(body.unnest()), _Shape())
            fields = tuple(field.column for field in shape.fields)
            complete, limited = shape.complete, shape.limited
        elif isinstance(relation, exp.Table) and isinstance(relation.this, exp.Identifier) and all(
            isinstance(p, exp.Identifier) for p in relation.parts
        ):
            first, last = _span(relation.parts[0]), _span(relation.parts[-1])
            if first and last:
                rel_start, rel_end = self.shadow.span(first[0], last[1])
                authored = self.shadow.original[rel_start:rel_end]
                alias_relation = (rel_start, end)
            else:
                authored = relation.name
            cte = scope.cte_sources.get(relation.name) if scope is not None and len(relation.parts) == 1 else None
            forward = None
            if cte is None and len(relation.parts) == 1 and self.cte_ends:
                # SQLGlot's scope map walks declarations in order. A recursive
                # WITH (or SQLite WITH) can also see a later CTE before it sees
                # a physical table of the same name.
                parent = relation.parent
                while parent is not None:
                    if isinstance(parent, exp.With) and (parent.recursive or self.analysis.dialect == 'sqlite'):
                        forward = next((item for item in parent.expressions if item.alias == relation.name), None)
                        if forward is not None:
                            break
                    parent = parent.parent
            if isinstance(cte, Scope) or forward is not None:
                if isinstance(cte, Scope):
                    target = ctes.get(id(cte.expression))
                else:
                    assert forward is not None
                    target = ctes.get(id(forward.this))
                label = f'CTE {authored}' if target is not None else f'Unresolved CTE {authored}'
                if target is not None:
                    fields, definition, note = target.fields, target.definition, target.note
                    complete = not note
            elif len(relation.parts) == 1 and relation.name in self.shadow.refs:
                resource, call = self.shadow.refs[relation.name]
                alias_relation = (call.start, end)
                if resource is None:
                    label = f'Unresolved dbt {self.shadow.original[call.start:call.end]}'
                else:
                    label, resource_key = f'dbt {resource.label}', resource.key
                    shape = self.analysis.resource(resource)
                    fields = tuple(field.column for field in shape.fields)
                    complete, limited = shape.complete, shape.limited
                    if not resource.path:
                        note = 'No local project definition is available.'
            else:
                parts = tuple(p.name for p in relation.parts)
                table = self.analysis.alias_table(parts)
                if table is None:
                    label = f'Unresolved relation {authored}'
                else:
                    label, catalog_name = f'{table.kind.capitalize()} {table.name}', table.name
                    fields, complete = table.columns, self.analysis.schema.has_complete_columns(table)
                    missing_source = self.analysis.missing_physical_source(table, parts)
        else:
            body_span = _span(body) or _span(relation)
            if body_span is not None:
                rel_start, rel_end = self.shadow.span(*body_span)
                if 0 <= rel_start < end:
                    alias_relation = (rel_start, end)
                    expr_text = ' '.join(self.shadow.original[rel_start:min(rel_end, start)].split())
                    if expr_text:
                        label = expr_text[:60] + ('…' if len(expr_text) > 60 else '')
        if alias.columns and all(isinstance(p, exp.Identifier) for p in alias.columns):
            names = [self.name(p) for p in alias.columns]
            if complete and len(names) <= len(fields):
                fields = tuple(replace(col, name=names[i]) if i < len(names) else col for i, col in enumerate(fields))
            else:
                fields = tuple(ColumnDef(name, '') for name in names)
                complete = False
        if limited or len(fields) > _MAX_FIELDS:
            availability = f'Preview limited to {_MAX_FIELDS} fields.'
        elif not complete:
            availability = 'Only known output columns are shown.' if fields else 'Output columns could not be inferred.'
        else:
            availability = ''
        if availability and availability not in note:
            note = f'{note}\n{availability}'.strip()
        preview = _relation_insight(start, end, f'{spelling} → {label}', fields[:_MAX_FIELDS], resource_key, note)
        return replace(preview, alias=spelling, definition=definition, catalog_name=catalog_name,
                       missing_source=missing_source, alias_definition=(start, end), alias_relation=alias_relation)

    def _dml_alias_hovers(self, statement: exp.Expr, ctes: dict[int, Insight],
                          sites: dict[tuple[int, int], Insight]) -> None:
        relations: list[exp.Expr] = []
        if isinstance(statement, (exp.Update, exp.Delete, exp.Merge)):
            if isinstance(statement.this, exp.Expr):
                relations.append(statement.this)
            from_ = statement.args.get('from_')
            if isinstance(from_, exp.From) and isinstance(from_.this, exp.Expr):
                relations.append(from_.this)
            elif isinstance(from_, exp.Expr):
                relations.append(from_)
            for key in ('tables', 'using', 'joins'):
                val = statement.args.get(key)
                if isinstance(val, list):
                    for item in val:
                        relations.append(item.this if isinstance(item, exp.Join) else item)
                elif isinstance(val, exp.Expr):
                    relations.append(val)
        if not relations:
            return
        bindings: dict[str, Insight | None] = {}
        for relation in relations:
            if not isinstance(relation, exp.Expr):
                continue
            target = self.alias_target(relation, None, ctes)
            if target is not None:
                sites[target.start, target.end] = target
            name = relation.alias_or_name
            if name:
                bindings[name] = None if name in bindings else target
        if not any(bindings.values()):
            return
        for node in statement.walk(prune=lambda n: isinstance(n, exp.Query) and n is not statement):
            if not isinstance(node, exp.Column) or node.db or node.catalog:
                continue
            qualifier = node.args.get('table')
            if isinstance(qualifier, exp.Identifier) and (span := _span(qualifier)) is not None:
                if (target := bindings.get(qualifier.name)) is not None:
                    start, end = self.shadow.span(*span)
                    sites[start, end] = replace(target, start=start, end=end)

    def alias_hovers(self, scopes: list[Scope], ctes: dict[int, Insight],
                     sites: dict[tuple[int, int], Insight], *, statement: exp.Expr | None = None) -> None:
        if isinstance(statement, (exp.Update, exp.Delete, exp.Merge)):
            self._dml_alias_hovers(statement, ctes, sites)
        # Set the namespace at query and JOIN boundaries, outer scopes first. An
        # unaliased table (or duplicate alias) masks an outer alias of the same name.
        contexts: dict[int, dict[str, Insight | None]] = {}

        def visible(node: exp.Expr | None) -> dict[str, Insight | None]:
            while node is not None:
                if (bindings := contexts.get(id(node))) is not None:
                    return bindings
                node = node.parent
            return {}

        for scope in reversed(scopes):
            query = scope.expression
            outer = visible(query)
            if (with_ := query.args.get('with_')) is not None:
                contexts[id(with_)] = outer
            if not isinstance(query, exp.Select):
                continue
            from_, joins = query.args.get('from_'), query.args.get('joins') or ()
            if len(joins) >= _MAX_RELATIONS or query.args.get('laterals') or any(
                j.side in {'SEMI', 'ANTI'} or j.kind in {'SEMI', 'ANTI'} for j in joins
            ):
                contexts[id(query)] = {}
                continue
            local: dict[str, Insight | None] = {}
            group: dict[str, Insight | None] = {}
            relations: list[tuple[exp.Join | None, exp.Expr]] = [(None, from_.this)] if from_ else []
            relations.extend((join, join.this) for join in joins)
            if any(r.args.get('pivots') or r.args.get('joins') or
                   isinstance(r, exp.Subquery) and not isinstance(r.unnest(), exp.Query) for _, r in relations):
                contexts[id(query)] = {}  # A transformed or grouped FROM may introduce other names.
                continue
            for join, relation in relations:
                lateral = isinstance(relation, exp.Lateral) and self.analysis.dialect != 'sqlite'
                contexts[id(relation)] = (outer | local if lateral and join is not None and
                                          join.side not in {'RIGHT', 'FULL'} else outer)
                target = self.alias_target(relation, scope, ctes)
                if target is not None:
                    sites[target.start, target.end] = target
                name = relation.alias_or_name
                if join is not None and set(join.args) == {'this'} and self.analysis.dialect != 'sqlite':
                    group = {}  # Comma has lower precedence than explicit JOIN.
                if name:
                    for bindings in (local, group):
                        bindings[name] = None if name in bindings else target
                if join is not None and (on := join.args.get('on')) is not None:
                    contexts[id(on)] = outer | group
            contexts[id(query)] = outer | local
            for column in scope.walk():
                if not isinstance(column, exp.Column) or column.db or column.catalog:
                    continue
                qualifier = column.args.get('table')
                if isinstance(qualifier, exp.Identifier) and (span := _span(qualifier)) is not None:
                    if (target := visible(column).get(qualifier.name)) is not None:
                        start, end = self.shadow.span(*span)
                        sites[start, end] = replace(target, start=start, end=end)

    def name(self, node: exp.Identifier) -> str:
        if self.analysis.dialect == "postgres":
            return node.name
        return self.original_names.get(id(node), node.name)

    def relation_hover(self, span: tuple[int, int] | None, label: str, shape: _Shape, note: str = '',
                       missing_source: MissingSource | None = None) -> None:
        if span is not None and self.hovers is not None and len(self.hovers) < _MAX_TOKENS:
            if shape.limited:
                note = f"Preview limited to {_MAX_FIELDS} fields." + (f"\n{note}" if note else "")
            insight = _relation_insight(*self.shadow.span(*span), label, tuple(f.column for f in shape.fields),
                                        shape.resource_key, note)
            self.hovers.append(replace(insight, missing_source=missing_source) if missing_source else insight)

    def use(self, span: tuple[int, int] | None, field: ColumnLineage, *, implicit: bool = False) -> None:
        if self.uses is not None and len(self.uses) < _MAX_TOKENS and span is not None and field.name_from:
            self.uses.append(ColumnUse(*self.shadow.span(*span), field.name_from, implicit))

    def physical(self, parts: tuple[str, ...], qualifier: str, label: str) -> tuple[_Shape, str, TableDef | None]:
        return self.analysis.physical(qualifier, parts, label)

    def resource(self, resource: DbtResource) -> _Shape:
        return self.analysis.resource(resource)

    def cte_shape(self, source: Scope | exp.Expr, relation: exp.Table) -> _Shape | None:
        return self.outputs.get(id(source.expression), _Shape()) if isinstance(source, Scope) else None

    def named_local(self, relation: exp.Expr, types: list[str]) -> _Shape:
        alias = relation.args.get('alias')
        if (not types or not isinstance(alias, exp.TableAlias) or not isinstance(alias.this, exp.Identifier)
                or len(alias.columns) != len(types) or not all(isinstance(c, exp.Identifier) for c in alias.columns)):
            return self.unsupported()
        names = [self.name(c) for c in alias.columns]
        if len(set(names)) != len(names):
            return self.unsupported()
        # Literal/generated inputs have no physical origin or upstream rename edge.
        return _Shape(tuple(ColumnLineage(ColumnDef(n, t), ()) for n, t in zip(names, types)), True)

    def literal_values(self, values: exp.Values) -> _Shape:
        if set(values.args) - {'expressions', 'alias'}:
            return self.unsupported()
        types: list[str] = []
        for i, row in enumerate(values.expressions):
            if (not isinstance(row, exp.Tuple) or not 0 < len(row.expressions) <= _MAX_FIELDS
                    or i and len(row.expressions) != len(types)):
                return self.unsupported()
            for j, cell in enumerate(row.expressions):
                if isinstance(cell, (exp.Literal, exp.Boolean)):
                    typ = self.type_of(cell)
                elif (isinstance(cell, exp.Cast) and isinstance(cell.this, exp.Literal) and not cell.this.is_string
                      and cell.to.is_type(exp.DType.DECIMAL) and not cell.to.expressions):
                    typ = self.type_of(cell)
                else:
                    return self.unsupported()  # No evaluation or common-type/overload guessing.
                if not typ or i and types[j] != typ:
                    return self.unsupported()
                if not i:
                    types.append(typ)
        return self.named_local(values, types)

    def intrinsic(self, node: exp.Expr, spelling: str) -> bool:
        # SQLGlot also maps quoted upper-case function names to its built-in nodes.
        span = _span(node)
        return bool(span and self.shadow.original[slice(*self.shadow.span(*span))].lower() == spelling)

    def series_bound_type(self, value: exp.Expr) -> str:
        value = value.unnest()
        if isinstance(value, exp.CurrentDate) and not value.args and _span(value) is None:
            return 'date'
        if isinstance(value, exp.Literal) and not value.is_string:
            return self.type_of(value)
        if isinstance(value, (exp.Greatest, exp.Least)) and self.intrinsic(value, value.key):
            typ = self.series_bound_type(value.this)
            return typ if typ and all(self.series_bound_type(v) == typ for v in value.expressions) else ''
        if isinstance(value, exp.Cast) and not value.to.expressions:
            kind = value.to.this
            if kind in {exp.DType.DATE, exp.DType.TIMESTAMP, exp.DType.TIMESTAMPTZ}:
                if isinstance(value.this, exp.Literal) and value.this.is_string:
                    try:
                        datetime.fromisoformat(value.this.this)
                    except ValueError:
                        return ''
                elif self.series_bound_type(value.this) not in {'date', 'timestamp', 'timestamptz'}:
                    return ''
                return kind.value.lower()
        return ''

    def series_shape(self, table: exp.Table) -> _Shape:
        call = table.this
        if (self.analysis.dialect != 'postgres' or not isinstance(call, exp.ExplodingGenerateSeries)
                or any(v for k, v in table.args.items() if k not in {'this', 'alias'})
                or not self.intrinsic(call, 'generate_series')):
            return self.unsupported()
        start = self.series_bound_type(call.args['start'])
        end = self.series_bound_type(call.args['end'])
        step = call.args.get('step')
        if {start, end} <= {'date', 'timestamp', 'timestamptz'}:
            if (not isinstance(step, exp.Interval) or not isinstance(step.this, exp.Literal)
                    or not isinstance(step.unit, exp.Var) or not re.fullmatch(r'-?[1-9][0-9]{0,8}', step.this.this)):
                return self.unsupported()
            # A date bound may implicitly select a timezone-aware overload. Don't assert a type then.
            typ = start if start == end and start != 'date' else ''
        else:
            types = [start, end]
            if step is not None:
                if not isinstance(step, exp.Literal) or step.this == '0':
                    return self.unsupported()
                types.append(self.series_bound_type(step))
            if not set(types) <= {'integer', 'bigint', 'numeric'}:
                return self.unsupported()
            typ = 'numeric' if 'numeric' in types else 'bigint' if 'bigint' in types else 'integer'
        return self.named_local(table, [typ])

    def sources(self, scope: Scope, select: exp.Select) -> tuple[_Relation, ...] | None:
        from_ = select.args.get("from_")
        joins = select.args.get("joins") or ()
        authored = [from_.this] if from_ else []
        authored.extend(join.this for join in joins)
        if (len(authored) > _MAX_RELATIONS or select.args.get("laterals")
                or any(join.side in {"SEMI", "ANTI"} or join.kind in {"SEMI", "ANTI"}
                       or join.args.get("pivots") for join in joins)):
            return None
        if len({item.alias_or_name for item in authored}) != len(authored):
            return None  # Duplicate inputs cannot provide unambiguous column lineage.
        selected = scope.selected_sources
        if len(authored) != len(selected):
            return None
        relations = []
        for relation in authored:
            if not isinstance(relation, (exp.Table, exp.Subquery, exp.Values)) or any(
                relation.args.get(arg) for arg in ("joins", "pivots", "sample", "ordinality", "rows_from")
            ):
                return None
            alias = relation.args.get("alias")
            alias_id = alias.this if isinstance(alias, exp.TableAlias) else None
            entry = selected.get(relation.alias_or_name)
            if entry is None:
                return None
            _, source = entry
            shape = _Shape()
            parts: tuple[str, ...] = ()
            table = None
            label = "Derived query"
            qualifier = ""
            if (isinstance(relation, exp.Table) and (raw_parts := relation.parts)
                    and all(isinstance(p, exp.Identifier) for p in raw_parts)):
                identifiers = [p for p in raw_parts if isinstance(p, exp.Identifier)]
                parts = tuple(p.name for p in identifiers)
                qualifier = ".".join(quote_identifier(self.name(p)) for p in identifiers)
                first, last = _span(identifiers[0]), _span(identifiers[-1])
                table_span = (first[0], last[1]) if first and last else None
                label = ".".join(self.name(p) for p in identifiers)
                if (cte_shape := self.cte_shape(source, relation)) is not None:
                    shape = cte_shape
                    if self.field_only:
                        label = f'CTE {label}'
                elif len(parts) == 1 and parts[0] in self.shadow.refs:
                    symbol = parts[0]
                    resource, call = self.shadow.refs[symbol]
                    label = call.text
                    parts, qualifier = (), ""  # Never expose a synthetic SQL identifier.
                    if (this_table := self.shadow.this_tables.get(symbol)) is not None:
                        shape = _shape(this_table.columns, this_table.name,
                                       complete=self.analysis.schema.has_complete_columns(this_table),
                                       star_safe=False)
                        label = this_table.name
                        physical = self.analysis.relation_parts(this_table.name)
                        if physical:
                            parts = physical
                            qualifier = this_table.name
                    elif resource is not None:
                        shape = self.resource(resource)
                        if self.rewrite is not None and (names := self.rewrite.sources.get(resource.key)):
                            known = {field.column.name for field in shape.fields}
                            if not shape.complete or not names <= known:
                                raise DbtError(f'Column shape of {resource.label} could not be verified.')
                        label = resource.label
                        table_span = None  # Literal calls have their own authored previews.
                        physical_name = resource.relation or resource.artifact_relation
                        if physical_name:
                            physical = self.analysis.relation_parts(physical_name)
                            if physical:
                                parts = physical
                                qualifier = physical_name
                else:
                    shape, label, table = self.physical(parts, qualifier, label)
                if isinstance(alias, exp.TableAlias) and alias.columns:
                    shape = (_renamed(shape, [self.name(p) for p in alias.columns])
                             if all(isinstance(p, exp.Identifier) for p in alias.columns) else _Shape())
                if self.hovers is not None:
                    note = ""
                    if table is not None and table.indexes:
                        note = "Indexes: " + "\n".join(f"{idx.name} · {idx.detail}"[:240] for idx in table.indexes[:6])
                        if len(table.indexes) > 6:
                            note += f"\n… (+{len(table.indexes) - 6} indexes)"
                    self.relation_hover(table_span, label, shape, note,
                                        self.analysis.missing_physical_source(table, parts) if not shape.resource_key else None)
            elif isinstance(relation, exp.Table):
                shape = self.series_shape(relation)
                label = 'generate_series' if shape.complete else 'Unverified table function'
            elif isinstance(source, Scope) and isinstance(relation, (exp.Subquery, exp.Values)):
                shape = self.outputs.get(id(source.expression), _Shape())
            if not shape.complete and not shape.fields:
                self.unverified_input = True
            if isinstance(alias_id, exp.Identifier):
                parts, qualifier = (alias_id.name,), quote_identifier(self.name(alias_id))
                if self.field_only and (site := _span(alias_id)) is not None:
                    label += ' AS ' + self.shadow.original[slice(*self.shadow.span(*site))]
            bindings: dict[str, ColumnLineage | None] = {}
            for field in shape.fields:
                key = self.analysis.key(field.column.name)
                bindings[key] = field if key not in bindings else None
            join = relation.parent
            if isinstance(join, exp.Join) and (join.method == 'NATURAL' or join.args.get('using')):
                using = None if join.method == 'NATURAL' else frozenset(k.name for k in join.args['using'])
                relations.append(_Relation(parts, qualifier, shape, bindings, label, using))
            else:
                relations.append(_Relation(parts, qualifier, shape, bindings, label))
        return tuple(relations)

    @staticmethod
    def qualified(relations: tuple[_Relation, ...], qualifier: tuple[str, ...]) -> tuple[_Relation, ...]:
        return tuple(r for r in relations if qualifier and r.parts[-len(qualifier):] == qualifier)

    def lookup(self, node: exp.Column, relations: tuple[_Relation, ...], merged: bool,
               *, name: str | None = None) -> ColumnLineage | None:
        column = node.this
        if not isinstance(column, exp.Identifier):
            return None
        if node.table:
            relations = self.qualified(relations, tuple(p.name for p in node.parts[:-1]))
            if len(relations) != 1:
                return None
        elif len(relations) > 1 and (merged or any(not r.shape.complete for r in relations)):
            return None
        name = self.analysis.key(column.name if name is None else name)
        hits = [relation.bindings[name] for relation in relations if name in relation.bindings]
        return hits[0] if len(hits) == 1 else None

    def select(self, scope: Scope, select: exp.Select, outer_names: list[str]) -> _Shape:
        relations = self.sources(scope, select)
        if relations is None:
            return self.unsupported()
        joins = select.args.get("joins") or ()
        merged = any(join.args.get("using") or join.method == "NATURAL" for join in joins)
        aliases = {self.analysis.key(projection.alias) for projection in select.expressions if isinstance(projection, exp.Alias)}
        resolved: dict[int, ColumnLineage] = {}
        columns = []
        for node in scope.walk():
            if not isinstance(node, exp.Column) or node.is_star:
                continue
            columns.append(node)
            # Some dialects resolve output aliases before FROM fields in these
            # clauses. Never assume the input wins a collision.
            if not node.table and self.analysis.key(node.name) in aliases and self.alias_sensitive(node, select):
                continue
            field = self.lookup(node, relations, merged)
            if field is not None:
                resolved[id(node)] = field
                self.use(_span(node.this), field)
            elif self.warnings is not None and not self.analysis.native and not self.templated:
                self.check_column(node, scope, relations, merged)

        if self.warnings is not None:
            self.join_warnings(joins, relations, resolved)
        if self.warnings is not None and not self.analysis.native and not self.templated:

            def column_type(node: exp.Column) -> str:
                field = resolved.get(id(node))
                return field.column.type if field else ''

            for warning in select_warnings(select, dialect=self.analysis.dialect, column_type=column_type,
                                           correlated=bool(scope.can_be_correlated)):
                self.warn((warning.start, warning.end), warning.message)

        shape = self.projections(select, relations, merged, resolved, outer_names)
        if self.rewrite is not None:
            self.rewrite_select(scope, select, joins, relations, merged, columns, resolved, shape.fields)
        return shape

    def projections(self, select: exp.Select, relations: tuple[_Relation, ...], merged: bool,
                    resolved: dict[int, ColumnLineage], outer_names: list[str]) -> _Shape:
        fields: list[ColumnLineage] = []
        complete = bool(select.expressions)
        limited = False
        for projection in select.expressions:
            if isinstance(projection, exp.Star) or isinstance(projection, exp.Column) and projection.is_star:
                expanded = self.star(projection, relations, merged)
                fields.extend(expanded.fields)
                complete &= expanded.complete
                limited |= expanded.limited
            else:
                position = len(fields)
                fallback = outer_names[position] if complete and position < len(outer_names) else ""
                field = self.field(projection, resolved, fallback)
                if field is not None:
                    fields.append(field)
                else:
                    complete = False
            if len(fields) > _MAX_FIELDS:
                if self.rewrite is not None:
                    return self.unsupported()
                return _Shape(tuple(fields[:_MAX_FIELDS]), False, limited=True)
        return _Shape(tuple(fields), complete, limited=limited)

    def warn(self, span: tuple[int, int] | None, message: str) -> None:
        if self.warnings is not None and span is not None:
            self.warnings.add(*self.shadow.span(*span), message)

    def join_warnings(self, joins: Iterable[exp.Join], relations: tuple[_Relation, ...],
                      resolved: dict[int, ColumnLineage]) -> None:
        def on_key(node: exp.Expr) -> tuple[_Relation, str, exp.Identifier] | None:
            value = column = node.unnest()
            while isinstance(column, exp.Cast):
                column = column.this.unnest()
            if not isinstance(column, exp.Column) or not isinstance(column.this, exp.Identifier):
                return None
            field = resolved.get(id(column))
            name = self.analysis.key(column.name)
            if column.table:
                matches = self.qualified(relations, tuple(part.name for part in column.parts[:-1]))
            elif field is not None:
                matches = tuple(r for r in relations if r.bindings.get(name) is field)
            else:
                return None  # No safe owner for an unresolved unqualified key.
            if len(matches) != 1:
                return None
            owner = matches[0]
            if field is None and (owner.shape.complete or name in owner.bindings):
                return None  # Missing or ambiguous in known inputs, not merely untyped.
            typ = self.type_of(value) if isinstance(value, exp.Cast) else field.column.type if field else ''
            return owner, typ, column.this

        def using_type(name: str, relation: _Relation) -> str | None:
            if name not in relation.bindings:
                return None if relation.shape.complete else ''
            field = relation.bindings[name]
            return field.column.type if field is not None else None

        def compare(a: str, b: str, left_key: exp.Identifier, right_key: exp.Identifier) -> None:
            if types_incompatible(a, b, dialect=self.analysis.dialect):
                if self.analysis.native and self.analysis.dialect != 'sqlite':
                    # Date, time and timestamp operators and implicit casts vary
                    # by native dialect; do not infer a mismatch from those names.
                    if any(re.search(r'\b(date|time|timestamp|timestamptz|timetz|interval)\b', typ.lower())
                           for typ in (a, b)):
                        return
                extra = (' SQLite comparison depends on affinity and stored values.'
                         if self.analysis.native and self.analysis.dialect == 'sqlite' else '')
                self.warn(_span(right_key), f'JOIN keys have different known type families ({a} and {b}). '
                          'Verify the comparison or cast the keys explicitly.' + extra)
            elif bool(a) != bool(b) and not self.analysis.native:
                self.warn(_span(left_key if not a else right_key),
                          f'Cannot verify this JOIN key type offline; the other key has known type {a or b}.')

        merged_left = False
        for i, join in enumerate(joins, 1):
            left, right = relations[:i], relations[i]
            if (on := join.args.get('on')) is not None:
                for node in walk_in_scope(on):
                    if not isinstance(node, (exp.EQ, exp.NullSafeEQ)):
                        continue
                    a, b = on_key(node.this), on_key(node.expression)
                    if a is None or b is None:
                        continue
                    if a[0] is right:
                        a, b = b, a
                    if b[0] is right and any(a[0] is relation for relation in left):
                        compare(a[1], b[1], a[2], b[2])
            # A previous NATURAL/USING join can change which left-hand key is exposed.
            using = join.args.get('using') or ()
            if using and not merged_left and (len(left) == 1 or all(r.shape.complete for r in left)):
                for key in using:
                    if not isinstance(key, exp.Identifier):
                        continue
                    name = self.analysis.key(key.name)
                    owners = left if len(left) == 1 else tuple(r for r in left if name in r.bindings)
                    if len(owners) == 1 and (first := using_type(name, owners[0])) is not None and (
                        other := using_type(name, right)
                    ) is not None:
                        compare(first, other, key, key)
            merged_left |= bool(using) or join.method == 'NATURAL'

    def check_column(self, node: exp.Column, scope: Scope, relations: tuple[_Relation, ...], merged: bool) -> None:
        dialect = self.analysis.dialect
        if (scope.can_be_correlated or dialect == 'duckdb' and scope.is_derived_table or
                not isinstance(node.this, exp.Identifier) or node.name in _IMPLICIT_COLUMNS.get(dialect, ())):
            return
        span = _span(node.this)
        if node.table:
            qualifier = tuple(part.name for part in node.parts[:-1])
            if dialect == 'duckdb' and any(not r.shape.complete or qualifier[0] in r.bindings for r in relations):
                return  # Dotted names can resolve to struct fields instead.
            relations = self.qualified(relations, qualifier)
            if len(relations) != 1:
                return
        elif merged or any(node.name in relation.parts[-1:] for relation in relations):
            return
        elif dialect == 'sqlite' and node.this.quoted and span is not None and (
            self.shadow.original.startswith('"', self.shadow.span(*span)[0])
        ):
            return  # An unresolved double-quoted name can be a SQLite string.
        if relations and all(relation.shape.complete for relation in relations):
            name = self.analysis.key(node.name)
            count = sum(name in relation.bindings for relation in relations)
            if not count:
                self.warn(span, f'Column {node.name!r} is not in the known input schema.')
            elif count > 1 or any(name in relation.bindings and relation.bindings[name] is None for relation in relations):
                self.warn(span, f'Column {node.name!r} is ambiguous in the known input schema.')

    def alias_sensitive(self, node: exp.Column, select: exp.Select) -> bool:
        parent = node
        while parent is not None and parent is not select:
            if self.analysis.dialect == 'duckdb' and parent.parent is select and parent.arg_key == 'expressions':
                return True
            if isinstance(parent, (exp.Order, exp.Group, exp.Having, exp.Qualify, exp.Distinct)) or (
                self.analysis.dialect != 'postgres' and isinstance(parent, (exp.Where, exp.Join))
            ):
                return True
            parent = parent.parent
        return False

    def authored_span(self, identifier: exp.Identifier) -> tuple[int, int]:
        span = _span(identifier)
        if span is None:
            raise DbtError('Cannot find the authored column token.')
        start, end = self.shadow.span(*span)
        if start == end:
            raise DbtError('Cannot find the authored column token.')
        return start, end

    def rewrite_select(self, scope: Scope, select: exp.Select, joins: tuple[exp.Join, ...],
                       relations: tuple[_Relation, ...], merged: bool, columns: list[exp.Column],
                       resolved: dict[int, ColumnLineage], fields: tuple[ColumnLineage, ...]) -> None:
        rewrite = self.rewrite
        assert rewrite is not None
        key = self.analysis.key
        target = rewrite.target if rewrite.target and any(
            field.definition == rewrite.target[0] for field in fields
        ) else None
        old, new = map(key, target[1:]) if target else ('', '')
        aliases = {key(field.column.name) for field in fields
                   if field.definition is not None and field.definition.alias_at is None}
        changes = [{key(field.column.name): key(next_name) for field in relation.shape.fields
                    if (next_name := rewrite.new_name(field))} for relation in relations]
        changed = any(changes)
        if changed:
            names = {name for renamed in changes for pair in renamed.items() for name in pair}
            for join in joins:
                if join.method == 'NATURAL' or any(key(item.name) in names for item in join.args.get('using') or ()):
                    raise DbtError('A NATURAL/USING join could change its keys. Write an explicit ON condition first.')
            for projection in select.expressions:
                if isinstance(projection, (exp.Star, exp.Column)) and projection.is_star:
                    if not self.star(projection, relations, merged).complete:
                        raise DbtError('Cannot verify a star projection after renaming this column.')
            if any((isinstance(node, exp.Dot) and isinstance(node.expression, exp.Star)) or
                   (isinstance(node, exp.Column) and node.is_star and node.parent is not select)
                   for node in scope.walk()):
                raise DbtError('Cannot verify a whole-row reference after renaming this column.')
        after = []
        for relation, renamed in zip(relations, changes):
            if not renamed:
                after.append(relation)
                continue
            rewrite.check_output(relation.shape, self.analysis.dialect)
            bindings = {renamed.get(name, name): field for name, field in relation.bindings.items()}
            after.append(replace(relation, bindings=bindings))
        after = tuple(after)
        incoming_names = set(map(key, rewrite.names))
        for node in columns:
            name = key(node.name)
            qualifier = tuple(part.name for part in node.parts[:-1])
            relevant = [renamed for relation, renamed in zip(relations, changes)
                        if not qualifier or self.qualified((relation,), qualifier)]
            before = resolved.get(id(node))
            affected = any(name in names or name in names.values() for names in relevant)
            if before is None and name in incoming_names and (scope.can_be_correlated or
                    qualifier and not relevant and changed):
                raise DbtError(f'Cannot verify an outer or implicit table binding for {node.name!r}.')
            if before is None and not qualifier and any(
                name in relation.parts[-1:] and renamed for relation, renamed in zip(relations, changes)
            ):
                raise DbtError('Cannot verify a whole-row reference after renaming this column.')
            alias_sensitive = not qualifier and self.alias_sensitive(node, select)
            order = (isinstance(node.parent, exp.Ordered) and node.parent.this is node
                     and node.parent.parent is select.args.get('order'))
            if alias_sensitive and target and name in {old, new}:
                if name == old and order:
                    rewrite.edits.append((*self.authored_span(node.this), quote_identifier(target[2])))
                    continue
                if name != old or target[0].alias_at is None:
                    raise DbtError(f'Cannot verify the output alias binding of {node.name!r}.')
            if alias_sensitive and order and name in aliases and self.analysis.dialect == 'postgres':
                continue  # A bare ORDER BY name resolves to the explicit output alias.
            replacement = rewrite.new_name(before) if before is not None else ''
            if affected or replacement:
                if (alias_sensitive and (name in aliases or key(replacement) in aliases) or before is None or
                        self.lookup(node, after, merged, name=replacement or name) is not before):
                    raise DbtError(f'The binding of {node.name!r} could change. Qualify columns or use explicit aliases.')
                if replacement:
                    rewrite.edits.append((*self.authored_span(node.this), quote_identifier(replacement)))

    def star(self, projection: exp.Star | exp.Column, relations: tuple[_Relation, ...], merged: bool) -> _Shape:
        qualified = isinstance(projection, exp.Column)
        star = projection.this if qualified else projection
        if not isinstance(star, exp.Star) or any(star.args.values()):
            return _Shape()
        if qualified:
            relations = self.qualified(relations, tuple(p.name for p in projection.parts[:-1]))
            if len(relations) != 1:
                return _Shape()
        elif merged:
            return _Shape()
        if not relations or any(not relation.shape.fields and not relation.shape.complete for relation in relations):
            return _Shape()
        limited = (sum(len(relation.shape.fields) for relation in relations) > _MAX_FIELDS or
                   any(relation.shape.limited for relation in relations))
        fields = tuple(islice((replace(field, definition=None) for relation in relations
                               for field in relation.shape.fields), _MAX_FIELDS))
        if self.uses is not None and (span := _span(star)) is not None:
            for field in fields:
                self.use(span, field, implicit=True)
        complete = not limited and all(relation.shape.complete for relation in relations)
        star_safe = complete and all(relation.shape.star_safe for relation in relations)
        if self.stars is not None and (span := _span(star)) is not None:
            first = _span(projection.parts[0]) if qualified else span
            if first is not None:
                start, end = self.shadow.span(first[0], span[1])
                replacement = self.star_replacement(relations, projection, start, end) if star_safe else ""
                self.stars.append(StarExpansion(start, end, tuple(_column_text(f.column) for f in fields), replacement))
                title = "Star projection" if star_safe else "Star projection — known columns only (partial schema)"
                self.relation_hover(span, title, _Shape(fields, complete, limited=limited, star_safe=star_safe))
        return _Shape(fields, complete, limited=limited, star_safe=star_safe)

    def star_replacement(self, relations: tuple[_Relation, ...], projection: exp.Star | exp.Column,
                         start: int, end: int) -> str:
        qualifier = ""
        written = self.shadow.original[start:end]
        if not written.endswith("*") or re.search(r"--|/\*|\{[{%#]", written):
            return ""
        if isinstance(projection, exp.Column):
            # Do not delete comments or introduce synthetic names. Keep the
            # exact spelling of the qualifier the author already wrote.
            qualifier = written[:-1].rstrip()
        result = []
        for relation in relations:
            names = [f.column.name for f in relation.shape.fields]
            if len(relation.bindings) != len(names):
                return ""
            prefix = qualifier
            if len(relations) > 1:
                prefix = relation.qualifier + "." if relation.qualifier else ""
                if prefix and len(self.qualified(relations, relation.parts)) != 1:
                    return ""
                if not prefix and any(
                    self.analysis.key(name) in other.bindings
                    for name in names for other in relations if other is not relation
                ):
                    return ""
            result.extend(prefix + quote_identifier(name) for name in names)
        return ", ".join(result)

    def field(self, projection: exp.Expr, resolved: dict[int, ColumnLineage], fallback: str) -> ColumnLineage | None:
        value = projection.this if isinstance(projection, exp.Alias) else projection
        value = value.unnest() if isinstance(value, exp.Paren) else value
        if isinstance(value, (exp.Columns, exp.Unnest, exp.Explode, exp.Aliases)):
            return None
        if isinstance(projection, exp.Alias) and isinstance(projection.args.get("alias"), exp.Identifier):
            name = self.name(projection.args["alias"])
        elif isinstance(value, exp.Column) and isinstance(value.this, exp.Identifier):
            name = self.name(value.this)
        elif (self.analysis.dialect == "postgres" and isinstance(value, exp.Cast)
              and isinstance(value.this, exp.Column) and isinstance(value.this.this, exp.Identifier)):
            name = self.name(value.this.this)
        elif fallback:
            name = fallback
        else:
            # Keep only provable names; default expression labels vary by dialect.
            return None
        definition = None
        if isinstance(projection, exp.Alias) and (span := _span(projection.args['alias'])):
            definition = ColumnDefinition(*self.shadow.span(*span))
        elif projection is value and isinstance(value, exp.Column) and (span := _span(value.this)) is not None:
            start, end = self.shadow.span(*span)
            definition = ColumnDefinition(start, end, alias_at=end)
        direct = resolved.get(id(value))
        if direct is not None:
            transformation = direct.transformation
            if transformation == 'passthrough' and name != direct.column.name:
                transformation = 'renamed'
            return replace(direct, column=replace(direct.column, name=name), definition=definition,
                           name_from=None if isinstance(projection, exp.Alias) else direct.name_from,
                           transformation=transformation)
        inputs = []
        aggregated = False
        for node in walk_in_scope(value):
            aggregated |= isinstance(node, exp.AggFunc)
            if isinstance(node, exp.Query):
                child = self.outputs.get(id(node.unnest()), _Shape()) if isinstance(node, exp.Subquery) else _Shape()
                if child.complete and len(child.fields) == 1:
                    inputs.extend(child.fields[0].origins)
                    aggregated |= child.fields[0].transformation == 'aggregated'
            elif (field := resolved.get(id(node))) is not None:
                inputs.extend(field.origins)
                aggregated |= field.transformation == 'aggregated'
            if len(inputs) > _MAX_TOKENS:
                inputs = []
                break
        implicit = resolved.get(id(value.this)) if isinstance(value, exp.Cast) and not isinstance(projection, exp.Alias) else None
        return ColumnLineage(ColumnDef(name, self.type_of(value, resolved)), _deduplicate(inputs),
                             implicit.name_from if implicit is not None else None, definition,
                             'aggregated' if aggregated else 'derived/expression', operation=value.key)

    def type_of(self, value: exp.Expr, resolved: dict[int, ColumnLineage] | None = None) -> str:
        value = value.unnest()
        if resolved and (field := resolved.get(id(value))) is not None:
            return field.column.type
        if self.analysis.dialect == 'postgres':
            if isinstance(value, exp.Window) and isinstance(value.this, (exp.Filter, exp.AggFunc, exp.RowNumber)):
                return self.type_of(value.this, resolved)
            if isinstance(value, exp.Filter) and isinstance(value.this, exp.AggFunc):
                return self.type_of(value.this, resolved)
            if isinstance(value, exp.RowNumber) and self.intrinsic(value, 'row_number') and not value.args:
                return 'bigint'
            if isinstance(value, exp.Is) and isinstance(value.expression, (exp.Null, exp.Boolean)):
                return 'boolean'
            if isinstance(value, (exp.And, exp.Or)) and self.comparison_family(value.this, resolved) == 'boolean':
                if self.comparison_family(value.expression, resolved) == 'boolean':
                    return 'boolean'
            if isinstance(value, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
                family = self.comparison_family(value.this, resolved)
                if family and family == self.comparison_family(value.expression, resolved):
                    return 'boolean'
            if isinstance(value, exp.Case):
                # Untyped NULL arms do not choose an alternative result type. Do not
                # propagate typmods or domains through PostgreSQL common-type selection.
                branches = [arm.args['true'] for arm in value.args['ifs']]
                if value.args.get('default') is not None:
                    branches.append(value.args['default'])
                casts = [v for v in branches if not isinstance(v, exp.Null)]
                if len(casts) == 1 and isinstance(cast := casts[0], exp.Cast) and (
                    not cast.to.expressions and cast.to.this not in {exp.DType.USERDEFINED, exp.DType.ARRAY}
                ):
                    return self.type_of(cast)
        if isinstance(value, exp.Cast) and isinstance(value.to, exp.DataType):
            return value.to.sql(dialect=self.analysis.dialect)
        if isinstance(value, exp.Count):
            return "integer" if self.analysis.dialect == "sqlite" else "bigint"
        if isinstance(value, exp.Boolean):
            return "integer" if self.analysis.dialect == "sqlite" else "boolean"
        if isinstance(value, exp.CurrentDate):
            return "text" if self.analysis.dialect == "sqlite" else "date"
        if isinstance(value, exp.Literal):
            if value.is_string:
                return "varchar" if self.analysis.dialect == "duckdb" else "text"
            if value.is_int and len(value.this) <= 19:
                number = int(value.this)
                if self.analysis.dialect == "sqlite":
                    return "integer" if number < 2**63 else "real"
                if number < 2**31:
                    return "integer"
                if number < 2**63:
                    return "bigint"
            if self.analysis.dialect == "postgres":
                return "numeric"
            if self.analysis.dialect == "sqlite":
                return "real"
        return ""

    def comparison_family(self, value: exp.Expr, resolved: dict[int, ColumnLineage] | None) -> str:
        value = value.unnest()
        if isinstance(value, exp.Coalesce) and self.intrinsic(value, 'coalesce'):
            first = self.comparison_family(value.this, resolved)
            return first if first and all(self.comparison_family(v, resolved) == first for v in value.expressions) else ''
        typ = self.type_of(value, resolved).lower()
        if typ in {'int', 'int2', 'int4', 'int8', 'smallint', 'integer', 'bigint', 'decimal', 'numeric'}:
            return 'number'
        if typ in {'text', 'varchar', 'character varying'}:
            return 'text'
        if typ in {'date', 'timestamp', 'timestamp without time zone', 'timestamptz', 'timestamp with time zone'}:
            return 'date/time'
        return 'boolean' if typ in {'bool', 'boolean'} else ''

    def union(self, scope: Scope) -> _Shape:
        branches = [self.outputs.get(id(branch.expression), _Shape()) for branch in scope.set_operation_scopes]
        if len(branches) != 2:
            return self.unsupported()
        left, right = branches
        if not (left.complete and right.complete and len(left.fields) == len(right.fields)):
            return self.unsupported()
        fields = tuple(replace(a, column=replace(a.column, type=a.column.type if a.column.type == b.column.type else ''),
                               origins=_deduplicate((*a.origins, *b.origins)),
                               transformation='derived/expression', operation='union') for a, b in zip(left.fields, right.fields))
        return _Shape(fields, True)


class _FieldProjection(_Projection):
    """Inspect authored scopes without expanding the authority used for edits."""

    field_only = True
    insights: list[Insight] | None = None
    binding_problems: list[Diagnostic] | None = None

    def project_scopes(self, scopes: list[Scope]) -> None:
        self.outer_views = {}
        self.binding_inputs: dict[int, tuple[_Relation, ...]] = {}
        super().project_scopes(scopes)
        if self.binding_problems is not None:
            _SelectBindings(self, self.binding_problems).check(scopes, self.binding_inputs)
        if self.insights is not None:
            for scope in scopes:
                parent = scope.expression.parent
                if (isinstance(parent, (exp.Subquery, exp.CTE))
                        and isinstance(alias := parent.args.get('alias'), exp.TableAlias) and alias.columns):
                    shape = self.outputs[id(scope.expression)]
                    if shape.complete:
                        for token, field in zip(alias.columns, shape.fields):
                            self.publish(token, field, 'Named output of ' + parent.alias)

    def physical(self, parts: tuple[str, ...], qualifier: str, label: str) -> tuple[_Shape, str, TableDef | None]:
        table = self.analysis.alias_table(parts)
        if table is None:
            matches = (self.analysis.physical_resources or {}).get(parts, ())
            if len(parts) > 1 and len(matches) == 1 and (proof := self.analysis.field_resources.get(matches[0].key)):
                return proof, f'Project relation {matches[0].relation} ({matches[0].label})', None
            return _Shape(), label, None
        if (self.analysis.dialect != 'postgres' and not table.name.isascii()
                and table.name.lower() != table.name.translate(_ASCII_FOLD)):
            return _Shape(), label, None
        if table.name not in self.analysis.field_tables:
            self.analysis.field_tables[table.name] = _shape(table.columns, table.name,
                                                           complete=self.analysis.schema.has_complete_columns(table))
        return self.analysis.field_tables[table.name], table.name, table

    def resource(self, resource: DbtResource) -> _Shape:
        return self.analysis.field_resources.get(resource.key, _Shape())

    def cte_shape(self, source: Scope | exp.Expr, relation: exp.Table) -> _Shape | None:
        if len(relation.parts) != 1:
            return None  # Qualified physical names cannot bind to a CTE.
        body = source.expression if isinstance(source, Scope) else None
        if body is not None and isinstance(body.parent, exp.CTE):
            siblings = body.parent.parent
            if not isinstance(siblings, exp.With) or sum(c.alias == relation.name for c in siblings.expressions) != 1:
                return _Shape()
        if self.analysis.dialect == 'sqlite':
            # SQLite can see later CTEs; SQLGlot's source map is declaration-ordered.
            node = relation.parent
            while node is not None:
                if isinstance(node, exp.With):
                    matches = [cte for cte in node.expressions if cte.alias == relation.name]
                    if matches:
                        if len(matches) != 1 or matches[0].this is not body:
                            return _Shape()
                        break
                node = node.parent
        return super().cte_shape(source, relation)

    def token(self, node: exp.Expr) -> tuple[int, int] | None:
        span = _span(node)
        if span is None or not 0 <= span[0] < span[1] <= self.shadow.length:
            return None
        first = bisect_right(self.shadow.starts, span[0]) - 1
        if self.shadow.pieces[first].synthetic or first != bisect_right(self.shadow.starts, span[1] - 1) - 1:
            return None
        return self.shadow.span(*span)

    def publish(self, node: exp.Expr, field: ColumnLineage | None, detail: str,
                *, alias_definition: tuple[int, int] | None = None) -> None:
        if self.insights is None or len(self.insights) >= _MAX_TOKENS:
            return
        identifier = node.this if isinstance(node, exp.Column) else node
        if not isinstance(identifier, exp.Identifier) or (span := self.token(identifier)) is None:
            return
        first = self.token(node.parts[0]) if isinstance(node, exp.Column) else span
        if first is None or first[0] > span[0]:
            return
        title = self.shadow.original[slice(*span)][:256]
        lines = [detail[:512]] if detail else []
        if field is not None:
            if field.column.type:
                title += ': ' + field.column.type
            kind = getattr(field, 'kind', 'Field')
            if kind != 'Field':
                lines.append(kind)
            if field.origins:
                sources = ', '.join(f'{o.relation[:256]}.{o.column[:256]}' for o in field.origins[:8])
                if len(field.origins) > 8:
                    sources += f' (+{len(field.origins) - 8} more)'
                lines.append(('From: ' if kind == 'Field' else 'Known inputs: ') + sources)
            if getattr(field, 'partial', False):
                lines.append('Not all source columns could be verified offline.')
            elif not field.origins and kind not in {'Constant expression', 'UNION output'}:
                lines.append('No individual source column verified offline.')
            if field.column.doc:
                lines.append(field.column.doc[:1024])
        note = '\n'.join(lines)
        self.insights.append(Insight(*span, title + '\n' + note, title, note=note,
                                     column_reference_start=first[0], alias_definition=alias_definition))

    def views(self, select: exp.Select, relations: tuple[_Relation, ...]
              ) -> dict[int, tuple[tuple[_Relation, ...], bool] | None]:
        start = 0
        merged = group_merged = False
        # FROM expressions and LIMIT/OFFSET do not share the SELECT-list namespace.
        views: dict[int, tuple[tuple[_Relation, ...], bool] | None] = {
            id(select.args[k]): None for k in ('from_', 'limit', 'offset') if select.args.get(k) is not None
        }
        for i, join in enumerate(select.args.get('joins') or (), 1):
            views[id(join)] = None
            if set(join.args) == {'this'} and self.analysis.dialect != 'sqlite':
                start, group_merged = i, False  # Comma joins bind more loosely than JOIN ... ON.
            if (on := join.args.get('on')) is not None:
                views[id(on)] = relations[start:i + 1], group_merged
            using = bool(join.args.get('using') or join.method == 'NATURAL')
            merged |= using
            group_merged |= using
        views[id(select)] = relations, merged
        return views

    @staticmethod
    def visible(node: exp.Expr, views: dict[int, tuple[tuple[_Relation, ...], bool] | None]
                ) -> tuple[tuple[_Relation, ...], bool] | None:
        current: exp.Expr | None = node
        while current is not None:
            if id(current) in views:
                return views[id(current)]
            current = current.parent
        return None

    def bind(self, node: exp.Column, relations: tuple[_Relation, ...], merged: bool,
             outer: list[tuple[tuple[_Relation, ...], bool]]) -> tuple[ColumnLineage | None, str]:
        key = self.analysis.key(node.name)
        qualifier = tuple(part.name for part in node.parts[:-1])
        for visible, merged in ((relations, merged), *outer):
            owners = self.qualified(visible, qualifier) if qualifier else visible
            if qualifier and len(owners) > 1:
                return None, 'Ambiguous relation qualifier.'
            if qualifier and not owners and self.analysis.dialect == 'duckdb' and any(
                qualifier[0] in r.bindings or not r.shape.complete for r in visible
            ):
                return None, 'Source unverified: the qualifier could name a struct field.'
            hits = [r for r in owners if key in r.bindings]
            if not qualifier and merged and _coalesced(hits, key):
                return None, 'Source unverified: this join may merge matching input fields.'
            if len(hits) > 1 or any(r.bindings[key] is None for r in hits):
                return None, 'Ambiguous field in the visible inputs.'
            if not qualifier and len(owners) > 1 and (merged or any(not r.shape.complete for r in owners)):
                return None, 'Source unverified: the visible inputs overlap or have incomplete metadata.'
            if hits:
                field = hits[0].bindings[key]
                if field is not None and self.analysis.dialect != 'postgres' and (
                    field.column.name.translate(_ASCII_FOLD) != self.name(node.this).translate(_ASCII_FOLD)
                ):
                    break
                return field, 'Input: ' + hits[0].label
            if qualifier and len(owners) == 1:
                return None, 'Field unverified in ' + owners[0].label
            if not qualifier and any(not r.shape.complete for r in owners):
                break  # A local binding or incomplete namespace can mask an outer field.
        return None, 'Source unverified: no matching field in the known visible inputs.'

    def select(self, scope: Scope, select: exp.Select, outer_names: list[str]) -> _Shape:
        relations = self.sources(scope, select)
        if self.binding_problems is not None and relations is not None:
            self.binding_inputs[id(select)] = relations
        if relations is None:
            if self.insights is not None:
                for node in scope.walk():
                    if isinstance(node, exp.Column) and not node.is_star:
                        self.publish(node, None, 'Source unverified: ambiguous or unsupported relation bindings.')
            return _Shape()
        views = self.views(select, relations)
        outer = []
        child = scope
        while child.is_subquery and child.can_be_correlated and (parent := child.parent) is not None:
            if not isinstance(parent.expression, exp.Select):
                break
            if id(parent) not in self.outer_views:
                inputs = self.sources(parent, parent.expression)
                self.outer_views[id(parent)] = self.views(parent.expression, inputs) if inputs is not None else None
            parent_views = self.outer_views[id(parent)]
            if parent_views is None or (view := self.visible(child.expression, parent_views)) is None:
                break
            outer.append(view)
            child = parent
        aliases = {self.analysis.key(p.alias) for p in select.expressions if isinstance(p, exp.Alias)}
        deferred = []
        resolved: dict[int, ColumnLineage] = {}
        immediate: dict[int, str] = {}
        for node in scope.walk():
            if not isinstance(node, exp.Column) or not all(isinstance(p, exp.Identifier) for p in node.parts):
                continue
            if (view := self.visible(node, views)) is None:
                continue
            if not node.table and self.analysis.key(node.name) in aliases and self.alias_sensitive(node, select):
                deferred.append(node)
                continue
            field, detail = self.bind(node, *view, outer)
            if field is not None:
                resolved[id(node)] = field
                immediate[id(node)] = detail
            if self.analysis.dialect == 'postgres' and (field is None or getattr(field, 'partial', False)):
                self.unverified_input = True  # Includes references used only in a predicate or window.
            self.publish(node, field, detail)
        full = views[id(select)]
        assert full is not None
        shape = self.projections(select, relations, full[1], resolved, outer_names)
        # An unknown star or dialect-generated output name could also contribute a
        # duplicate. Only a complete projection proves uniqueness to its consumer.
        outputs: dict[str, ColumnLineage | None] = {}
        for field in shape.fields:
            key = self.analysis.key(field.column.name)
            outputs[key] = field if key not in outputs else None
        for node in deferred:
            order = (isinstance(node.parent, exp.Ordered) and node.parent.this is node
                     and node.parent.parent is select.args.get('order'))
            key = self.analysis.key(node.name)
            field = outputs.get(key) if shape.complete and order else None
            alias_def = ((field.definition.start, field.definition.end)
                         if field is not None and field.definition is not None else None)
            self.publish(node, field, 'Output alias' if field is not None else 'Output alias or input field: binding unverified.',
                         alias_definition=alias_def)
        if self.insights is not None:
            definitions = {(f.definition.start, f.definition.end): f for f in shape.fields if f.definition is not None}
            for p in select.expressions:
                if (isinstance(p, exp.Alias) and isinstance(alias := p.args.get('alias'), exp.Identifier)
                        and (span := self.token(alias)) is not None):
                    field = definitions.get(span)
                    if field is not None:
                        inputs = dict.fromkeys(immediate[id(n)] for n in walk_in_scope(p.this) if id(n) in immediate)
                        self.publish(alias, field, '\n'.join(('Output alias', *islice(inputs, 8))))
        if self.analysis.document and not shape.complete:
            # A restricted inventory proves its visible fields, but YAML alone cannot expand a star.
            return replace(shape, fields=tuple(f for f in shape.fields
                                               if f.definition is not None or not getattr(f, 'declared_only', False)))
        return shape if shape.complete else _Shape()

    def field(self, projection: exp.Expr, resolved: dict[int, ColumnLineage], fallback: str) -> ColumnLineage | None:
        field = super().field(projection, resolved, fallback)
        if field is None:
            return None
        value = (projection.this if isinstance(projection, exp.Alias) else projection).unnest()
        if isinstance(value, exp.Column) and id(value) in resolved:
            return field
        constant = self.constant(value)
        kind = 'Constant expression' if constant else 'Field' if isinstance(value, exp.Column) else 'Computed expression'
        partial = any(isinstance(node, exp.Query) or isinstance(node, exp.Column) and (
            id(node) not in resolved or getattr(resolved[id(node)], 'partial', False)) for node in walk_in_scope(value))
        operation = '' if isinstance(value, exp.Column) else kind if constant else f'{kind} ({value.key.upper()})'
        return _FieldEvidence(field.column, field.origins, definition=field.definition, kind=kind, partial=partial,
                              local_expression=operation, transformation=field.transformation)

    @staticmethod
    def constant(value: exp.Expr) -> bool:
        if isinstance(value, (exp.Paren, exp.Neg, exp.Not, exp.Cast)):
            return _FieldProjection.constant(value.this)
        if isinstance(value, exp.Binary):
            return _FieldProjection.constant(value.this) and _FieldProjection.constant(value.expression)
        return isinstance(value, (exp.Literal, exp.Null, exp.Boolean))

    def union(self, scope: Scope) -> _Shape:
        shape = super().union(scope)
        if not shape.complete:
            return shape
        left, right = (self.outputs[id(branch.expression)] for branch in scope.set_operation_scopes)
        fields = tuple(_FieldEvidence(f.column, f.origins, kind='UNION output', local_expression='UNION output',
                                      transformation=f.transformation,
                                      partial=getattr(a, 'partial', False) or getattr(b, 'partial', False))
                       for f, a, b in zip(shape.fields, left.fields, right.fields))
        order = scope.expression.args.get('order')
        if self.insights is not None and order is not None:
            for term in order.expressions:
                column = term.this
                if isinstance(column, exp.Column) and not column.table and isinstance(column.this, exp.Identifier):
                    matches = [f for f in fields if self.analysis.key(f.column.name) == self.analysis.key(column.name)]
                    self.publish(column, matches[0] if len(matches) == 1 else None,
                                 'UNION output name' if len(matches) == 1 else 'UNION output name unverified.')
        return replace(shape, fields=fields)


# Nearest SELECT first. None marks a namespace whose names we cannot enumerate.
_BindingLevels = tuple[tuple[tuple[_Relation, ...], bool] | None, ...]


class _SelectBindings:
    def __init__(self, fields: _FieldProjection, problems: list[Diagnostic]) -> None:
        self.fields, self.problems = fields, problems
        self.dialect = fields.analysis.dialect
        self.contexts: dict[int, _BindingLevels] = {}
        self.seen: set[tuple[int, int]] = set()

    def report(self, node: exp.Expr, message: str) -> None:
        if len(self.problems) < 128 and (span := self.fields.token(node)) is not None and span not in self.seen:
            self.seen.add(span)
            self.problems.append(Diagnostic(*span, message, 'SQL'))

    def visible(self, node: exp.Expr) -> _BindingLevels:
        current: exp.Expr | None = node
        while current is not None:
            if (levels := self.contexts.get(id(current))) is not None:
                return levels
            if isinstance(current, exp.With) and isinstance(current.parent, _DML):
                return ()  # A statement's WITH definitions do not see its write target.
            if isinstance(current, (exp.Update, exp.Delete, exp.Merge)) or (
                isinstance(current, exp.Create) and current.kind not in {'VIEW', 'TABLE'}
            ):
                return (None,)  # Write targets and routine parameters are not SELECT inputs.
            current = current.parent
        return ()

    def check(self, scopes: list[Scope], inputs: dict[int, tuple[_Relation, ...]]) -> None:
        # Shapes are projected bottom-up. Install namespaces top-down so a nested
        # SELECT inherits precisely the context at its use, not all parent inputs.
        for scope in reversed(scopes):
            select = scope.expression
            if not isinstance(select, exp.Select):
                continue
            outer = self.visible(select)
            if (with_ := select.args.get('with_')) is not None:
                self.contexts[id(with_)] = outer
                declared: set[str] = set()
                for cte in with_.expressions:
                    alias = cte.args.get('alias')
                    if isinstance(alias, exp.TableAlias) and isinstance(alias.this, exp.Identifier):
                        if alias.name in declared:
                            self.report(alias.this, f'Duplicate CTE name {alias.name!r} in this WITH clause.')
                        declared.add(alias.name)
            joins = select.args.get('joins') or ()
            from_ = select.args.get('from_')
            sources = ([from_.this] if from_ else []) + [j.this for j in joins]
            if (len(sources) > _MAX_RELATIONS or select.args.get('laterals') or any(
                j.side in {'SEMI', 'ANTI'} or j.kind in {'SEMI', 'ANTI'} or j.args.get('pivots') for j in joins
            ) or any(r.args.get('joins') or r.args.get('pivots') or r.args.get('rows_from') or
                     isinstance(r, exp.Subquery) and not isinstance(r.unnest(), exp.Query) for r in sources)):
                self.contexts[id(select)] = (None,)
                continue
            relations = inputs.get(id(select))
            if relations is None:
                # Some sources (e.g. LATERAL, VALUES, duplicate aliases) cannot
                # provide lineage. Their explicitly authored range names still bind.
                relations = tuple(self.range_only(r) for r in sources)
            views = self.fields.views(select, relations)
            for site, view in views.items():
                self.contexts[site] = (view, *outer) if view is not None else outer
            prior: dict[str, exp.Expr] = {}
            merged_left = False
            for i, source in enumerate(sources):
                join = joins[i - 1] if i else None
                relation = relations[i]
                lateral = (isinstance(source, (exp.Lateral, exp.Unnest)) or
                           isinstance(source, exp.Table) and isinstance(source.this, exp.Func) or
                           self.dialect == 'duckdb')
                self.contexts[id(source)] = (((relations[:i], merged_left), *outer) if lateral and join is not None and
                                             join.side not in {'RIGHT', 'FULL'} else outer)
                if (self.fields.analysis.schema.fns and isinstance(source, (exp.Table, exp.Lateral)) and
                        isinstance(source.this, exp.Func) and (call := self.fields.token(source.this)) is not None and
                        self.fields.analysis.schema.fn_by_name(self.fields.shadow.original[slice(*call)].strip('"'))):
                    self.contexts[id(source)] = (None,)  # Local calls accept relation/identifier arguments.
                if relation.parts:
                    name = relation.parts[-1]
                    other = prior.get(name)
                    if (other is not None and self.dialect == 'postgres' and
                            (source.alias or other.alias or
                             isinstance(source, exp.Table) and isinstance(other, exp.Table) and source.parts == other.parts)):
                        alias = source.args.get('alias')
                        self.report(alias.this if isinstance(alias, exp.TableAlias) else source.this,
                                    f'Duplicate relation name {name!r} in this SELECT.')
                    prior[name] = source
                if join is not None:
                    for key in join.args.get('using') or ():
                        if not isinstance(key, exp.Identifier):
                            continue
                        for side, group in (('left', relations[:i]), ('right', (relation,))):
                            if (key.name not in _IMPLICIT_COLUMNS.get(self.dialect, ()) and group and
                                    all(r.shape.complete and key.name not in r.bindings for r in group)):
                                self.report(key, f'JOIN USING column {key.name!r} is not in the known {side} input schema.')
                    merged_left |= bool(join.args.get('using') or join.method == 'NATURAL')
            aliases = {p.alias for p in select.expressions if isinstance(p, exp.Alias)}
            shape = self.fields.outputs.get(id(select), _Shape())
            outputs = {self.fields.analysis.key(f.column.name) for f in shape.fields} | aliases
            for node in scope.walk():
                if isinstance(node, exp.Column) and isinstance(node.this, (exp.Identifier, exp.Star)) and all(
                    isinstance(p, exp.Identifier) for p in node.parts[:-1]
                ):
                    self.column(node, select, aliases, outputs, shape.complete)

    def range_only(self, source: exp.Expr) -> _Relation:
        if source.alias:
            parts = (source.alias,)
        elif isinstance(source, exp.Table) and all(isinstance(p, exp.Identifier) for p in source.parts):
            parts = tuple(p.name for p in source.parts)
            if parts and parts[-1] in self.fields.shadow.refs:
                parts = ()
        else:
            parts = ()  # An implicit function or derived-table name may be dialect-generated.
        return _Relation(parts, '', _Shape(), {})

    def column(self, node: exp.Column, select: exp.Select, aliases: set[str], outputs: set[str], complete: bool) -> None:
        name = node.name
        qualifier = tuple(p.name for p in node.parts[:-1])
        if not qualifier and name in _IMPLICIT_COLUMNS.get(self.dialect, ()):
            return
        if isinstance(node.parent, exp.Abs) and (span := self.fields.token(node.parts[0])) and (
            span[0] > 0 and self.fields.shadow.original[span[0] - 1] == '@'
        ):
            return  # DuckDB parses a saved-function @parameter as its prefix absolute-value operator.
        if not qualifier and not node.this.quoted and self.dialect in {'postgres', 'duckdb'} and name in {
            'user', 'current_role', 'system_user', 'current_catalog', 'current_schema', 'current_user', 'session_user',
        }:
            return
        parent = node
        while parent is not select and parent.parent is not None:
            if isinstance(parent.parent, (exp.Lambda, exp.Comprehension, exp.Star)) or (
                isinstance(parent.parent, exp.Collate) and parent.arg_key == 'expression'
            ):
                return  # The node is not necessarily an input-column reference.
            parent = parent.parent
        if not qualifier:
            if name in aliases and self.dialect != 'postgres' and self.fields.alias_sensitive(node, select):
                return
            # PostgreSQL resolves a stand-alone sort/group name to an output,
            # not arbitrary expressions or references in WHERE/HAVING.
            base = node
            while isinstance(base.parent, exp.Paren):
                base = base.parent
            clause = base.parent
            distinct = select.args.get('distinct')
            output_clause = (isinstance(clause, exp.Ordered) and clause.parent is select.args.get('order') or
                             clause is select.args.get('group') or
                             isinstance(distinct, exp.Distinct) and clause is distinct.args.get('on'))
            if output_clause and (name in outputs or not complete):
                return  # A dialect-generated label (e.g. SELECT count(*) ORDER BY count) can bind.
        levels = self.visible(node)
        for view in levels:
            if view is None:
                return
            visible, merged = view
            owners = self.fields.qualified(visible, qualifier) if qualifier else visible
            if qualifier:
                if len(owners) > 1:
                    if self.dialect == 'postgres':
                        self.report(node.parts[-2], f'Ambiguous relation qualifier {qualifier[-1]!r}.')
                    return
                if self.dialect == 'duckdb' and (qualifier[0] in aliases or any(
                    not r.shape.complete or qualifier[0] in r.bindings or
                    len(qualifier) > 1 and r.parts[-1:] == qualifier[:1] for r in visible
                )):
                    return  # The first identifier can be a STRUCT instead of a relation.
                if not owners:
                    if any(not r.parts or len(qualifier) > 1 and r.parts[-1] == qualifier[-1] for r in visible):
                        return  # A schema-qualified spelling of an unqualified physical input may be legal.
                    continue
                if node.is_star or name in _IMPLICIT_COLUMNS.get(self.dialect, ()):
                    return
            elif any(r.parts[-1:] == (name,) for r in owners):
                return  # Whole-row reference.
            hits = [r for r in owners if name in r.bindings]
            if hits:
                duplicate = any(r.bindings[name] is None for r in hits) if self.dialect == 'postgres' else False
                if duplicate or (len(hits) > 1 and (qualifier or not merged or not _coalesced(hits, name))):
                    self.report(node.this, f'Column {name!r} is ambiguous in the visible inputs.')
                return
            if any(not r.shape.complete or self.dialect != 'postgres' and len(r.bindings) != len(r.shape.fields)
                   for r in owners):
                return  # SQLite/DuckDB can auto-rename duplicate derived output names.
            if qualifier:
                self.report(node.this, f'Column {name!r} is not in the known input schema for {qualifier[-1]!r}.')
                return
        if qualifier:
            names = dict.fromkeys(r.parts[-1] for level in levels if level for r in level[0] if r.parts)
            hint = ' Visible inputs: ' + ', '.join(islice(names, 8)) + '.' if names else ''
            self.report(node.parts[-2], f'Unknown relation qualifier {qualifier[-1]!r} in this scope.' + hint)
        elif self.dialect != 'sqlite' or not node.this.quoted or not (
            (span := self.fields.token(node.this)) and self.fields.shadow.original.startswith('"', span[0])
        ):
            self.report(node.this, f'Column {name!r} is not in the known input schema.')


def documentation_projection(index: DbtIndex, resource: DbtResource, dialect: str,
                             schema: SchemaContext) -> tuple[tuple[ColumnLineage, ...], bool]:
    """Use editor field inspection on one authored query, never a compiled or YAML output list."""
    if not resource.path.lower().endswith('.sql'):
        return (), False
    text = index.read(resource.path)
    if len(text) > _MAX_CHARS:
        return (), False
    analysis = _Analysis(index, dialect, schema, document=True)
    analysis.active.add(resource.key)
    inspected: list[_Shape] = []
    analysis.sql(text, package=resource.package, inspected=inspected)
    if not inspected:
        return (), False
    shape = inspected[0]
    return shape.fields, (shape.complete and not shape.limited and not index.unresolved.get(resource.key)
                          and not any(getattr(field, 'partial', False) for field in shape.fields))


def analyze_file(index: DbtIndex | None, path: str, text: str, dialect: str, schema: SchemaContext) -> DbtAnalysis:
    """Analyze this exact draft, with offline graph and catalog metadata only."""
    suffix = PurePosixPath(path).suffix.lower()
    if len(text) > _MAX_CHARS:
        return DbtAnalysis(coverage_note="Not analyzed: draft exceeds the offline character limit.")
    if suffix in {".yaml", ".yml"}:
        return _yaml_analysis(text)
    if suffix != ".sql":
        return DbtAnalysis(coverage_note="Not analyzed: unsupported file type.")
    analysis = _Analysis(index, dialect, schema)
    own = index.for_path(path) if index else ()
    analysis.active.update(resource.key for resource in own)
    packages = {resource.package for resource in own}
    warnings = _Warnings(text)
    shape, result = analysis.sql(text, package=next(iter(packages)) if len(packages) == 1 else None,
                                 warnings=warnings, own_resource=own[0] if len(own) == 1 else None)
    if len(own) == 1:
        expected = {analysis.key(column.name): column.type for column in own[0].columns if column.type}
        for field in shape.fields:
            site, column = field.definition, field.column
            if site is not None and (declared := expected.get(analysis.key(column.name))):
                if types_incompatible(column.type, declared, dialect=analysis.dialect):
                    warnings.add(site.start, site.end,
                                 f'Output {column.name!r} has known type {column.type}; properties declare {declared}.',
                                 'dbt')
        shape = analysis.enrich(shape, own[0].columns)
    return _with_feedback(
        result,
        shape,
        warnings,
        dynamic_jinja_constructs=_detect_dynamic_jinja_constructs(text),
        row_influences=_extract_row_influences(text, index, dialect),
    )


_DYNAMIC_JINJA_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\{%-?\s*for\b", re.IGNORECASE), "for loop ({% for %})"),
    (re.compile(r"\{%-?\s*if\b", re.IGNORECASE), "conditional block ({% if %})"),
    (re.compile(r"\brun_query\s*\(", re.IGNORECASE), "run_query()"),
    (re.compile(r"\b(?:dbt_utils\.)?union_relations\s*\(", re.IGNORECASE), "dbt_utils.union_relations()"),
    (re.compile(r"\b(?:adapter\.)?get_columns_in_relation\s*\(", re.IGNORECASE), "adapter.get_columns_in_relation()"),
    (re.compile(r"\b(?:dbt_utils\.)?star\s*\(", re.IGNORECASE), "dbt_utils.star()"),
    (re.compile(r"\bvar\s*\(", re.IGNORECASE), "var()"),
)
_INFLUENCE_JINJA_COMMENT = re.compile(r"\{#[\s\S]*?#\}")
_INFLUENCE_JINJA_CONFIG = re.compile(r"\{\{[-+]?\s*config\s*\([\s\S]*?\)\s*[-+]?\}\}", re.IGNORECASE)
_INFLUENCE_JINJA_BLOCK = re.compile(r"\{%[\s\S]*?%\}")
_INFLUENCE_JINJA_EXPR = re.compile(r"\{\{[\s\S]*?\}\}")


def _detect_dynamic_jinja_constructs(text: str) -> tuple[str, ...]:
    """Identify dynamic Jinja constructs that prevent complete static column/edge resolution."""
    if not text or ("{{" not in text and "{%" not in text):
        return ()
    stripped = _INFLUENCE_JINJA_COMMENT.sub("", text)
    found: list[str] = []
    for pattern, label in _DYNAMIC_JINJA_PATTERNS:
        if pattern.search(stripped):
            found.append(label)
    if any(call.dynamic for call in template_calls(text)):
        found.append("dynamic ref()/source()")
    return tuple(dict.fromkeys(found))


def _unique_columns_for_resource(index: DbtIndex | None, resource: DbtResource | None) -> frozenset[str]:
    if index is None or resource is None:
        return frozenset()
    cols: set[str] = set()
    for test in index.tests.get(resource.key, ()):
        tname = test.type.rsplit(".", 1)[-1].casefold()
        if tname in {"unique", "primary_key"} and test.column:
            cols.add(test.column.casefold())
    return frozenset(cols)


def _extract_row_influences(text: str, index: DbtIndex | None, dialect: str) -> tuple[RowInfluence, ...]:
    """Extract structural join fanout risks, WHERE/HAVING/QUALIFY filters, and GROUP BY grain shifts.

    Strictly separate from value-origin ColumnLineage so column_edges stay unpolluted.
    """
    if not text or len(text) > _MAX_CHARS:
        return ()
    # Substitute literal {{ ref(...) }} / {{ source(...) }} tags with deterministic placeholder
    # table names while mapping them back to indexed resources for unique-key verification.
    placeholder_map: dict[str, tuple[str, DbtResource | None]] = {}
    counter = 0

    def _replace_jinja_expr(match: re.Match[str]) -> str:
        nonlocal counter
        tag_text = match.group(0)
        calls = template_calls(tag_text)
        if len(calls) == 1 and not calls[0].dynamic:
            call = calls[0]
            ph = f"__dp_rel_{counter}"
            counter += 1
            res = (
                index.resolve(call.kind, call.args, call.kwargs, package=index.package)
                if index is not None
                else None
            )
            display_rel = (
                (f"{res.source}.{res.name}" if res.kind == "source" and res.source else res.name)
                if res is not None
                else (call.args[-1] if call.args else ph)
            )
            placeholder_map[ph.casefold()] = (display_rel, res)
            return ph
        return "__dp_expr"

    cleaned = _INFLUENCE_JINJA_COMMENT.sub(" ", text)
    cleaned = _INFLUENCE_JINJA_CONFIG.sub(" ", cleaned)
    cleaned = _INFLUENCE_JINJA_BLOCK.sub(" ", cleaned)
    cleaned = _INFLUENCE_JINJA_EXPR.sub(_replace_jinja_expr, cleaned)

    sql_dialect = {"postgres": "postgres", "duckdb": "duckdb", "sqlite": "sqlite"}.get(dialect, "postgres")
    try:
        tree = Dialect.get_or_raise(sql_dialect).parse(cleaned)
    except (ParseError, TokenError, ValueError):
        return ()
    if not tree:
        return ()

    influences: list[RowInfluence] = []
    for stmt in tree[:4]:
        if stmt is None:
            continue
        for select in stmt.find_all(exp.Select):
            # Map table aliases in this SELECT to (display_rel, DbtResource | None).
            alias_map: dict[str, tuple[str, DbtResource | None]] = {}
            from_clause = select.args.get("from_") or select.args.get("from")
            if isinstance(from_clause, exp.From) and isinstance(from_clause.this, exp.Table):
                tbl = from_clause.this
                raw_name = tbl.name
                display_rel, res = placeholder_map.get(raw_name.casefold(), (raw_name, None))
                alias = (tbl.alias or raw_name).casefold()
                alias_map[alias] = (display_rel, res)
                alias_map[raw_name.casefold()] = (display_rel, res)

            # 1) Joins and fanout risk analysis
            for join in select.args.get("joins") or ():
                if not isinstance(join, exp.Join):
                    continue
                target = join.this
                raw_name = target.name if isinstance(target, exp.Table) else target.sql(dialect=sql_dialect)[:64]
                display_rel, res = placeholder_map.get(raw_name.casefold(), (raw_name, None))
                join_alias = (target.alias if isinstance(target, exp.Table) and target.alias else raw_name).casefold()
                alias_map[join_alias] = (display_rel, res)
                alias_map[raw_name.casefold()] = (display_rel, res)

                side = (join.args.get("side") or "").upper()
                kind_kw = (join.args.get("kind") or "").upper()
                join_type = " ".join(p for p in (side, kind_kw, "JOIN") if p) or "JOIN"

                on_expr = join.args.get("on")
                using_expr = join.args.get("using")
                unique_cols = _unique_columns_for_resource(index, res)

                if kind_kw == "CROSS" or (on_expr is None and not using_expr):
                    fanout_risk = True
                    reason = "unconstrained/CROSS join (Cartesian fanout risk)"
                else:
                    # Collect columns on the joined relation referenced in equality join predicates.
                    joined_key_cols: set[str] = set()
                    if using_expr:
                        for col_ident in using_expr:
                            if hasattr(col_ident, "name") and col_ident.name:
                                joined_key_cols.add(col_ident.name.casefold())
                    if on_expr is not None:
                        for eq in on_expr.find_all(exp.EQ):
                            for side_node in (eq.left, eq.right):
                                if isinstance(side_node, exp.Column) and side_node.name:
                                    tbl_qual = (side_node.table or "").casefold()
                                    if not tbl_qual or tbl_qual in {join_alias, raw_name.casefold(), display_rel.casefold()}:
                                        joined_key_cols.add(side_node.name.casefold())
                    has_unique_guarantee = bool(unique_cols and (joined_key_cols & unique_cols))
                    fanout_risk = not has_unique_guarantee
                    if has_unique_guarantee:
                        matched_u = ", ".join(sorted(joined_key_cols & unique_cols))
                        reason = f"1:1/N:1 lookup via unique key ({matched_u})"
                    else:
                        key_hint = ", ".join(sorted(joined_key_cols)) if joined_key_cols else "join key"
                        reason = f"potential fanout — no unique test on {display_rel} ({key_hint})"

                influences.append(RowInfluence(
                    kind="join",
                    detail=f"{join_type} {display_rel}: {reason}",
                    relation=display_rel,
                    join_type=join_type,
                    fanout_risk=fanout_risk,
                    predicates=((on_expr.sql(dialect=sql_dialect)[:160],) if on_expr is not None else ()),
                ))

            # 2) Filter predicates (WHERE, HAVING, QUALIFY)
            for clause_name, clause_label in (("where", "WHERE"), ("having", "HAVING"), ("qualify", "QUALIFY")):
                clause = select.args.get(clause_name)
                if clause is None:
                    continue
                pred_sql = clause.this.sql(dialect=sql_dialect) if hasattr(clause, "this") and clause.this else clause.sql(dialect=sql_dialect)
                pred_sql = " ".join(pred_sql.split())[:180]
                cols = tuple(dict.fromkeys(c.name for c in clause.find_all(exp.Column) if c.name))
                influences.append(RowInfluence(
                    kind="filter",
                    detail=f"{clause_label} {pred_sql}",
                    predicates=(pred_sql, *cols),
                ))

            # 3) Grain-changing aggregations (GROUP BY, DISTINCT, aggregate functions)
            group = select.args.get("group")
            distinct = select.args.get("distinct")
            agg_funcs = tuple(dict.fromkeys(type(a).__name__.upper() for a in select.expressions for a in a.find_all(exp.AggFunc)))
            if group is not None or distinct is not None or agg_funcs:
                group_cols = tuple(
                    " ".join(expr.sql(dialect=sql_dialect).split())
                    for expr in (group.expressions if group is not None else ())
                )
                parts: list[str] = []
                if distinct is not None:
                    parts.append("SELECT DISTINCT")
                if group_cols:
                    parts.append("GROUP BY " + ", ".join(group_cols[:8]))
                if agg_funcs:
                    parts.append("aggregates: " + ", ".join(agg_funcs[:6]))
                influences.append(RowInfluence(
                    kind="aggregation",
                    detail=" · ".join(parts) or "Aggregation",
                    group_by=group_cols,
                ))
    return tuple(influences[:64])


def _with_feedback(
    result: DbtAnalysis,
    shape: _Shape,
    warnings: _Warnings,
    *,
    dynamic_jinja_constructs: tuple[str, ...] = (),
    row_influences: tuple[RowInfluence, ...] = (),
) -> DbtAnalysis:
    errors = {(p.start, p.end) for p in result.diagnostics if p.severity == 'error'}
    problems = set(result.diagnostics)
    problems.update(p for p in warnings.items if (p.start, p.end) not in errors or not (
        p.message.startswith('Column ') and p.message.endswith('in the known input schema.')))
    return replace(
        result,
        columns=shape.fields,
        complete=shape.complete,
        diagnostics=tuple(sorted(problems, key=lambda d: (d.start, d.end, d.message))),
        dynamic_jinja_constructs=dynamic_jinja_constructs,
        row_influences=row_influences,
    )


def analyze_native_sql(text: str, dialect: str, schema: SchemaContext, *, index: DbtIndex | None = None,
                       path: str = '') -> DbtAnalysis:
    """Advisory syntax and known JOIN key types, with no project or server access."""
    if len(text) > _MAX_CHARS:
        return DbtAnalysis(coverage_note="Not analyzed: draft exceeds the offline character limit.")
    if not text.strip():
        return DbtAnalysis(coverage_note="Not analyzed: empty SQL draft.")
    analysis = _Analysis(index, dialect, schema, native=True)
    if index is not None and path:
        analysis.active.update(resource.key for resource in index.for_path(path))
    warnings = _Warnings(text)
    shape, result = analysis.sql(text, warnings=warnings)
    return _with_feedback(result, shape, warnings)



def column_rename_sql(index: DbtIndex, path: str, text: str, changes: Mapping[tuple[str, str], str], *,
                      target: tuple[ColumnDefinition, str, str] | None = None
                      ) -> tuple[tuple[ColumnLineage, ...], tuple[tuple[int, int, str], ...]]:
    if len(text) > _MAX_CHARS:
        raise DbtError('SQL exceeds the column analysis limit.')
    analysis = _Analysis(index, index.dialect, SchemaContext())
    analysis.collect_fields = False
    analysis.active.update(resource.key for resource in index.for_path(path) if resource.path == path)
    rewrite = _ColumnRewrite(changes, target)
    shape, _ = analysis.sql(text, package=index.package, rewrite=rewrite)
    if target is not None:
        site, old, new = target
        names = [analysis.key(field.column.name) for field in shape.fields]
        if not shape.complete or names.count(analysis.key(old)) != 1 or not any(
            field.definition == site and field.column.name == old for field in shape.fields
        ):
            raise DbtError('Select a uniquely named output column in a fully known projection.')
        if analysis.key(new) in names:
            raise DbtError(f'The model already outputs a column named {new!r}.')
        identifier = quote_identifier(new)
        if site.alias_at is None:
            rewrite.edits.append((site.start, site.end, identifier))
        else:
            rewrite.edits.append((site.alias_at, site.alias_at, ' AS ' + identifier))
    return shape.fields, tuple(rewrite.edits)
