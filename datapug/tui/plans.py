"""Memory-only PostgreSQL plan import and estimate comparison. No execution path."""
from __future__ import annotations

import difflib
import json
import math
from dataclasses import dataclass

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static, TextArea

from .editing import DraftTextArea


IMPORT_LIMIT = 64_000
QUALS = ("Filter", "Index Cond", "Recheck Cond", "Hash Cond", "Merge Cond", "Join Filter",
         "One-Time Filter", "TID Cond", "TID Range Cond", "Run Condition")
KEYS = ("Sort Key", "Presorted Key", "Group Key", "Hash Key", "Partition Key")
ESTIMATES = ("Plan Rows", "Startup Cost", "Total Cost", "Plan Width")
_ACTUAL = ("Actual Rows", "Actual Loops", "Actual Startup Time", "Actual Total Time")


def _number(value: object) -> bool:
    return type(value) is int and 0 <= value <= 2**64 or type(value) is float and math.isfinite(value) and value >= 0


def _json_object(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def import_actual_plan(text: str) -> dict:
    """Accept native JSON, including COSTS OFF or TIMING OFF. Never accept a SQL command."""
    if len(text) > IMPORT_LIMIT:
        raise ValueError(f"Plan exceeds {IMPORT_LIMIT:,} characters.")
    try:
        document = json.loads(text, object_pairs_hook=_json_object)
        # Reject malformed Unicode, non-standard numbers, and very deep ancillary data,
        # including unknown fields that can still reach raw copy or a widget.
        work = [(document, 0)]
        while work:
            value, depth = work.pop()
            if depth > 80:
                raise ValueError
            if isinstance(value, dict):
                work.extend((child, depth + 1) for child in value.values())
                work.extend((key, depth + 1) for key in value)
            elif isinstance(value, list):
                work.extend((child, depth + 1) for child in value)
            elif isinstance(value, str):
                value.encode("utf-8")
            elif isinstance(value, float) and not math.isfinite(value):
                raise ValueError
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid or excessively nested PostgreSQL JSON.") from exc
    if not isinstance(document, list) or not document:
        raise ValueError("Expected a PostgreSQL JSON array containing Plan objects.")
    for statement in document:
        if not isinstance(statement, dict) or not isinstance(statement.get("Plan"), dict):
            raise ValueError("Expected a PostgreSQL Plan object.")
        root = statement["Plan"]
        if not all(key in root for key in ("Actual Rows", "Actual Loops")):
            raise ValueError("Expected measured Actual Rows and Actual Loops, not an estimate.")
        if "Execution Time" in statement and not _number(statement["Execution Time"]):
            raise ValueError("Invalid execution time.")
        pending = [root]
        while pending:
            node = pending.pop()
            if not isinstance(node, dict) or not isinstance(node.get("Node Type"), str) or not node["Node Type"]:
                raise ValueError("Invalid plan node.")
            if any(not _number(node[k]) for k in ESTIMATES + _ACTUAL if k in node):
                raise ValueError("Invalid plan metrics.")
            if any(not isinstance(node[k], str) for k in QUALS if k in node):
                raise ValueError("Invalid plan condition.")
            if any(not isinstance(node[k], list) or not all(isinstance(s, str) for s in node[k])
                   for k in KEYS if k in node):
                raise ValueError("Invalid sort or grouping keys.")
            if "Plans" in node:
                if not isinstance(node["Plans"], list):
                    raise ValueError("Invalid child plans.")
                pending.extend(node["Plans"])
    return {"plan": document, "imported_actual": True, "raw_json": text, "truncated": False, "plan_limit": IMPORT_LIMIT}


@dataclass(frozen=True, repr=False)
class PlanSnapshot:
    source_key: str
    source_label: str
    raw: str
    actual: bool

    def compare(self, other: PlanSnapshot) -> str:
        if not self.source_key or self.source_key != other.source_key:
            raise ValueError("Plan comparison requires the same source workspace.")
        if self.actual or other.actual:
            raise ValueError("Only captured estimates can be compared.")
        def lines(plan: PlanSnapshot) -> list[str]:
            return json.dumps(json.loads(plan.raw), indent=2, sort_keys=True, ensure_ascii=False).splitlines()
        changes = difflib.unified_diff(lines(self), lines(other), fromfile=f"Pinned: {self.source_label}",
                                       tofile=f"Current: {other.source_label}", lineterm="")
        return "\n".join(changes) or "Identical estimated plans."


_DIALOG_CSS = """
    .plan-dialog { width: 100; max-width: 96%; height: 36; max-height: 95%;
        background: $surface; border: thick $primary; padding: 0 1; }
    .plan-dialog Horizontal { height: auto; }
    .plan-dialog TextArea { height: 1fr; }
"""


class ImportActualPlan(ModalScreen[dict | None]):
    DEFAULT_CSS = "ImportActualPlan { align: center middle; }" + _DIALOG_CSS
    BINDINGS = [Binding("escape", "cancel", "Cancel"), Binding("ctrl+enter", "accept", "Import", priority=True)]

    def compose(self) -> ComposeResult:
        with Vertical(classes="plan-dialog"):
            yield Static("Import actual plan · paste PostgreSQL JSON · local data only", markup=False)
            yield DraftTextArea(id="actual-plan-json", tab_behavior="focus")
            yield Static("", id="actual-plan-error", markup=False)
            with Horizontal():
                yield Button("Import", variant="primary", id="import-plan")
                yield Button("Cancel", id="cancel-import")

    def on_mount(self) -> None:
        self.query_one(TextArea).focus()

    @on(Button.Pressed, "#import-plan")
    def action_accept(self) -> None:
        try:
            result = import_actual_plan(self.query_one(TextArea).text)
        except ValueError as exc:
            self.query_one("#actual-plan-error", Static).update(str(exc))
        else:
            self.dismiss(result)

    @on(Button.Pressed, "#cancel-import")
    def action_cancel(self) -> None:
        self.dismiss(None)


class PlanComparison(ModalScreen):
    DEFAULT_CSS = "PlanComparison { align: center middle; }" + _DIALOG_CSS
    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, source: str, changes: str) -> None:
        super().__init__()
        self.source = source
        self.changes = changes

    def compose(self) -> ComposeResult:
        with Vertical(classes="plan-dialog"):
            yield Static(f"Pinned vs current estimate · {self.source} · planner costs, not elapsed time", markup=False)
            yield DraftTextArea(self.changes, read_only=True, soft_wrap=False, tab_behavior="focus")
            yield Button("Close", id="close-comparison")

    def discard(self) -> None:
        self.changes = ""
        for area in self.query(TextArea):
            area.load_text("")
        if self.is_mounted and self.app.screen is self:
            self.dismiss()

    @on(Button.Pressed, "#close-comparison")
    def action_close(self) -> None:
        self.dismiss()
