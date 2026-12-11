"""Immutable completion-only context and edit proposals; never executable query ASTs."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Field:
    name: str
    type: str = ""
    table: str | None = None
    column: str | None = None
    doc: str = ""
    values: tuple[object, ...] | None = None
    occurrence: object | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Relation:
    name: str
    reference: str
    fields: tuple[Field, ...] = ()
    table: str | None = None
    doc: str = ""
    projection_slots: tuple[Field, ...] | None = None  # Includes anonymous expressions when ordered.
    outer: bool = False


@dataclass(frozen=True)
class Call:
    name: str
    argument: int = 0
    start: int = 0


@dataclass(frozen=True)
class Context:
    start: int
    end: int
    token: str = ""
    qualifier: str = ""
    quote: str = ""
    clause: str = "statement"
    blocked: bool = False
    relations: tuple[Relation, ...] = ()
    ctes: tuple[Relation, ...] = ()
    outputs: tuple[Field, ...] = ()
    join_target: Relation | None = None
    join_left: tuple[Relation, ...] = ()
    call: Call | None = None
    value_field: Field | None = None
    value_prefix: str = ""
    literal: bool = False
    used_columns: tuple[str, ...] = ()
    statement_start: int = 0
    statement_end: int = 0
    # Visible aliases include CTE aliases and explicit query aliases; avoid collisions.
    identifiers: tuple[str, ...] = ()
    # Completion-only projection edits; None preserves older snapshot callers.
    group_outputs: tuple[Field, ...] | None = None
    group_expressions: tuple[str, ...] = ()
    group_prefix: str = ""
    group_slot: bool = False
    # First relation token of an otherwise fresh statement (including qualifiers).
    statement_relation_start: int | None = None
    conflict_table: str | None = None
    projected_fields: tuple[Field, ...] = ()
    predicate_field: Field | None = None
    value_operator: str = ""
    # CTE declarations are potential sources in a SELECT whose FROM is unwritten.
    projection_unbound: bool = False
    # A lone projection can add its source in the same edit, including its qualifier.
    projection_source_start: int | None = None
    # Simple JOIN equality at the caret; the RHS is present only once fully bound.
    join_equality: tuple[Field, Field | None, int] | None = None
    # True only for a standalone projection star with a known ordered input.
    editable_star: bool = False
    projection_after_comma: bool = False
    # The active join still owns its operands after a whole-predicate edit stops being legal.
    join_condition_started: bool = False
    # True immediately after SELECT (before the first projection expression).
    at_select_start: bool = False
    # True when SELECT contains aggregates and non-aggregate expressions without a GROUP BY clause.
    missing_group_by: bool = False


@dataclass(frozen=True)
class Suggestion:
    label: str
    insert: str
    detail: str = ""
    kind: str = "keyword"
    documentation: str = ""
    cursor_back: int = 0
    # Optional absolute span override (e.g. qualified star expansion).
    start: int | None = None
    end: int | None = None
    table: str | None = None
    # Editable gaps in insertion order, relative to insert (never to the source document).
    tab_stops: tuple[int, ...] = ()


@dataclass(frozen=True)
class Signature:
    label: str
    parameters: tuple[str, ...]
    active_parameter: int
    return_type: str = ""
    documentation: str = ""
    separator: str = ", "


@dataclass(frozen=True)
class Completion:
    context: Context
    items: tuple[Suggestion, ...] = ()
    signature: Signature | None = None
    hint: str = ""


@dataclass(frozen=True, slots=True)
class CompletionStyle:
    """Optional casing hints for completion proposals (never changes SQL scope)."""

    keyword_case: str = "preserve"   # "preserve" | "lower" | "upper"
    type_case: str = "preserve"      # "preserve" | "lower" | "upper"
    function_case: str = "preserve"  # "preserve" | "lower" | "upper"
    literal_case: str = "preserve"   # "preserve" | "lower" | "upper"


DEFAULT_COMPLETION_STYLE = CompletionStyle()
