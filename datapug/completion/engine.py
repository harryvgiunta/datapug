"""Bounded, snapshot-only native SQL completion proposals.

This module never executes SQL or refreshes metadata. The optional values callback
must read an already successful cache, not issue a database query.
"""
from __future__ import annotations

from bisect import insort
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal
from functools import lru_cache
from heapq import nsmallest
from itertools import chain, islice
import math
import re

from datapug.sql import FnDef, RoutineDef, SchemaContext

from .catalog import continuations_for, dialect_name, expressions_for, functions_for, keywords_for, types_for
from .context import analyze
from .index import completion_table, parts as _parts, routine_index, table_index
from .matching import name_match
from .models import (
    DEFAULT_COMPLETION_STYLE, Completion, CompletionStyle, Context, Field, Relation, Signature, Suggestion,
)

_LIMIT = 80
_RELATION_CLAUSES = frozenset({"from", "join", "into", "update", "table", "relation", "insert"})
_COLUMN_CLAUSES = frozenset({"insert_columns", "update_set", "set", "using", "identifier"})
Usage = Mapping[tuple[str, str, str], int]
Values = Callable[[str, str], tuple[list[object], bool] | None]


def _styled(text: str, mode: str) -> str:
    if mode == "lower":
        return text.lower()
    if mode == "upper":
        return text.upper()
    return text


def _kw(text: str, style: CompletionStyle) -> str:
    return _styled(text, style.keyword_case)


def _lit(text: str, style: CompletionStyle) -> str:
    mode = style.literal_case if style.literal_case != "preserve" else style.keyword_case
    return _styled(text, mode)


def _identifier(name: str, dialect: str, quote: str = "") -> str:
    if quote == "[":
        return "[" + name.replace("]", "]]") + "]"
    if quote == "`":
        return "`" + name.replace("`", "``") + "`"
    if quote or not re.fullmatch(r"[a-z_][a-z_0-9$]*", name) or name.upper() in keywords_for(dialect):
        return '"' + name.replace('"', '""') + '"'
    return name


def _qualified(name: str, dialect: str) -> str:
    return ".".join(_identifier(part, dialect) for part in _parts(name, dialect))


def _same_name(left: str, right: str, dialect: str) -> bool:
    return _parts(left, dialect) == _parts(right, dialect)


def _near(left: str, right: str) -> bool:
    """One edit or adjacent transposition; no unbounded edit-distance matrix."""
    if abs(len(left) - len(right)) > 1:
        return False
    if len(left) == len(right):
        differences = [i for i, (a, b) in enumerate(zip(left, right)) if a != b]
        return len(differences) <= 1 or (
            len(differences) == 2 and differences[1] == differences[0] + 1
            and left[differences[0]] == right[differences[1]]
            and left[differences[1]] == right[differences[0]])
    shorter, longer = (left, right) if len(left) < len(right) else (right, left)
    index = next((i for i, (a, b) in enumerate(zip(shorter, longer)) if a != b), len(shorter))
    return shorter[index:] == longer[index + 1:]


def _match(token: str, name: str, *, interior: bool = True) -> tuple[int, int] | None:
    literal = name_match(token, name)
    if literal is not None and (interior or literal[0] < 3):
        return literal
    token, folded = token.casefold(), name.casefold()
    # Initials are deliberate abbreviations; typos and subsequences are fallback only.
    words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[0-9]+", name)
    words = [word.casefold() for word in words] or folded.split("_")
    initials = "".join(word[0] for word in words if word)
    if len(token) >= 2 and initials.startswith(token):
        return (4, len(initials) - len(token))
    if len(token) >= 3:
        # A typo in a partial identifier may still be a prefix of its full name.
        for length in (len(token), len(token) + 1, len(token) - 1):
            if length > 0 and _near(token, folded[:length]):
                return (5, abs(length - len(token)))
        position = -1
        gaps = 0
        for char in token:
            following = folded.find(char, position + 1)
            if following < 0:
                return None
            gaps += following - position - 1
            position = following
        if gaps <= max(3, len(token)):
            return (6, gaps)
    return None


class _Offers:
    """Keep only the best 80 rows while streaming even very large catalogs."""

    def __init__(self, context: Context, usage: Usage) -> None:
        self.token = context.token
        self.list_columns = context.projection_after_comma
        self.usage = usage
        self.function_usage: dict[str, int] = {}
        for (category, table, name), rank in usage.items():
            if category == "function" and not table:
                folded = name.casefold()
                previous = self.function_usage.get(folded)
                if previous is None or rank < previous:
                    self.function_usage[folded] = rank
        self.rows: list[tuple[tuple, int, Suggestion]] = []
        self.identities: set[tuple] = set()
        self.serial = 0

    def column_match(self, name: str) -> tuple[int, int] | None:
        if self.list_columns:
            match = name_match(self.token, name, min_interior=1)
            if match is not None:
                return match
        return _match(self.token, name)

    def add(self, item: Suggestion, *, name: str = "", relevance: int = 2, source_order: int = 0,
            category: str = "", table: str = "", usage_name: str = "", force: bool = False) -> None:
        if force:
            match = (0, 0)
        elif item.kind == "column":
            match = self.column_match(name or item.label)
        else:
            match = _match(self.token, name or item.label, interior=item.kind not in {"keyword", "snippet", "value"})
        if match is None:
            return
        identity = (item.label, item.insert, item.start, item.end)
        if identity in self.identities:
            return
        lookup = usage_name or name or item.label
        recent = self.usage.get((category, table, lookup), 1 << 60)
        if recent == (1 << 60) and category == "function" and not table:
            recent = self.function_usage.get(lookup.casefold(), 1 << 60)
        key = (*match, relevance, source_order, recent, item.label.casefold(), item.insert)
        if len(self.rows) == _LIMIT and key >= self.rows[-1][0]:
            return
        self.serial += 1
        insort(self.rows, (key, self.serial, item))
        self.identities.add(identity)
        if len(self.rows) > _LIMIT:
            removed = self.rows.pop()[2]
            self.identities.remove((removed.label, removed.insert, removed.start, removed.end))

    def result(self) -> tuple[Suggestion, ...]:
        # Typo/subsequence candidates are a fallback, never noise alongside a
        # literal identifier match or deliberate abbreviation.
        strong = any(row[0][0] < 5 for row in self.rows)
        return tuple(row[2] for row in self.rows if not strong or row[0][0] < 5)


def _call_routines(context: Context, schema: SchemaContext, dialect: str) -> tuple[RoutineDef, ...]:
    if context.call is None:
        return ()
    name = _parts(context.call.name, dialect)
    index = routine_index(schema, dialect)
    if len(name) == 1:
        return index.by_bare.get(name[0].casefold(), ())
    return index.by_parts.get(name, ())


def _signature(context: Context, routines: tuple[RoutineDef, ...]) -> tuple[Signature | None, str]:
    if not routines or context.call is None:
        return None, ""
    argument = context.call.argument
    def rank(item: RoutineDef) -> tuple[bool, int, str, tuple[str, ...]]:
        return (not (argument < len(item.parameters) or item.variadic),
                abs(len(item.parameters) - argument - 1), item.name, item.parameters)
    routine = min(routines, key=rank)
    best_fit = rank(routine)[:2]
    active = min(argument, max(0, len(routine.parameters) - 1)) if routine.variadic else argument
    expected = routine.parameter_types[active] if active < len(routine.parameter_types) else ""
    if expected:
        families = {
            _type_family(item.parameter_types[min(argument, max(0, len(item.parameters) - 1)) if item.variadic else argument])
            for item in routines
            if rank(item)[:2] == best_fit
            and (min(argument, max(0, len(item.parameters) - 1)) if item.variadic else argument) < len(item.parameter_types)
        }
        families.discard("")
        if len(families) > 1:
            expected = ""  # Polymorphic/overloaded function (e.g. max(anyarray|date|numeric|text)).
    separator = {"cast": " AS ", "extract": " FROM "}.get(routine.name.casefold(), ", ")
    return Signature(routine.name, routine.parameters, active, routine.return_type,
                     routine.doc, separator), expected


def _type_family(value: str) -> str:
    value = value.casefold()
    if re.search(r"\[\d*\]$|\b(?:array|list)$", value):
        return "array"
    if re.search(r"\b(?:u?(?:tiny|small|big|huge)?int(?:eger|[248])?|numeric|decimal|double|float[48]?|real|number)\b", value):
        return "number"
    if any(part in value for part in ("text", "char", "string", "clob")):
        return "text"
    if "bool" in value:
        return "boolean"
    if any(part in value for part in ("date", "time", "interval")):
        return "time"
    if "json" in value:
        return "json"
    return ""


def _field_relevance(field: Field, expected: str, outer: bool = False) -> int:
    target = _type_family(expected)
    return int(outer) * 2 + (int(_type_family(field.type) != target) if target else 0)


def _columns(context: Context, offers: _Offers, dialect: str, expected: str, following_dot: bool = False,
             schema: SchemaContext | None = None, *, qualify_columns: bool = True, infer_keys: bool = False) -> None:
    relations = context.relations
    if context.qualifier:
        qualifier = _parts(context.qualifier, dialect)
        relations = tuple(relation for relation in relations
                          if _parts(relation.reference, dialect) == qualifier)
    case_sensitive = dialect_name(dialect) == "postgres"
    multiple_sources = len(relations) > 1
    output_names = ({f.name if case_sensitive else f.name.lower() for f in context.outputs}
                    if context.clause in {"group", "group_by", "order", "order_by", "qualify"} else set())
    names: dict[str, int] = {}
    for relation in relations:
        for field in relation.fields:
            key = field.name if case_sensitive else field.name.lower()
            names[key] = names.get(key, 0) + 1
    used = set(context.used_columns)
    projected = {id(field) for field in context.projected_fields}
    join_operand = infer_keys and context.clause == "on" and context.join_target is not None
    preferred = context.join_target if join_operand and not context.value_operator and context.join_equality is None else None
    # Simple equalities already have ranked RHS edits, including any required cast.
    counterparts = ({id(other): (rank, order) for _, other, rank, order in
                     _counterparts(context, context.value_field, schema, dialect, infer_keys=infer_keys)}
                    if context.value_field is not None and context.join_equality is None else {})
    intersection: set[str] | None = None
    if context.clause == "using":
        if context.join_target is None or not context.join_left:
            return
        intersection = {field.name for field in context.join_target.fields}
        intersection &= {field.name for relation in context.join_left for field in relation.fields}
    for relation in relations:
        alias_match = (relation.reference and not context.qualifier and context.clause not in _COLUMN_CLAUSES
                       and (context.token or context.clause == 'on')
                       and _parts(relation.reference, dialect)[-1].casefold().startswith(context.token.casefold()))
        if alias_match:
            reference = (_identifier(_parts(relation.reference, dialect)[-1], dialect, context.quote)
                         if context.quote else relation.reference)
            insert = reference + "." if join_operand and not following_dot else reference
            active = relation is preferred
            offers.add(Suggestion(reference, insert, "relation alias", "alias"),
                       name=_parts(reference, dialect)[-1], relevance=-3 if active else -1,
                       force=active and not context.token)
        for field in relation.fields:
            if id(field) in projected or following_dot:
                continue
            if context.clause in _COLUMN_CLAUSES and field.name in used:
                continue
            if intersection is not None and field.name not in intersection:
                continue
            component = _identifier(field.name, dialect, context.quote)
            key = field.name if case_sensitive else field.name.lower()
            ambiguous = names[key] > 1 and context.clause not in _COLUMN_CLAUSES
            qualified = bool(context.qualifier) or ambiguous
            label = relation.reference + "." + field.name if qualified and relation.reference else field.name
            wants_prefix = qualify_columns or ambiguous or multiple_sources or relation.outer or key in output_names
            if ambiguous and not relation.reference and not context.qualifier:
                continue  # An ambiguous anonymous relation cannot be qualified.
            insert = (relation.reference + "." + component if wants_prefix and relation.reference
                      and context.clause not in _COLUMN_CLAUSES and not context.qualifier else component)
            detail = " · ".join(part for part in (field.type, relation.reference,
                                                  "outer scope" if relation.outer else "") if part)
            item = Suggestion(label, insert, detail, "column", field.doc)
            relevance = -2 if relation is preferred else _field_relevance(field, expected, relation.outer)
            order = 0
            if context.value_field is not None and context.join_target is not None:
                if field is context.value_field:
                    continue
                if match := counterparts.get(id(field)):
                    relevance, order = match
                else:
                    relevance += 3
            elif context.value_field is not None and not (context.token or context.qualifier):
                if field is context.value_field:
                    continue
                # Keep other columns available without ranking self-comparisons
                # or unrelated fields ahead of cached values and typed literals.
                relevance += 3
            offers.add(item, name=field.name, relevance=relevance, source_order=order,
                       category="column", table=field.table or relation.table or "",
                       usage_name=field.column or field.name)
            if alias_match and context.token and not following_dot:
                reference = relation.reference
                # The current quote belongs to the alias component, not its fields.
                if context.quote:
                    reference = _identifier(_parts(reference, dialect)[-1], dialect, context.quote)
                qualified_insert = reference + "." + _identifier(field.name, dialect)
                offers.add(Suggestion(relation.reference + "." + field.name, qualified_insert,
                                      detail, "column", field.doc),
                           name=_parts(relation.reference, dialect)[-1],
                           relevance=relevance, source_order=order,
                           category="column", table=field.table or relation.table or "",
                           usage_name=field.column or field.name)
            if context.clause in {"update_set", "set"}:
                offers.add(Suggestion(label + " =", insert + " = ", detail, "assignment", field.doc),
                           name=field.name, relevance=1, category="column",
                           table=field.table or relation.table or "", usage_name=field.column or field.name)
    if context.clause in {"group", "group_by", "order", "order_by", "qualify"} and not context.qualifier:
        outputs = (context.group_outputs if context.clause in {"group", "group_by"}
                   and context.group_outputs is not None else context.outputs)
        for field in outputs:
            offers.add(Suggestion(field.name, _identifier(field.name, dialect, context.quote),
                                  field.type or "output alias", "alias", field.doc),
                       name=field.name, relevance=0)


def _alias(name: str, context: Context) -> str:
    words = re.findall(r"[A-Za-z0-9]+", name)
    stem = "".join(word[0] for word in words).lower() or "t"
    if not stem[0].isalpha():
        stem = "t" + stem
    occupied = {name.strip("\"'`[]").casefold() for name in context.identifiers}
    occupied.update(relation.reference.strip("\"'`[]").casefold() for relation in context.relations)
    candidate = stem
    suffix = 2
    while candidate in occupied:
        candidate = stem + str(suffix)
        suffix += 1
    return candidate


def _following(document: str, end: int) -> str:
    """Skip trivia without needing to lex an incomplete trailing statement."""
    position = end
    while position < len(document):
        if document[position].isspace():
            position += 1
        elif document.startswith("--", position):
            newline = document.find("\n", position + 2)
            position = len(document) if newline < 0 else newline + 1
        elif document.startswith("/*", position):
            position += 2
            depth = 1
            while position < len(document) and depth:
                if document.startswith("/*", position):
                    depth += 1
                    position += 2
                elif document.startswith("*/", position):
                    depth -= 1
                    position += 2
                else:
                    position += 1
        else:
            break
    return document[position:]


def _has_following_alias(document: str, end: int) -> bool:
    suffix = _following(document, end)
    if suffix == document[end:]:
        return False
    if re.match(r"AS\b", suffix, re.I):
        return True
    match = re.match(r'([A-Za-z_][A-Za-z_0-9$]*|"(?:[^"]|"")+"|`[^`]+`|\[[^\]]+\])', suffix)
    return bool(match and match.group(1).upper() not in keywords_for("postgres")
                and match.group(1).upper() not in keywords_for("duckdb"))


def _following_alias(document: str, end: int) -> tuple[str, int] | None:
    if not _has_following_alias(document, end):
        return None
    suffix = _following(document, end)
    if re.match(r"AS\b", suffix, re.I):
        suffix = _following(document, len(document) - len(suffix) + 2)
    match = re.match(r'([A-Za-z_][A-Za-z_0-9$]*|"(?:[^"]|"")+"|`(?:[^`]|``)+`|\[[^\]]+\])', suffix)
    if match:
        return match.group(), len(document) - len(suffix) + match.end()
    return None


def _tables(document: str, context: Context, schema: SchemaContext, offers: _Offers, dialect: str,
            style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    qualifier = _parts(context.qualifier, dialect) if context.qualifier else ()
    stmt_doc = document[:context.statement_end] if context.statement_end >= context.end and context.statement_end else document
    following_dot = _following(stmt_doc, context.end).startswith(".")
    following_alias = _following_alias(stmt_doc, context.end)
    fresh = context.statement_relation_start is not None and dialect_name(dialect) == "postgres"
    alias_allowed = ((fresh or context.clause in {"from", "join"})
                     and not _has_following_alias(stmt_doc, context.end)
                     and not _following(stmt_doc, context.end).startswith((".", "(")))
    as_kw = _kw("AS", style)
    on_kw = _kw("ON", style)
    for relation in context.ctes:
        if qualifier or following_dot:
            continue
        name = _parts(relation.name, dialect)[-1]
        insert = _identifier(name, dialect, context.quote)
        if alias_allowed:
            insert += f" {as_kw} " + _identifier(_alias(name, context), dialect)
        offers.add(Suggestion(relation.name, insert, relation.doc or "common table expression", "cte"),
                   name=name, relevance=0)
    index = table_index(schema, dialect)
    tables = index.by_namespace.get(qualifier, ()) if qualifier else index.entries
    for table, parts in (() if following_dot else tables):
        leaf = parts[-1]
        match_name = leaf
        if fresh and not qualifier and len(parts) > 1:
            qualified_name = ".".join(parts)
            qualified_match = _match(context.token, qualified_name)
            table_match = _match(context.token, match_name)
            if qualified_match is not None and (table_match is None or qualified_match < table_match):
                match_name = qualified_name
        if _match(context.token, match_name) is None:
            continue
        insert = (_identifier(leaf, dialect, context.quote) if qualifier or len(parts) == 1
                  else _qualified(table.name, dialect))
        label = leaf if qualifier else table.name
        alias = _identifier(_alias(leaf, context), dialect) if alias_allowed else ""
        if fresh:
            insert = ".".join(_identifier(part, dialect, '"') for part in parts)
        if alias:
            insert += f" {as_kw} " + alias
        cursor_back = 0
        if fresh:
            select_prefix = f"{_kw('SELECT', style)}  {_kw('FROM', style)} "
            insert = select_prefix + insert
            cursor_back = len(insert) - len(f"{_kw('SELECT', style)} ")
        offers.add(Suggestion(label, insert, table.doc or table.kind, "table", table.doc,
                              cursor_back=cursor_back,
                              start=context.statement_relation_start if fresh else None, table=table.name),
                   name=match_name, relevance=1, category="dataset", usage_name=table.name)
        reference = alias or (following_alias[0] if following_alias else "")
        join_end = following_alias[1] if following_alias else context.end
        if (context.clause == "join" and reference
                and not re.match(r"(?:ON|USING)\b", _following(document, join_end), re.I)):
            target = Relation(table.name, reference,
                              tuple(Field(c.name, c.type, table.name, c.name) for c in table.columns), table.name)
            for left in context.join_left:
                for source, other in ((left, target), (target, left)):
                    for condition in _fk_conditions(source, other, schema, dialect, style=style):
                        join_insert = insert + (document[context.end:join_end] if following_alias else "")
                        offers.add(Suggestion(f"{label} {on_kw} {condition}", f"{join_insert} {on_kw} {condition}",
                                              "table and foreign-key join", "join", end=join_end, table=table.name),
                                   name=leaf, relevance=0)
    if not qualifier:
        # A literal namespace prefix is more useful than another relation's bare
        # name prefix. Keep exact matches, empty slots, and SQL entry unchanged.
        prefix = context.token.casefold()
        if fresh and any(key[0] <= 1 and item.kind == "keyword" for key, _, item in offers.rows):
            prefix = ""
        for name in index.namespaces:
            folded = name.casefold()
            relevance = -1 if prefix and folded != prefix and folded.startswith(prefix) else 3
            offers.add(Suggestion(name + ".", _identifier(name, dialect, context.quote) + ("" if following_dot else "."),
                                  "schema", "schema"), name=name, relevance=relevance)


def _catalog_names(document: str, context: Context, schema: SchemaContext, offers: _Offers, kinds: set[str]) -> None:
    qualifier = _parts(context.qualifier, "postgres") if context.qualifier else ()
    if _following(document, context.end).startswith("."):
        return

    def add(name: str, kind: str, detail: str, doc: str = "") -> None:
        parts = _parts(name, "postgres")
        if qualifier and qualifier != parts[:-1]:
            return
        insert = (_identifier(parts[-1], "postgres", context.quote) if qualifier or len(parts) == 1
                  else _qualified(name, "postgres"))
        offers.add(Suggestion(parts[-1] if qualifier else name, insert, detail, kind, doc),
                   name=parts[-1], relevance=0)

    if "index" in kinds:
        for table in schema.tables:
            for index in table.indexes:
                if _match(context.token, _parts(index.name, "postgres")[-1]) is not None:
                    add(index.name, "index", f"{table.name} · {index.detail}")
    else:
        for obj in schema.objects:
            if obj.kind in kinds:
                add(obj.name, obj.kind, " · ".join(filter(None, (obj.kind, obj.detail))), obj.doc)


def _conflict_targets(document: str, context: Context, schema: SchemaContext, offers: _Offers) -> None:
    table = completion_table(schema, context.conflict_table, "postgres") if context.conflict_table is not None else None
    suffix = _following(document, context.end)
    after_open = context.clause == "conflict_keys"
    if table is None or suffix.startswith(("(", ",", ".")) or (not after_open and re.match(r"ON\b", suffix, re.I)):
        return
    # Do not infer expression or partial indexes without their expression or
    # predicate. A deferrable unique index with the same keys also makes a
    # bare inference unsafe, even alongside an immediate one.
    unique = [index for index in table.indexes if index.unique and index.valid and not index.partial
              and index.keys and all(key is not None for key in index.keys)]
    deferred = {frozenset(index.keys) for index in unique if not index.immediate}
    for index in unique:
        if frozenset(index.keys) in deferred:
            continue
        keys = ", ".join(_identifier(key, "postgres", context.quote if i == 0 else "")
                         for i, key in enumerate(index.keys) if key is not None)
        label = f"({keys})"
        insert = keys + ("" if suffix.startswith(")") else ")") if after_open else label
        first_key = index.keys[0]
        assert first_key is not None
        offers.add(Suggestion(label, insert, f"conflict target · {index.name}", "index", index.detail),
                   name=first_key, relevance=0)


_EXTRA_COMMON_POSTGRES_FUNCTIONS = frozenset({
    "any_value", "array_append", "array_cat", "array_dims", "array_length", "array_lower",
    "array_position", "array_positions", "array_prepend", "array_remove", "array_replace",
    "array_to_json", "array_to_string", "array_upper", "ascii", "bit_and", "bit_or", "bit_xor",
    "btrim", "cardinality", "ceil", "ceiling", "chr", "corr", "covar_pop", "covar_samp",
    "cume_dist", "current_database", "current_schema", "current_schemas", "currval",
    "date_bin", "decode", "div", "encode", "every", "exp", "floor", "gen_random_uuid",
    "generate_subscripts", "initcap", "isfinite", "json_array_elements", "json_array_elements_text",
    "json_array_length", "json_build_array", "json_build_object", "json_each", "json_each_text",
    "json_extract_path", "json_extract_path_text", "json_object_agg", "json_object_keys",
    "json_populate_record", "json_strip_nulls", "json_to_record", "json_typeof",
    "jsonb_array_elements_text", "jsonb_array_length", "jsonb_build_array", "jsonb_each",
    "jsonb_each_text", "jsonb_extract_path", "jsonb_insert", "jsonb_object_agg",
    "jsonb_object_keys", "jsonb_pretty", "jsonb_set", "jsonb_strip_nulls", "jsonb_typeof",
    "justify_days", "justify_hours", "justify_interval", "lastval", "left", "ln", "log",
    "lpad", "make_date", "make_interval", "make_time", "make_timestamp", "make_timestamptz",
    "md5", "mod", "mode", "nextval", "num_nonnulls", "num_nulls", "overlay", "percent_rank",
    "percentile_cont", "percentile_disc", "pg_backend_pid", "pg_column_size", "pg_database_size",
    "pg_indexes_size", "pg_relation_size", "pg_size_pretty", "pg_table_size",
    "pg_total_relation_size", "position", "power", "quote_ident", "quote_literal",
    "quote_nullable", "random", "regexp_count", "regexp_like", "regexp_split_to_array",
    "regexp_split_to_table", "regexp_substr", "repeat", "reverse", "right", "row_to_json",
    "rpad", "setseed", "setval", "sha256", "sign", "sqrt", "stddev", "stddev_pop", "stddev_samp",
    "string_to_array", "strpos", "to_json", "to_jsonb", "to_number", "translate", "trunc",
    "txid_current", "uuid_generate_v4", "var_pop", "var_samp", "variance", "version",
    "width_bucket",
})


@lru_cache(maxsize=8)
def _common_functions(dialect: str) -> frozenset[str]:
    names = {routine.name.casefold() for routine in (*functions_for(dialect), *expressions_for(dialect))}
    if dialect_name(dialect) == "postgres":
        names.update(_EXTRA_COMMON_POSTGRES_FUNCTIONS)
    return frozenset(names)


def _functions(document: str, context: Context, schema: SchemaContext,
               offers: _Offers, dialect: str, relation_only: bool,
               style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    explicit = bool(context.token or context.qualifier)
    if not explicit and (context.call or context.value_field):
        return  # Empty operand slots should not lead into recursive function chains.
    qualifier = _parts(context.qualifier, dialect) if context.qualifier else ()
    following = _following(document, context.end)
    has_paren = following.startswith("(")
    if following.startswith("."):
        return  # The current token is a qualifier, not a routine name.
    call_end = len(document) - len(following) + 1 if has_paren else None
    call_suffix = document[context.end:call_end] if has_paren else "()"
    if context.clause == "call" and context.call is None:
        native = dialect_name(dialect)
        if native == "sqlite":
            return
        kind = "table" if native == "duckdb" else "procedure"
    else:
        kind = "table" if relation_only else ""
    if not explicit and not relation_only and context.clause in {"where", "on", "set_expression", "values"}:
        return
    if not explicit and relation_only and schema.routines and not schema.fns:
        return
    common = _common_functions(dialect)
    index = routine_index(schema, dialect)
    for routine, parts in index.by_kind.get((qualifier or None, kind), ()):
        if not explicit and relation_only and schema.routines and schema.fn_by_name(routine.name) is None:
            continue  # Native table routines stay discoverable by explicit name or namespace.
        leaf = parts[-1]
        if _match(context.token, leaf) is None:
            continue
        folded = leaf.casefold()
        is_used = folded in offers.function_usage
        is_pg_obscure = (not qualifier and len(parts) > 1 and parts[0] == "pg_catalog"
                         and schema.fn_by_name(routine.name) is None
                         and folded not in common and not is_used)
        if is_pg_obscure and len(context.token) < 5 and "_" not in context.token:
            # Keep internal pg_catalog helpers (e.g. dispell_init, dist_*) out of
            # short unqualified prefixes like `SELECT dis`, unless historically used
            # or explicitly qualified with `pg_catalog.`.
            continue
        implicit = (len(parts) > 1 and parts[0] in {"pg_catalog", schema.default_schema}
                    and leaf not in index.ambiguous)
        if qualifier or len(parts) == 1 or implicit:
            styled_leaf = _styled(leaf, style.function_case) if not context.quote and leaf.isascii() else leaf
            insert = _identifier(styled_leaf, dialect, context.quote) if context.quote else (
                styled_leaf if _identifier(leaf, dialect, "") == leaf else _identifier(leaf, dialect, "")
            )
            label = styled_leaf if (qualifier or implicit) and not context.quote and _identifier(leaf, dialect, "") == leaf else (
                leaf if qualifier or implicit else routine.name
            )
        else:
            insert = _qualified(routine.name, dialect)
            label = routine.name
        detail = routine.kind + " (" + ", ".join(routine.parameters) + ")"
        if routine.return_type:
            detail += " → " + routine.return_type
        if len(parts) > 1:
            detail += " · " + routine.name
        relevance = 6 if (relation_only or is_pg_obscure) else 3
        offers.add(Suggestion(label, insert + call_suffix, detail,
                              "function", routine.doc, 0 if has_paren or not routine.parameters else 1, end=call_end),
                   name=leaf, relevance=relevance, category="function", usage_name=leaf)


def function_insertion(document: str, offset: int, fn: FnDef, schema: SchemaContext,
                       *, dialect: str = "postgres") -> Suggestion | None:
    """Insert a picked local relation using the same scope and suffix rules as completion."""
    context = analyze(document, offset, schema, dialect=dialect)
    fresh = context.statement_relation_start is not None
    if (context.blocked or context.qualifier or context.call is not None
            or not (fresh or context.clause in {"from", "join"})):
        return None
    following = _following(document[:context.statement_end], context.end)
    has_paren = following.startswith("(")
    if fresh and following and not has_paren:
        return None
    insert = ("SELECT * FROM " if fresh else "") + fn.name
    end = context.end
    if has_paren:
        end = context.statement_end - len(following) + 1
        insert += document[context.end:end]
    else:
        insert += "()"
    cursor_back = 0 if has_paren or not fn.params else 1
    if fresh and not has_paren and context.statement_end == len(document):
        insert += ";"
        if fn.params:
            cursor_back += 1
    return Suggestion(fn.name, insert, fn.doc, "function", fn.doc,
                      cursor_back=cursor_back,
                      start=context.start, end=end)


def _fk_fields(relation: Relation, dialect: str) -> dict[tuple[str, object | None], dict[str, Field | None]]:
    def visible(name: str) -> str:
        return name if dialect == "postgres" else name.lower()

    counts = Counter(visible(field.name) for field in relation.fields)
    groups: dict[tuple[str, object | None], dict[str, Field | None]] = {}
    for field in relation.fields:
        if not field.table or not field.column or counts[visible(field.name)] != 1:
            continue
        if field.occurrence is None and field.table != relation.table:
            continue
        columns = groups.setdefault((field.table, field.occurrence), {})
        columns[field.column] = field if field.column not in columns else None
    return groups


def _fk_conditions(source: Relation, target: Relation, schema: SchemaContext, dialect: str,
                   *, individual: bool = False, casts: bool = False,
                   style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> Iterable[str]:
    if not source.reference or not target.reference:
        return
    if source.table:
        keys = schema.foreign_keys_from(source.table)
        if not keys or (target.table and not any(_same_name(k.target_table, target.table, dialect) for k in keys)):
            return
    target_groups = _fk_fields(target, dialect)
    if not target_groups:
        return
    for (source_table, _), left in _fk_fields(source, dialect).items():
        for key in schema.foreign_keys_from(source_table):
            if not key.columns or len(key.columns) != len(key.target_columns):
                continue
            for (target_table, _), right in target_groups.items():
                if not _same_name(key.target_table, target_table, dialect):
                    continue
                pairs = []
                for source_column, target_column in zip(key.columns, key.target_columns):
                    a, b = left.get(source_column), right.get(target_column)
                    if a is None or b is None:
                        break
                    pairs.append(_condition(source, a, target, b, dialect, casts))
                else:
                    if individual:
                        yield from pairs
                    else:
                        yield f" {_kw('AND', style)} ".join(pairs)


def _comparison_cast(left: Field, right: Field, dialect: str) -> str:
    """Only emit a known native cast, never interpolate arbitrary type metadata."""
    if dialect not in {"postgres", "duckdb"}:
        return ""

    def scalar(dtype: str) -> tuple[str, str]:
        dtype = dtype.lower().strip()
        if dtype in {"int", "integer", "bigint", "smallint", "int2", "int4", "int8"} or (
                dialect == "duckdb" and dtype in {"tinyint", "hugeint", "utinyint", "usmallint", "uinteger", "ubigint"}):
            return "integer", dtype
        if re.fullmatch(r"(?:text|varchar|character varying|char|character)(?:\s*\(\d+\))?", dtype) or (
                dialect == "duckdb" and dtype == "string"):
            return "text", "text"  # Do not truncate a key to a fixed width.
        return "", ""

    family, dtype = scalar(left.type)
    other, _ = scalar(right.type)
    return "::" + dtype if family and other and family != other else ""


def _condition(left: Relation, a: Field, right: Relation, b: Field, dialect: str, casts: bool) -> str:
    return (left.reference + "." + _identifier(a.name, dialect) + " = " + right.reference + "."
            + _identifier(b.name, dialect) + (_comparison_cast(a, b, dialect) if casts else ""))


_JOIN_TYPES = {"int": "integer", "int4": "integer", "int2": "smallint", "int8": "bigint",
               "character varying": "varchar", "unknown": "", "null": "", "any": "", "user-defined": ""}


def _join_dtype(field: Field) -> str:
    dtype = field.type.strip().casefold()
    return _JOIN_TYPES.get(dtype, dtype)


def _inferred_conditions(lefts: tuple[Relation, ...], right: Relation, dialect: str) -> Iterable[tuple[str, str]]:
    # Match names first. Index a small set of useful representatives for each
    # type, so two wide tables never materialize a Cartesian product of fields.
    def unique(relation: Relation) -> dict[str, Field]:
        result: dict[str, Field | None] = {}
        for field in relation.fields:
            key = field.name if dialect == "postgres" else field.name.lower()
            result[key] = field if key not in result else None
        return {key: f for key, f in result.items() if f is not None}

    def priority(field: Field) -> int:
        return int(field.name.lower().split("_")[-1] not in {"id", "key", "code"})

    lefts = tuple(left for left in lefts if left.reference and not _same_name(left.reference, right.reference, dialect))
    if not right.reference or not lefts:
        return
    targets = unique(right)
    sources = [(left, unique(left)) for left in lefts]
    matching = ((priority(a), left, a, targets[key]) for left, fields in sources
                for key, a in fields.items() if key in targets)
    named = nsmallest(8, matching, key=lambda row: row[0])
    if named:
        for _, left, a, b in named:
            yield _condition(left, a, right, b, dialect, True), "matching column name"
        return

    by_type: dict[str, list[Field]] = {}
    for b in targets.values():
        if dtype := _join_dtype(b):
            bucket = by_type.setdefault(dtype, [])
            if len(bucket) < 3 or priority(b) < priority(bucket[-1]):
                bucket.append(b)
                bucket.sort(key=priority)
                del bucket[3:]
    typed = ((priority(a) + priority(b), left, a, b) for left, fields in sources for a in fields.values()
             for b in by_type.get(_join_dtype(a), ()))
    for _, left, a, b in nsmallest(8, typed, key=lambda row: row[0]):
        yield _condition(left, a, right, b, dialect, False), "matching column type"


def _joins(document: str, context: Context, offers: _Offers, schema: SchemaContext, dialect: str,
           infer_keys: bool, style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    if context.join_target is None or context.join_condition_started or context.clause not in {"on", "after_join"}:
        return
    if context.value_field is not None or context.predicate_field is not None or context.join_equality is not None:
        return
    if context.qualifier:
        return  # After `alias.` complete that alias's column, not a different whole predicate.
    conditions = ((condition, "foreign-key join") for left in context.join_left
                  for source, target in ((left, context.join_target), (context.join_target, left))
                  for condition in _fk_conditions(source, target, schema, dialect, casts=infer_keys, style=style))
    first = next(conditions, None)
    if first is None and not infer_keys:
        return
    start = context.start
    after = context.clause == "after_join"
    prefix = _clause_separator(document, start) if after else ""
    on_prefix = f"{_kw('ON', style)} " if after else ""
    candidates = (chain((first,), conditions) if first is not None else
                  _inferred_conditions(context.join_left, context.join_target, dialect))
    for rank, (condition, detail) in enumerate(candidates):
        insert = on_prefix + condition
        # Once ON is written, start with the active alias, not a whole equality.
        relevance = rank if infer_keys and not after else -1 if first else rank - 8
        offers.add(Suggestion(insert, prefix + insert, detail, "join",
                              start=max(context.statement_start, start), end=context.end),
                   name=insert, relevance=relevance, force=not context.token or (
                       after and "on".startswith(context.token.casefold())))


def _addressable_fields(relation: Relation, dialect: str) -> bool:
    slots = relation.projection_slots
    if not slots or len(slots) != len(relation.fields):
        return False
    # An anonymous or duplicate output cannot be addressed by its name.
    return all(f.name for f in slots) and len({f.name if dialect == "postgres" else f.name.lower()
                                               for f in slots}) == len(slots)


def _star(document: str, context: Context, offers: _Offers, dialect: str) -> None:
    if (not context.editable_star or context.token != "*" or context.clause not in {"select", "returning"}
            or context.call is not None):
        return
    start = context.start
    if context.qualifier:
        prefix = document[context.statement_start:context.start]
        match = re.search(re.escape(context.qualifier) + r"\s*\.\s*$", prefix)
        if match:
            start = context.statement_start + match.start()
        else:
            return
    if re.match(r"(?:EXCLUDE|EXCEPT|REPLACE|RENAME)\b", _following(document, context.end), re.I):
        return
    relations = tuple(relation for relation in context.relations if not relation.outer)
    if context.qualifier:
        relations = tuple(relation for relation in relations
                          if _same_name(relation.reference, context.qualifier, dialect))
    if not relations or any(not _addressable_fields(r, dialect) for r in relations):
        return
    if len({_parts(r.reference, dialect) for r in relations}) != len(relations):
        return
    counts: dict[str, int] = {}
    for relation in relations:
        for field in relation.fields:
            key = field.name if dialect == "postgres" else field.name.lower()
            counts[key] = counts.get(key, 0) + 1
    parts = []
    for relation in relations:
        for field in relation.fields:
            key = field.name if dialect == "postgres" else field.name.lower()
            qualify = bool(context.qualifier) or counts[key] > 1
            if qualify and not relation.reference:
                return
            parts.append((relation.reference + "." if qualify else "") + _identifier(field.name, dialect))
    offers.add(Suggestion("Expand " + (context.qualifier + "." if context.qualifier else "") + "*",
                          ", ".join(parts), f"{len(parts)} visible columns", "expansion",
                          start=start, end=context.end), force=True, relevance=0)


def _literal(value: object, dialect: str) -> str | None:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        return str(value) if value.is_finite() else None
    if isinstance(value, float):
        return str(value) if math.isfinite(value) else None
    if isinstance(value, (datetime, date, time)):
        value = value.isoformat()
    if isinstance(value, str):
        if "\x00" in value:
            return None
        escaped = value.replace("'", "''")
        if dialect_name(dialect) == "postgres" and "\\" in escaped:
            return "E'" + escaped.replace("\\", "\\\\") + "'"
        return "'" + escaped + "'"
    if isinstance(value, bytes):
        if dialect_name(dialect) == "postgres":
            return "decode('" + value.hex() + "', 'hex')"
        if dialect_name(dialect) == "duckdb":
            return "from_hex('" + value.hex() + "')"
        return "X'" + value.hex() + "'"
    return None


def distinct_field(context: Context, dialect: str) -> Field | None:
    """A registered column whose scalar literal can be replaced at this caret."""
    field = context.value_field
    if (field is None or not field.table or not field.column or context.blocked or context.qualifier
            or context.clause != "where" or context.quote and not context.literal
            or not context.literal and context.token.startswith("@") or context.value_operator == "IN"
            or context.value_operator == "IS" and dialect_name(dialect) != "sqlite"
            or context.value_operator == "ILIKE" and dialect_name(dialect) == "sqlite"):
        return None
    if (_type_family(field.type) == "array") != (context.value_operator == "ARRAY_ELEMENT"):
        return None
    return field


def _value_literals(available: Iterable[object], array_elements: bool, dialect: str):
    if array_elements:
        available = islice((element for value in available for element in (
            value if type(value) is tuple or type(value) is list else (value,))), 10_000)
    for value in available:
        # Never truncate a literal into a different value or render huge cells.
        if isinstance(value, (str, bytes)) and len(value) > 4096:
            continue
        literal = _literal(value, dialect)
        if literal is not None:
            yield literal, str(value) if value is not None else "NULL"


def distinct_choices(context: Context, values: list[object], capped: bool, dialect: str) -> Completion:
    """Browse a bounded read, prioritizing matching literals without hiding alternatives."""
    field = distinct_field(context, dialect)
    if field is None:
        return Completion(context)
    offers = _Offers(context, {})
    prefix = context.value_prefix.casefold()
    for literal, name in _value_literals(values, context.value_operator == "ARRAY_ELEMENT", dialect):
        offers.add(Suggestion(literal, literal, field.name + " · distinct value", "value", field.doc),
                   force=True, relevance=int(not name.casefold().startswith(prefix)))
    items = offers.result()
    hint = ("No insertable distinct values" if not items else
            "Bounded distinct values" if capped or len(items) == _LIMIT else "Distinct values")
    return Completion(context, items, hint=hint)


def _values(context: Context, offers: _Offers, dialect: str, values: Values | None) -> None:
    field = context.value_field
    if field is None:
        return
    array_elements = context.value_operator == "ARRAY_ELEMENT"
    if _type_family(field.type) == "array" and not array_elements:
        return  # An element literal alone is not a native array value.
    available: Iterable[object] = field.values or ()
    if values is not None and field.table and field.column:
        cached = values(field.table, field.column)
        if cached is not None:
            available = chain(available, cached[0])
    for literal, name in _value_literals(available, array_elements, dialect):
        offers.add(Suggestion(literal, literal, field.name + " · cached sample", "value", field.doc),
                   name=name, relevance=0)


_CLAUSE_KEYWORDS = {
    "statement": "SELECT WITH INSERT UPDATE DELETE CREATE ALTER DROP EXPLAIN BEGIN COMMIT ROLLBACK CALL",
    "select": "DISTINCT CASE NULL TRUE FALSE",
    "from": "LATERAL",
    "join": "LATERAL",
    "on": "NOT NULL EXISTS TRUE FALSE",
    "where": "NOT NULL EXISTS TRUE FALSE",
    "having": "NOT NULL EXISTS TRUE FALSE",
    "group": "",
    "order": "",
    "returning": "AS NULL CASE",
    "values": "NULL DEFAULT TRUE FALSE",
    "update_set": "NULL DEFAULT CASE WHERE RETURNING",
    "set": "NULL DEFAULT CASE WHERE RETURNING",
    "window": "PARTITION BY ORDER ROWS RANGE GROUPS BETWEEN UNBOUNDED PRECEDING FOLLOWING CURRENT ROW",
    "qualify": "AND OR NOT NULL",
    "using": "",
    "call": "",
    "insert_columns": "",
    "into": "",
    "insert": "INTO",
    "update": "",
    "delete": "FROM",
    "limit": "OFFSET",
}


def _clause_separator(document: str, start: int) -> str:
    return " " if start and start <= len(document) and not (
        document[start - 1].isspace() or document[start - 1] in "(,;") else ""


def _group_edit(document: str, context: Context, offers: _Offers,
                style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    if context.group_expressions:
        lead = "" if context.group_slot else _clause_separator(document, context.start)
        gb = _kw("GROUP BY", style)
        prefix = context.group_prefix if context.group_slot else f"{gb} "
        offers.add(Suggestion(f"{gb} all nonaggregate SELECT expressions",
                              lead + prefix + ", ".join(context.group_expressions),
                              "complete nonaggregate projection; known stars expanded", "snippet"),
                   force=True, relevance=-2)

def _has_operand(phrase: str) -> bool:
    return phrase not in {"NULL", "TRUE", "FALSE", "DEFAULT", "COMMIT", "ROLLBACK", "BEGIN"}


def _keyword_edit(document: str, context: Context, insert: str, *, space: bool = True) -> tuple[str, int | None, int]:
    """Reuse an existing separator while putting the caret past it."""
    if not space or insert.endswith("("):
        return insert, None, 0
    if document[context.end:context.end + 1] in {" ", "\t"}:
        return insert + document[context.end:context.end + 1], context.end + 1, 0
    return insert + " ", None, 0


def _binding(name: str, dialect: str) -> tuple[str, ...]:
    parts = _parts(name, dialect)
    return parts if dialect_name(dialect) == "postgres" else tuple(part.lower() for part in parts)


def _source_projection(document: str, start: int, end: int, projection: str, source: str,
                       style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> tuple[str, int]:
    tail = f" {_kw('FROM', style)} " + source
    following = document[end:end + 1]
    if following and not following.isspace() and following not in ");,":
        tail += " "
    return _clause_separator(document, start) + projection + tail, len(tail)


def _cte_projections(document: str, context: Context, offers: _Offers, dialect: str,
                     *, auto_from: bool, qualify_columns: bool,
                     style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> bool:
    """Offer declared CTEs as prospective sources, not already-bound row aliases."""
    qualifier = _binding(context.qualifier, dialect) if context.qualifier else ()
    following_dot = _following(document, context.end).startswith(".")
    edit_start = context.projection_source_start if auto_from else None
    qualified_cte = False
    for relation in context.ctes:
        binding = _binding(relation.reference, dialect)
        if len(binding) != 1 or (qualifier and binding != qualifier):
            continue
        qualified_cte |= bool(qualifier)
        name = _parts(relation.name, dialect)[-1]
        alias_match = (not qualifier and bool(context.token)
                       and name.casefold().startswith(context.token.casefold()))
        reference = (_identifier(name, dialect, context.quote)
                     if alias_match and context.quote else relation.reference)
        if alias_match:
            offers.add(Suggestion(relation.reference, reference, "common table expression", "alias"),
                       name=name, relevance=-1)
        if following_dot:
            continue
        alias = _identifier(_alias(name, context), dialect) if edit_start is not None else ""
        for field in chain((None,), relation.fields):
            if field is None:
                if context.projection_source_start is None or (context.quote and not alias_match):
                    continue
                match_name = "*" if qualifier else name
                component, label = "*", "*"
                kind, relevance, doc = "cte", -1 if qualifier or alias_match else 2, relation.doc
                detail = "all columns · " + relation.reference
            else:
                if context.token == "*":
                    continue
                match_name = name if alias_match else field.name
                component = _identifier(field.name, dialect, "" if alias_match else context.quote)
                label = field.name
                kind, relevance, doc = "column", 0, field.doc
                detail = " · ".join(filter(None, (field.type, relation.reference)))
            if field is not None and field.name in context.used_columns:
                continue
            if offers.column_match(match_name) is None:
                continue
            qualified = bool(qualifier or alias_match or qualify_columns or field is None)
            insert = component if qualifier or not qualified else reference + "." + component
            back = 0
            if edit_start is not None:
                source = relation.name + (f" {_kw('AS', style)} " + alias if qualified else "")
                projection = alias + "." + component if qualified else component
                insert, back = _source_projection(document, edit_start, context.end, projection, source, style)
                detail += f" · {_kw('FROM', style)} " + source
            offers.add(Suggestion(relation.reference + "." + label, insert, detail, kind, doc,
                                  cursor_back=back, start=edit_start), name=match_name, relevance=relevance)
    return qualified_cte


def _pool_columns(document: str, context: Context, schema: SchemaContext, offers: _Offers, dialect: str,
                  *, auto_from: bool, qualify_columns: bool,
                  style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    """Keep one ranked physical origin per pool name, with that origin visible in the offer."""
    add_source = auto_from and context.projection_source_start is not None
    shadowed = {_binding(relation.name, dialect) for relation in context.ctes} if add_source else set()
    used = set(context.used_columns)
    for field in schema.pool:
        if field.name in used or offers.column_match(field.name) is None:
            continue
        origins = (table for table in field.tables if not shadowed or _binding(table, dialect) not in shadowed)
        table = min(origins, key=lambda name: offers.usage.get(("column", name, field.name), 1 << 60), default="")
        if add_source and not table:
            continue  # A shadowed bare physical name would bind the CTE instead.
        insert = _identifier(field.name, dialect, context.quote)
        back = 0
        if add_source:
            source = _qualified(table, dialect)
            if qualify_columns:
                alias = _identifier(_alias(_parts(table, dialect)[-1], context), dialect)
                insert = alias + "." + insert
                source += f" {_kw('AS', style)} " + alias
            insert, back = _source_projection(document, context.start, context.end, insert, source, style)
        elif table and qualify_columns:
            insert = _qualified(table, dialect) + "." + insert
        # Pool metadata describes the first origin, not another table with the
        # same column name. Never display its type/doc as another table's facts.
        actual = field if not table or table == field.tables[0] else None
        detail = " · ".join(part for part in (actual.type if actual else "", table) if part)
        offers.add(Suggestion(field.name, insert, detail, "column", actual.doc if actual else "",
                              cursor_back=back, table=table or None),
                   name=field.name, relevance=1 if context.projection_source_start is not None else 3,
                   category="column", table=table)


def _compatible(left: Field, right: Field) -> bool:
    family = _type_family(left.type)
    return bool(left.type and right.type and (left.type.casefold() == right.type.casefold()
                or family and family != "array" and family == _type_family(right.type)))


def _counterparts(context: Context, field: Field | None, schema: SchemaContext | None,
                  dialect: str, *, infer_keys: bool = False) -> Iterable[tuple[Relation, Field, int, int]]:
    if context.join_target is None or field is None:
        return
    relations = (*context.join_left, context.join_target)
    source = next((r for r in relations if any(f is field for f in r.fields)), None)
    if source is None or not source.reference:
        return
    opposites = context.join_left if source is context.join_target else (context.join_target,)
    lhs = source.reference + "." + _identifier(field.name, dialect)
    dtype = _join_dtype(field) if infer_keys else ""
    for order, target in enumerate(opposites):
        if not target.reference:
            continue
        keys = ({condition for a, b in ((source, target), (target, source))
                 for condition in _fk_conditions(a, b, schema, dialect, individual=True)}
                if schema is not None else set())
        for other in target.fields:
            rhs = target.reference + "." + _identifier(other.name, dialect)
            fk = lhs + " = " + rhs in keys or rhs + " = " + lhs in keys
            same = field.name == other.name
            if infer_keys and dialect != "postgres":
                same = field.name.lower() == other.name.lower()
            compatible = bool(dtype and dtype == _join_dtype(other)) if infer_keys else _compatible(field, other)
            if fk or infer_keys and same or compatible:
                rank = -4 if fk else -3 if same else -1
                if infer_keys and same and compatible:
                    rank = -5  # Identical known key, without a cast or a name-only guess.
                yield target, other, rank, order if infer_keys else 0

def _predicate(document: str, context: Context, offers: _Offers, schema: SchemaContext, dialect: str,
               infer_keys: bool, style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    field = context.predicate_field
    if field is None:
        return
    lead = _clause_separator(document, context.start)
    family = _type_family(field.type)
    for target, other, rank, order in _counterparts(context, field, schema, dialect, infer_keys=infer_keys):
        rhs = target.reference + "." + _identifier(other.name, dialect)
        if infer_keys:
            rhs += _comparison_cast(field, other, dialect)
        offers.add(Suggestion("= " + rhs, lead + "= " + rhs, "foreign key" if rank == -4 else other.type,
                              "join"), relevance=rank, source_order=order)
    ops = ["=", "IN", "<>", "IS NULL", "IS NOT NULL"]
    if family in {"number", "time", "text"}:
        ops[2:2] = [">", "<", ">=", "<=", "BETWEEN"]
    if family == "text":
        ops.extend(["LIKE", "NOT LIKE", *(["ILIKE"] if dialect_name(dialect) != "sqlite" else [])])
    if family == "boolean" and context.join_target is None:
        if context.missing_group_by:
            _group_edit(document, context, offers, style)
            gb = _kw("GROUP BY", style)
            insert, end, back = _keyword_edit(document, context, gb)
            offers.add(Suggestion(gb, lead + insert, "native SQL continuation", "keyword",
                                  cursor_back=back, end=end), relevance=-1)
        ops[:0] = ["AND", "OR"]  # A boolean field is already a complete predicate.
    for rank, phrase in enumerate(ops):
        styled = _kw(phrase, style) if phrase[0].isalpha() else phrase
        if phrase == "IN":
            insert, end, back = f"{styled} ()", None, 1
        elif phrase.endswith("NULL"):
            insert, end, back = styled, None, 0
        else:
            insert, end, back = _keyword_edit(document, context, styled)
        offers.add(Suggestion(styled, lead + insert, "comparison operator", "keyword", cursor_back=back, end=end),
                   relevance=rank)


def _operand(context: Context, offers: _Offers, dialect: str, expected: str,
             style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    if context.token or context.quote or context.qualifier:
        return
    family = _type_family(expected)
    if context.call is not None and _parts(context.call.name, dialect)[-1].lower() == "count":
        offers.add(Suggestion("*", "*", "count rows", "snippet"), relevance=-1)
    if family in {"text", "time"} or family != "array" and context.value_field is not None and context.value_field.values:
        offers.add(Suggestion("''", "''", "string literal", "snippet", cursor_back=1, tab_stops=(1,)), relevance=1)
    elif family == "number":
        offers.add(Suggestion("0", "0", "numeric literal", "snippet"), relevance=1)
    elif family == "boolean":
        for word in ("TRUE", "FALSE"):
            styled = _lit(word, style)
            offers.add(Suggestion(styled, styled, "boolean literal", "keyword"), relevance=1)
    elif family == "array" and dialect_name(dialect) != "sqlite":
        insert = f"{_kw('ARRAY', style)}[]" if dialect_name(dialect) == "postgres" else "[]"
        offers.add(Suggestion(insert, insert, "array literal", "snippet", cursor_back=1,
                              tab_stops=(len(insert) - 1,)), relevance=1)
    null_word = _lit("NULL", style)
    offers.add(Suggestion(null_word, null_word, "null literal", "keyword"), relevance=5)


def _continuations(document: str, context: Context, phrases: tuple[str, ...], offers: _Offers,
                   style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    if context.qualifier or context.quote:
        return
    token = context.token.upper()
    lead = _clause_separator(document, context.start)
    # Keep the original suffix intact, even when it starts at the caret.
    suffix = _following(document, context.end)
    next_word = re.match(r"[\w$]+", suffix)
    for rank, phrase in enumerate(phrases):
        if not phrase.startswith(token):
            continue
        if next_word and phrase.split()[0] == next_word.group().upper():
            continue  # Don't insert AS before an existing AS, or WHERE before WHERE.
        if phrase == "AS (" and not token and suffix.startswith("("):
            continue  # The existing parentheses can be the CTE's output column list.
        styled_phrase = _kw(phrase, style)
        insert = f"{_kw('USING', style)} (" if phrase == "USING" else styled_phrase
        if phrase in {"IN", "NOT IN"} and not suffix.startswith("("):
            offers.add(Suggestion(styled_phrase, lead + styled_phrase + " ()", "native SQL continuation", "keyword", cursor_back=1),
                       relevance=rank)
            continue
        if insert.endswith("(") and suffix.startswith("("):
            insert = insert[:-1].rstrip()
            if not insert:
                continue
        if suffix.startswith("(") and phrase in {"USING", "IN", "NOT IN"}:
            end = len(document) - len(suffix) + 1
            offers.add(Suggestion(styled_phrase, lead + styled_phrase + document[context.end:end], "native SQL continuation", "keyword", end=end),
                       relevance=rank)
            continue
        insert, end, back = _keyword_edit(document, context, insert)
        effective_rank = -1 if (phrase == "GROUP BY" and context.missing_group_by and context.clause == "after_where") else rank
        offers.add(Suggestion(styled_phrase, lead + insert, "native SQL continuation", "keyword", cursor_back=back, end=end),
                   relevance=effective_rank)


def _snippet(label: str, template: str, detail: str) -> Suggestion:
    # Compile the editable gaps once. Markers never enter the authored document.
    stops = tuple(match.start() - index for index, match in enumerate(re.finditer(r"\|", template)))
    insert = template.replace("|", "")
    return Suggestion(label, insert, detail, "snippet", cursor_back=len(insert) - stops[0] if stops else 0,
                      tab_stops=stops)


_EXPRESSION_CLAUSES = {"select", "where", "having", "on", "update_set", "set", "returning"}
_SNIPPETS = (
    (_EXPRESSION_CLAUSES, _snippet("CASE WHEN", "CASE WHEN | THEN | ELSE | END", "conditional expression")),
    (_EXPRESSION_CLAUSES, _snippet("CAST", "CAST(| AS |)", "native cast expression")),
    (_EXPRESSION_CLAUSES, _snippet("EXTRACT", "EXTRACT(| FROM |)", "native date/time field extraction")),
    ({"select"}, _snippet("COUNT(*)", "COUNT(*)", "count rows")),
    ({"where", "having", "on"}, _snippet("EXISTS", "EXISTS (SELECT 1 FROM |)", "existence predicate")),
    ({"select", "window"}, _snippet("OVER", "OVER (PARTITION BY | ORDER BY |)", "window specification")),
    ({"statement"}, _snippet("SELECT FROM", "SELECT | FROM |", "projection and source")),
    ({"statement"}, _snippet("WITH … AS (…)", "WITH | AS (SELECT |) SELECT |", "common table expression")),
)


def _syntax(document: str, context: Context, offers: _Offers, dialect: str,
            style: CompletionStyle = DEFAULT_COMPLETION_STYLE) -> None:
    native = keywords_for(dialect)
    words = _CLAUSE_KEYWORDS.get(context.clause, "NOT NULL CASE").split()
    for rank, word in enumerate(words):
        if word in native:
            if word == "DISTINCT" and context.clause == "select" and not (
                    context.at_select_start or (context.call is not None and context.call.argument == 0)):
                continue
            statement = context.clause == "statement"
            styled = _lit(word, style) if word in {"NULL", "TRUE", "FALSE"} else _kw(word, style)
            insert, end, back = _keyword_edit(document, context, styled, space=_has_operand(word))
            if statement:
                relevance = rank
            elif word == "DISTINCT" and context.at_select_start:
                relevance = 2
            elif ("keyword", "", word) in offers.usage:
                relevance = 3
            else:
                relevance = 4
            offers.add(Suggestion(styled, insert, "native SQL keyword", "keyword", cursor_back=back, end=end),
                       relevance=relevance, category="keyword", usage_name=word)
    if context.group_slot:
        _group_edit(document, context, offers, style)
    if context.clause == "select" and not context.token:
        for relation in context.relations:
            if relation.outer or not relation.reference or not _addressable_fields(relation, dialect):
                continue
            projection = ", ".join(relation.reference + "." + _identifier(field.name, dialect)
                                   for field in relation.fields)
            offers.add(Suggestion(relation.reference + ".* columns", projection,
                                  "explicit projection list", "expansion"), relevance=2)
    following_paren = _following(document, context.end).startswith("(")
    for clauses, snippet in _SNIPPETS:
        if context.clause not in clauses or following_paren and "(" in snippet.insert:
            continue
        if snippet.label == "EXTRACT" and dialect_name(dialect) == "sqlite":
            continue
        if snippet.label == "COUNT(*)":
            fn_mode = style.function_case if style.function_case != "preserve" else style.keyword_case
            styled_snippet = replace(snippet, label=_styled(snippet.label, fn_mode), insert=_styled(snippet.insert, fn_mode))
        else:
            styled_snippet = replace(snippet, label=_kw(snippet.label, style), insert=_kw(snippet.insert, style))
        offers.add(styled_snippet, name=styled_snippet.label, relevance=5)
    if context.clause == "insert_columns" and not context.token:
        used = set(context.used_columns)
        fields = [field for relation in context.relations for field in relation.fields if field.name not in used]
        if fields:
            offers.add(Suggestion("All missing columns", ", ".join(_identifier(field.name, dialect) for field in fields),
                                  "insert column list", "expansion"), force=True, relevance=1)


def complete(document: str, offset: int, schema: SchemaContext, *, dialect: str = "postgres",
             parameters: Iterable[str] = (), usage: Usage | None = None, values: Values | None = None,
             manual: bool = False, auto_from: bool = True, qualify_columns: bool = True,
             auto_cte_from: bool | None = None, infer_join_keys: bool = False,
             style: CompletionStyle | None = None) -> Completion:
    """Propose native SQL edits from immutable scope and cached metadata only."""
    effective_style = DEFAULT_COMPLETION_STYLE if style is None else style
    parameters = tuple(parameters)
    context = analyze(document, offset, schema, dialect=dialect, parameters=parameters, infer_join_keys=infer_join_keys)
    # Template editors disable physical pool source edits but may opt into CTE sources.
    add_cte_source = auto_from if auto_cte_from is None else auto_cte_from
    if (not add_cte_source and context.token == "*" and context.qualifier
            and context.projection_source_start is not None):
        context = replace(context, start=context.end, token="", qualifier="", clause="after_select",
                          projection_unbound=False, projection_source_start=None)
    offers = _Offers(context, usage or {})
    if context.blocked and not context.literal:
        return Completion(context)
    if infer_join_keys and context.join_equality is not None and context.join_target is not None:
        lhs, rhs, at = context.join_equality
        target = context.join_target
        if rhs is not None:
            if (any(f is lhs for f in target.fields) != any(f is rhs for f in target.fields)
                    and (cast := _comparison_cast(lhs, rhs, dialect))):
                offers.add(Suggestion(cast, cast, "cast join key to " + lhs.type, "join", start=at, end=at),
                           force=True, relevance=-5)
        else:
            for relation, field, rank, order in _counterparts(context, lhs, schema, dialect, infer_keys=True):
                if context.qualifier and not _same_name(context.qualifier, relation.reference, dialect):
                    continue
                cast = _comparison_cast(lhs, field, dialect)
                component = _identifier(field.name, dialect, context.quote)
                label = relation.reference + "." + component + cast
                insert = component + cast if context.qualifier else label
                kind = "join"
                if context.qualifier and not cast:
                    label, kind = relation.reference + "." + field.name, "column"
                if at == context.start and not context.qualifier and document[at - 1:at] == "=":
                    insert = " " + insert
                offers.add(Suggestion(label, insert, field.type or "join key", kind, field.doc),
                           name=field.name, relevance=rank - 1, source_order=order)
    phrases = continuations_for(context.clause, dialect)
    if context.predicate_field is not None:
        _predicate(document, context, offers, schema, dialect, infer_join_keys, effective_style)
        return Completion(context, offers.result())
    if context.clause == "cte_first_name" and not context.token and not manual:
        return Completion(context)  # The user is naming the CTE, not choosing a catalog item.
    if phrases is not None:
        if context.clause == "after_join" and (re.match(r"(?:ON|USING)\b", _following(document, context.end), re.I)
                                                or _has_following_alias(document, context.end)):
            return Completion(context)  # Predicates are mutually exclusive and belong after the alias.
        _continuations(document, context, phrases, offers, effective_style)
        if context.clause == "after_join":
            _joins(document, context, offers, schema, dialect, infer_join_keys, effective_style)
        if not context.quote and not context.qualifier:
            _group_edit(document, context, offers, effective_style)
        return Completion(context, offers.result())
    call_routines = _call_routines(context, schema, dialect)
    signature, expected = _signature(context, call_routines)
    relation_qualifier = bool(context.qualifier and any(
        _same_name(relation.reference, context.qualifier, dialect) for relation in context.relations))
    alias_token = bool(not context.qualifier and context.token and any(
        relation.reference and _same_name(relation.reference, context.token, dialect) for relation in context.relations))
    if context.call is not None and (relation_qualifier or alias_token):
        # Typing a relation alias inside a function call prioritizes column/alias
        # suggestions over the function's signature hint.
        signature = None
    if context.value_field is not None:
        expected = context.value_field.type
        if context.value_operator == "ARRAY_ELEMENT":
            expected = re.sub(r"\[\d*\]$|\s+(?:array|list)$", "", expected, flags=re.I)
    if context.literal:
        _values(context, offers, dialect, values)
        return Completion(context, offers.result(), signature)
    if context.value_operator == "IN" and not context.token:
        suffix = _following(document, context.end)
        if suffix.startswith("("):
            end = len(document) - len(suffix) + 1
            offers.add(Suggestion("(…)", document[context.start:end], "native membership list", "keyword", end=end))
        else:
            offers.add(Suggestion("(…)", "()", "native membership list", "keyword", cursor_back=1))
        return Completion(context, offers.result(), signature)
    if context.token.startswith("@"):
        for parameter in parameters:
            offers.add(Suggestion("@" + parameter, "@" + parameter, "function parameter", "parameter"), relevance=0)
        return Completion(context, offers.result(), signature)
    if context.clause.startswith("catalog_"):
        kind = context.clause.removeprefix("catalog_")
        kinds = {"domain", "composite"} if kind == "type" else {kind}
        _catalog_names(document, context, schema, offers, kinds)
        return Completion(context, offers.result())
    if context.clause in {"conflict_target", "conflict_keys"}:
        _conflict_targets(document, context, schema, offers)
        return Completion(context, offers.result())
    if context.clause == "statement" and context.call is None:
        if not context.qualifier and not context.quote:
            _syntax(document, context, offers, dialect, effective_style)
        if (context.statement_relation_start is not None and (context.token or context.qualifier or context.quote)
                and dialect_name(dialect) == "postgres"):
            _tables(document, context, schema, offers, dialect, effective_style)
        return Completion(context, offers.result(), signature)
    if context.call and expected == "relation":
        _tables(document, replace(context, clause="relation", statement_relation_start=None), schema, offers, dialect, effective_style)
        return Completion(context, offers.result(), signature)
    if context.call and expected == "identifier":
        if not context.qualifier and not _following(document, context.end).startswith("."):
            _columns(context, offers, dialect, "")
        return Completion(context, offers.result(), signature)
    if context.clause in {"type", "cast", "cast_type"}:
        if not context.qualifier:
            for name in types_for(dialect):
                styled = _styled(name, effective_style.type_case)
                offers.add(Suggestion(styled, styled, "native data type", "type"), relevance=0)
        if dialect_name(dialect) == "postgres":
            _catalog_names(document, context, schema, offers, {"composite", "domain"})
        return Completion(context, offers.result(), signature)
    if (context.call and context.call.name.casefold() == "extract" and context.call.argument == 0
            and dialect_name(dialect) != "sqlite"):
        fields = "YEAR MONTH DAY HOUR MINUTE SECOND QUARTER WEEK DOW DOY EPOCH"
        for name in fields.split():
            styled = _kw(name, effective_style)
            offers.add(Suggestion(styled, styled, "native date/time field", "keyword"), relevance=0)
        return Completion(context, offers.result(), signature)
    if context.projection_unbound and context.ctes:
        if _cte_projections(document, context, offers, dialect, auto_from=add_cte_source,
                            qualify_columns=qualify_columns, style=effective_style):
            return Completion(context, offers.result(), signature)
    _star(document, context, offers, dialect)
    if context.token == "*":
        return Completion(context, offers.result(), signature)
    relation_only = context.clause in _RELATION_CLAUSES and context.call is None
    if relation_only:
        _tables(document, context, schema, offers, dialect, effective_style)
    elif context.clause != "call" or context.call is not None:
        following_dot = _following(document, context.end).startswith(".")
        _columns(context, offers, dialect, expected, following_dot, schema,
                 qualify_columns=qualify_columns, infer_keys=infer_join_keys)
        if not context.relations and not context.qualifier and not following_dot and context.clause == "select":
            _pool_columns(document, context, schema, offers, dialect,
                          auto_from=auto_from, qualify_columns=qualify_columns, style=effective_style)
    if context.clause not in _COLUMN_CLAUSES:
        # A qualifier belonging to a relation resolves columns only, not global
        # functions. Unknown qualifiers can resolve a real native routine schema.
        relation_qualifier = context.qualifier and any(
            _same_name(relation.reference, context.qualifier, dialect) for relation in context.relations)
        if not relation_qualifier:
            _functions(document, context, schema, offers, dialect, relation_only, effective_style)
    _joins(document, context, offers, schema, dialect, infer_join_keys, effective_style)
    _values(context, offers, dialect, values)
    if (context.call or context.value_field) and not context.token and not context.qualifier:
        _operand(context, offers, dialect, expected, effective_style)
        return Completion(context, offers.result(), signature)
    if not context.qualifier and not context.quote:
        syntax_context = (replace(context, clause="select")
                          if context.call and (context.clause in _RELATION_CLAUSES or context.clause == "call") else context)
        _syntax(document, syntax_context, offers, dialect, effective_style)
    hint = "Cached metadata only" if manual and not offers.rows else ""
    items = offers.result()
    if relation_only and context.start == context.end and context.start > 0 and document[context.start - 1:context.start].isalnum():
        items = tuple(replace(item, insert=" " + item.insert) for item in items)
    elif context.clause == "select" and document[context.end:context.end + 1].isalnum() and context.start == context.end:
        # A blank slot flush against FROM needs one separator, after the caret.
        items = tuple(replace(item, insert=item.insert + " ", cursor_back=1) if item.kind == "column" else item
                      for item in items)
    return Completion(context, items, signature, hint)
