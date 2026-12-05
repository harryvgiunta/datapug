"""Lazy lookup indexes over immutable SQL completion metadata, never live sources."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType

from datapug.sql import FnDef, RoutineDef, SchemaContext, TableDef, format_parameters, parameter_types, relation_parts

from .catalog import expressions_for, functions_for


@dataclass(frozen=True, slots=True, eq=False)
class _Identity[T]:
    # Strong, bounded cache keys: tuple identity is cheap to compare and lets a
    # dbt binding overlay reuse the native index without sharing its bindings.
    value: T

    def __hash__(self) -> int:
        return id(self.value)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Identity) and self.value is other.value


def _freeze[K, V](groups: dict[K, list[V]]) -> Mapping[K, tuple[V, ...]]:
    return MappingProxyType({key: tuple(values) for key, values in groups.items()})


_cached_parts = lru_cache(maxsize=8192)(relation_parts)


def _parsed(name: str, dialect: str) -> tuple[str, ...] | None:
    return (_cached_parts if len(name) <= 512 else relation_parts)(name, dialect=dialect)


def parts(name: str, dialect: str) -> tuple[str, ...]:
    return _parsed(name, dialect) or (name,)


@dataclass(frozen=True, slots=True)
class _TableIndex:
    entries: tuple[tuple[TableDef, tuple[str, ...]], ...]
    by_namespace: Mapping[tuple[str, ...], tuple[tuple[TableDef, tuple[str, ...]], ...]]
    namespaces: tuple[str, ...]
    exact: Mapping[str, TableDef]
    by_parts: Mapping[tuple[str, ...], TableDef]
    by_bare: Mapping[str, TableDef | None]


@lru_cache(maxsize=4)
def _table_index(tables: _Identity[tuple[TableDef, ...]], dialect: str) -> _TableIndex:
    groups: dict[tuple[str, ...], list[tuple[TableDef, tuple[str, ...]]]] = defaultdict(list)
    namespaces: dict[str, None] = {}
    exact: dict[str, TableDef] = {}
    by_parts: dict[tuple[str, ...], TableDef] = {}
    by_bare: dict[str, TableDef | None] = {}
    entries = []
    for table in tables.value:
        parsed = _parsed(table.name, dialect)
        name = parsed or (table.name,)
        entry = (table, name)
        entries.append(entry)
        groups[name[:-1]].append(entry)
        if len(name) > 1:
            namespaces[name[0]] = None
        exact.setdefault(table.name, table)
        if parsed is not None:
            by_parts.setdefault(parsed, table)
            by_bare[parsed[-1]] = None if parsed[-1] in by_bare else table
    return _TableIndex(tuple(entries), _freeze(groups), tuple(namespaces), MappingProxyType(exact),
                       MappingProxyType(by_parts), MappingProxyType(by_bare))


def table_index(schema: SchemaContext, dialect: str) -> _TableIndex:
    return _table_index(_Identity(schema.tables), dialect)


def completion_table(schema: SchemaContext, name: str, dialect: str) -> TableDef | None:
    # Dynamic lookup layers (dbt's shadow bindings) remain authoritative.
    if type(schema) is not SchemaContext:
        return schema.table_by_name(name, dialect=dialect)
    if dialect == 'postgres':
        parsed = _parsed(name, dialect)
        return schema.visible_table(parsed, dialect) if parsed else None
    index = table_index(schema, dialect)
    if (table := index.exact.get(name)) is not None:
        return table
    parsed = _parsed(name, dialect)
    if parsed is None:
        return None
    if (table := index.by_parts.get(parsed)) is not None:
        return table
    if dialect in {"sqlite", "duckdb"} and (table := schema.visible_table(parsed, dialect)) is not None:
        return table
    if len(parsed) != 1:
        return None
    if schema.default_schema is not None:
        if (table := index.by_parts.get((schema.default_schema, parsed[0]))) is not None:
            return table
    return index.by_bare.get(parsed[0])


@dataclass(frozen=True, slots=True)
class _RoutineIndex:
    by_kind: Mapping[tuple[tuple[str, ...] | None, str], tuple[tuple[RoutineDef, tuple[str, ...]], ...]]
    by_parts: Mapping[tuple[str, ...], tuple[RoutineDef, ...]]
    by_bare: Mapping[str, tuple[RoutineDef, ...]]
    ambiguous: frozenset[str]


@lru_cache(maxsize=4)
def _routine_index(routines: _Identity[tuple[RoutineDef, ...]], fns: _Identity[tuple[FnDef, ...]],
                   dialect: str) -> _RoutineIndex:
    groups: dict[tuple[tuple[str, ...] | None, str], list[tuple[RoutineDef, tuple[str, ...]]]] = defaultdict(list)
    by_parts: dict[tuple[str, ...], list[RoutineDef]] = defaultdict(list)
    by_bare: dict[str, list[RoutineDef]] = defaultdict(list)
    namespaces: dict[str, tuple[str, ...]] = {}
    ambiguous: set[str] = set()

    def add(routine: RoutineDef) -> None:
        name = parts(routine.name, dialect)
        by_parts[name].append(routine)
        by_bare[name[-1].casefold()].append(routine)
        if namespaces.setdefault(name[-1], name) != name:
            ambiguous.add(name[-1])
        if routine.kind != "syntax":
            kind = routine.kind if routine.kind in {"table", "procedure"} else ""
            entry = (routine, name)
            groups[(None, kind)].append(entry)
            groups[(name[:-1], kind)].append(entry)

    # A populated catalog is authoritative; grammar expressions may still be
    # absent from it, and saved relations are local rather than server routines.
    for routine in routines.value or functions_for(dialect):
        add(routine)
    for routine in expressions_for(dialect):
        if routine.name not in by_bare:
            add(routine)
    for fn in fns.value:
        parameters = tuple(format_parameters(fn).split(", ")) if fn.params else ()
        add(RoutineDef(fn.name, parameters, "table", fn.doc, "table", parameter_types=parameter_types(fn)))
    return _RoutineIndex(_freeze(groups), _freeze(by_parts), _freeze(by_bare), frozenset(ambiguous))


def routine_index(schema: SchemaContext, dialect: str) -> _RoutineIndex:
    return _routine_index(_Identity(schema.routines), _Identity(schema.fns), dialect)
