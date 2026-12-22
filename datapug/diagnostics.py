"""Shared immutable diagnostic and hover-insight models for SQL and extension analyzers."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from datapug.sql import ColumnDef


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
    missing_source: Any | None = None
    alias_definition: tuple[int, int] | None = None  # Half-open authored span of the alias declaration token.
    alias_relation: tuple[int, int] | None = None  # Half-open authored span of the aliased relation clause.


@dataclass(frozen=True, slots=True)
class IndexNote:
    message: str
    path: str = ""
    revision: str = ""
    start: int | None = None

    @property
    def label(self) -> str:
        return f"dbt index  {self.message}"
