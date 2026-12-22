"""Bounded editor intelligence for dbt drafts. Nothing here renders or runs SQL."""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator, Mapping
from dataclasses import replace
from itertools import product
from pathlib import PurePosixPath
import re

from jinja2 import Environment, TemplateSyntaxError, nodes
from jinja2.ext import Extension
from jinja2.parser import Parser
from sqlglot import Dialect, exp
from sqlglot.errors import OptimizeError, ParseError, TokenError
import yaml

from datapug_dbt.dbt import DbtError, _UniqueLoader, _refine_yaml_error, yaml_error_hint
from datapug_dbt.dbt_index import DbtCall, DbtIndex, DbtResource, _calls, _tags, template_calls
from datapug_dbt.dbt_jinja import syntax_span
from datapug_dbt.dbt_source_edits import MissingSource
from datapug.diagnostics import Diagnostic, Insight
from datapug.sql import SchemaContext, SqlError, TableDef, Token as NativeToken, lex_sql, quote_identifier, relation_parts
from datapug.sql_analysis import (
    ColumnDefinition,
    ColumnLineage,
    ColumnOrigin,
    ColumnUse,
    RowInfluence,
    SqlAnalysis as DbtAnalysis,
    StarExpansion,
    _Analysis,
    _ColumnRewrite,
    _FieldEvidence,
    _FieldProjection,
    _JINJA_TAG_OPEN,
    _MAX_CHARS,
    _MAX_FIELDS,
    _MAX_TOKENS,
    _NEWLINE,
    _OpaqueCommand,
    _Projection,
    _Shadow,
    _Shape,
    _Warnings,
    _blank_lines,
    _command_chunks,
    _crlf_offsets,
    _cte_ends,
    _derived_spans,
    _editor_parser,
    _list_syntax,
    _problem,
    _relation_insight,
    _tag_call,
    _unmatched_parenthesis,
    _with_feedback,
)
from datapug.sql_lint import types_incompatible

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



class _DbtAnalysis(_Analysis):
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


    def _shadow_for_sql(
        self, text: str, package: str | None, warnings: _Warnings | None,
    ) -> tuple[_Shadow | None, list[tuple[DbtCall, Insight]], Diagnostic | None]:
        return _shadow_sql(self.index, text, package, warnings)

    def _opaque_tokens(self, text: str) -> tuple[NativeToken, ...] | None:
        parts = []
        pos = 0
        for tag in _tags(text):
            parts.extend((text[pos:tag.start], _blank_lines(text[tag.start:tag.end])))
            pos = tag.end
        if _JINJA_TAG_OPEN.search(text, pos):
            return None
        parts.append(text[pos:])
        tokens = tuple(t for t in lex_sql(''.join(parts), dialect=self.dialect, allow_incomplete=True)
                       if t.kind not in {'whitespace', 'comment'})
        return None if len(tokens) > _MAX_TOKENS else tokens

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


def documentation_projection(index: DbtIndex, resource: DbtResource, dialect: str,
                             schema: SchemaContext) -> tuple[tuple[ColumnLineage, ...], bool]:
    """Use editor field inspection on one authored query, never a compiled or YAML output list."""
    if not resource.path.lower().endswith('.sql'):
        return (), False
    text = index.read(resource.path)
    if len(text) > _MAX_CHARS:
        return (), False
    analysis = _DbtAnalysis(index, dialect, schema, document=True)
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
    analysis = _DbtAnalysis(index, dialect, schema)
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



def analyze_native_sql(text: str, dialect: str, schema: SchemaContext, *, index: DbtIndex | None = None,
                       path: str = '') -> DbtAnalysis:
    """Advisory syntax and known JOIN key types, with no project or server access."""
    if len(text) > _MAX_CHARS:
        return DbtAnalysis(coverage_note="Not analyzed: draft exceeds the offline character limit.")
    if not text.strip():
        return DbtAnalysis(coverage_note="Not analyzed: empty SQL draft.")
    analysis = _DbtAnalysis(index, dialect, schema, native=True)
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
    analysis = _DbtAnalysis(index, index.dialect, SchemaContext())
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
