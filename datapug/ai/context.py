"""Immutable AI proposal value models shared by overlay review and the TUI."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from datapug.sql import FnDef

if TYPE_CHECKING:
    from datapug.dbt_edits import DbtDraft
    from datapug.dbt_move import DbtFileMove


@dataclass(frozen=True)
class AIQuery:
    """One proposed SQL query page."""

    title: str
    body: str


@dataclass(frozen=True)
class AIProposal:
    """Reviewed host-side artifact bundle staged for Apply / Save / Review."""

    body: str
    function: FnDef | None = None
    arguments: str = ""
    original_name: str | None = None
    queries: tuple[AIQuery, ...] = ()
    dbt_drafts: tuple[DbtDraft, ...] = ()
    dbt_document: str | None = None  # An unlinked query page, never a project filename.
    dbt_move: DbtFileMove | None = None

    @property
    def kind(self) -> str:
        if self.dbt_drafts or self.dbt_document is not None or self.dbt_move is not None:
            return "dbt"
        if self.queries:
            return "queries"
        if self.function is None:
            return "document"
        return "function_create" if self.original_name is None else "function_edit"
