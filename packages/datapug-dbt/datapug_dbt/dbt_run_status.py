"""Shared dbt run-node failure status predicates and repair request models."""
from __future__ import annotations

from dataclasses import dataclass

FAILED_NODE_STATUSES = frozenset({"fail", "failed", "error", "runtime error", "runtime_error"})


def is_failed_node_status(status: str) -> bool:
    return isinstance(status, str) and status.casefold() in FAILED_NODE_STATUSES


def short_node_name(unique_id: str) -> str:
    kind, _, rest = unique_id.partition(".")
    name = rest.partition(".")[2] or unique_id
    if kind == "test":
        base, _, suffix = name.rpartition(".")
        if base and len(suffix) == 10 and all(ch in "0123456789abcdef" for ch in suffix):
            return base
    return name


@dataclass(frozen=True)
class RunFailureItem:
    unique_id: str
    status: str
    reason: str = ""
    path: str = ""
    row: int | None = None
    revision: str = ""
    parents: tuple[str, ...] = ()
    failure_count: int | None = None
    test_kind: str = ""


@dataclass(frozen=True)
class RunFixRequest:
    run_id: str
    project: str
    label: str
    target: str
    status: str
    exit_code: int | None
    messages: tuple[str, ...]
    failures: tuple[RunFailureItem, ...]
    fix_all: bool = False


def run_fix_title(request: RunFixRequest) -> str:
    if request.fix_all:
        count = len(request.failures)
        if count > 1:
            return f"Fix all {count} dbt failures"[:80]
        if count == 1:
            return f"Fix {short_node_name(request.failures[0].unique_id)}"[:80]
        return f"Fix {request.label or 'dbt run'} failure"[:80]
    if request.failures:
        return f"Fix {short_node_name(request.failures[0].unique_id)}"[:80]
    return "Fix dbt run failure"


def run_fix_prompt(request: RunFixRequest) -> str:
    if request.fix_all:
        count = len(request.failures)
        if count:
            names = ", ".join(short_node_name(item.unique_id) for item in request.failures[:6])
            more = f" (+{count - 6} more)" if count > 6 else ""
            return f"Fix all {count} dbt failures in {request.label or 'dbt run'}: {names}{more}"
        return f"Fix the dbt failure in {request.label or 'dbt run'}"
    if request.failures:
        item = request.failures[0]
        location = f" ({item.path})" if item.path else ""
        reason = f" — {item.reason}" if item.reason else ""
        return f"Fix dbt {item.status} on {short_node_name(item.unique_id)}{location}{reason}"[:4000]
    return f"Fix the dbt failure in {request.label or 'dbt run'}"
