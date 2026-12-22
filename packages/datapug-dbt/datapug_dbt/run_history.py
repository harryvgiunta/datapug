"""Bounded, display-only history of finalized dbt runs. Never a source of commands."""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

from datapug_dbt.dbt_run import DBT_STARTUP_MESSAGES, dbt_execution_time, dbt_row_count
from datapug.storage import _JSONStore, _record

MAX_RECORDS = 30
MAX_TOTAL_RECORDS = 120
MAX_NODES = 128
MAX_MESSAGES = 32
_MAX_TOTAL_NODES = 2048
_MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class RunNode:
    unique_id: str
    status: str
    reason: str = ""
    path: str = ""
    row: int | None = None
    revision: str = ""
    rows_affected: int | None = None
    execution_time: float | None = None


@dataclass
class RunRecord:
    id: str
    workspace: str
    project: str
    label: str
    target: str
    started: float
    status: str = "running"
    finished: float | None = None
    exit_code: int | None = None
    messages: list[str] = field(default_factory=list)
    nodes: dict[str, RunNode] = field(default_factory=dict)
    file: str = ""
    reported_rows: int | None = None
    invocation_id: str = ""
    artifact_dir: str = ""
    log_dir: str = ""
    route_digest: str = ""
    kind: str = "dbt"  # In-memory only: "dbt" persists to dbt-runs.json, "command" stays session-only.

    def add_message(self, text: str) -> bool:
        if not text or text in self.messages:
            return False
        self.messages.append(text)
        self.messages = _bounded_messages(self.messages)
        return True

    def add_command_line(self, text: str) -> bool:
        """Append one sanitized output line to an in-memory terminal command record."""
        if len(self.messages) >= 500:
            self.messages = [*self.messages[-499:], text]
        else:
            self.messages.append(text)
        return True


def _bounded_messages(messages: list[str]) -> list[str]:
    if len(messages) <= MAX_MESSAGES:
        return messages
    startup = [m for m in DBT_STARTUP_MESSAGES if m in messages]
    tail = islice((m for m in reversed(messages) if m not in DBT_STARTUP_MESSAGES), MAX_MESSAGES - len(startup))
    return [*startup, *reversed(list(tail))]


_HASH = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_RUN_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}")
_NODE_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+){2,}")
_TARGET_PART = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
_TARGET = re.compile(rf"{_TARGET_PART}(?: / {_TARGET_PART})?")
_LABELS = {"dbt run", "Run", "Build", "Test", "Build & test", "Test file", "Run model", "Build model", "Test model",
           "Run selection", "Build selection", "Test selection", "Run unit test",
           "Seed", "Seed selection", "Snapshot", "Snapshot selection", "Source freshness", "Run operation",
           "Run model (full refresh)", "Build model (full refresh)", "Run selection (full refresh)",
           "Build selection (full refresh)", "Seed selection (full refresh)",
           "AI dbt run", "AI dbt build", "AI dbt compile", "AI dbt test", "AI dbt debug"}
_TERMINAL = {"success", "failed", "cancelled"}
_NODE_STATES = {"success", "pass", "warn", "fail", "error", "runtime error", "skipped", "partial success", "no-op",
                "reused", "cancelled", "interrupted", "unverified"}
# An allowlist is intentional: errors from a driver, dbt adapter, profile or a subprocess
# can contain arbitrary SQL, credentials or rows, even if short, printable, and single-line.
_REASONS = {
    "Set the required environment variables in the shell that starts datapug.",
    "Install the profile's dbt adapter in the selected dbt runtime.",
    "Authentication failed. Check the target credentials and environment variables.",
    "Could not reach the database. Check the target host, port and network access.",
    "Check the database target's TLS settings and certificates.",
    "Check the target role's privileges on the database objects used by this node.",
    "Check SQL syntax in the node and its macros.",
    "Incomplete SQL query. Check for an unfinished expression, clause or parenthesis.",
    "SQL syntax error at a statement terminator (;). Run one query without an embedded terminator.",
    "SQL syntax error at a closing parenthesis. Check for an empty expression or unmatched parentheses.",
    "Column not found. Check the columns and aliases in the node's compiled SQL.",
    "Relation not found. Check the compiled database, schema and upstream models for this target.",
    "Install the project's dependencies with dbt deps in the selected runtime.",
    "Check the node and its dependencies; use dbt debug to verify the target.",
    "Review the test definition and its configured failure thresholds.",
    "Not executed. Check upstream failures and the selection.",
    "Only part of the node succeeded. Review the node and its dependencies before rerunning.",
    "Freshness warning threshold exceeded.",
    "Freshness error threshold exceeded.",
    "Source freshness check could not run.",
} | {f"SQL syntax error near {token}. Check that clause and the expression immediately before it."
     for token in ("SELECT", "FROM", "WHERE", "JOIN", "ON", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET", "UNION", "WITH", "AS")}
_MESSAGES = _REASONS | {
    *DBT_STARTUP_MESSAGES, "dbt finished processing the selection.",
    "Check the selected profile and target in profiles.yml, and the shell environment.",
    "Check dbt_project.yml and the project's required dbt Core version.",
    "Could not connect to the database. Check the target credentials and network access.",
    "dbt could not start with the required options. Check that the selected runtime has dbt Core and the target adapter installed.",
    "dbt did not identify this invocation; no results can be verified.",
    "No verified node results for this invocation. Check the dbt target and selection.",
    "dbt debug passed; the target connection works.", "dbt returned no verified connection check.",
    "Compiled the saved model.", "Compiled the selected nodes.",
    "Node display limit reached; additional nodes are not shown.",
    "Cancelled. Changes already committed by dbt may remain.",
    "Could not start or complete dbt. Check the project, runtime and target.", "The dbt run did not complete.",
    "The dbt workspace or target changed; nothing was executed.",
    "The selected file or run configuration changed; nothing was executed.",
    "PROTECTED: dbt target blocked; nothing was executed.",
    "dbt source freshness returned no source results. Check source freshness configuration.",
    "No verified source freshness results for this invocation. Check sources.yml freshness config and target.",
    "dbt run-operation completed.",
    "dbt run-operation failed. Check the macro name, arguments, and target.",
    "dbt parse did not report a verifiable invocation ID; nothing was run.",
    "dbt parse did not produce a fresh manifest.json; nothing was run.",
    "Cannot read the fresh manifest.json produced by dbt parse; nothing was run.",
    "The fresh dbt manifest did not match this dbt parse invocation or schema version; nothing was run.",
    "Fresh dbt manifest is missing its nodes map; nothing was run.",
    "Cannot identify the exact selection in this project's fresh dbt manifest; nothing was run.",
}
_COUNT = r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3}){0,3})"
_REASON_COUNT = re.compile(rf"{_COUNT} failures? reported\. Review the test definition and affected data\.")
_MESSAGE_PATTERN = re.compile(
    rf"Processing node {_COUNT} of {_COUNT}\u2026"
    rf"|dbt (?:build|run|test|parse|compile|debug|seed|snapshot|source freshness|run-operation) "
    rf"(?:(?:failed|completed) \u00b7 {_COUNT} (?:node|source) results?\.|returned no (?:node|source) results?\. "
    r"Check the selection\.|failed\. Check the project and target with dbt debug\.)"
)


def _classified(value: str, *, reason: bool = False) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= 256:
        return False
    if reason:
        return value in _REASONS or _REASON_COUNT.fullmatch(value) is not None
    # The final report can join a count summary and several classified diagnostics.
    while value:
        if value in _MESSAGES:
            return True
        match = _MESSAGE_PATTERN.match(value)
        end = match.end() if match else next((len(s) for s in _MESSAGES if value.startswith(s)), 0)
        if end == len(value):
            return True
        if not end or value[end:end + 1] != " ":
            return False
        value = value[end + 1:]
    return False


def _scope(workspace: str, project: str) -> str:
    # Workspace keys may include host/user/database, project roots may contain user names.
    if any(not isinstance(s, str) or not s or len(s) > 32768 for s in (workspace, project)):
        raise ValueError("Invalid dbt run history scope.")
    return hashlib.sha256(json.dumps([workspace, project], separators=(",", ":")).encode("ascii")).hexdigest()


def _path(path: str) -> str:
    if (not isinstance(path, str) or len(path) > 512 or not path.isprintable() or ":" in path
            or not path.lower().endswith((".sql", ".yml", ".yaml", ".py", ".csv"))):
        return ""
    parts = path.replace("\\", "/").split("/")
    if (parts[-1].lower() in {"profiles.yml", "profiles.yaml"}
            or any(not p or p.startswith(".") or ntpath.isreserved(p) for p in parts)):
        return ""
    return "/".join(parts)


def _rel_dir(path: str) -> str:
    """Validate a project-relative artifact or log directory (never absolute, traversal, or secret)."""
    if not isinstance(path, str) or not path or len(path) > 256 or not path.isprintable() or ":" in path:
        return ""
    parts = path.replace("\\", "/").strip("/").split("/")
    if any(
        not p
        or p in {".", ".."}
        or (p.startswith(".") and p != ".datapug-vars")
        or ntpath.isreserved(p)
        for p in parts
    ):
        return ""
    return "/".join(parts)


def _invocation_id(value: str) -> str:
    return value if isinstance(value, str) and _UUID.fullmatch(value) else ""


def _route_digest(value: str) -> str:
    return value if isinstance(value, str) and _HASH.fullmatch(value) else ""


def _node(node: RunNode) -> dict | None:
    if (not isinstance(node.unique_id, str) or len(node.unique_id) > 512 or not _NODE_ID.fullmatch(node.unique_id)
            or node.status not in _NODE_STATES):
        return None
    path = _path(node.path)
    return {"unique_id": node.unique_id, "status": node.status,
            "reason": node.reason if _classified(node.reason, reason=True) else "", "path": path,
            "row": node.row if path and type(node.row) is int and 0 <= node.row <= 2**31 - 1 else None,
            "revision": node.revision if path and isinstance(node.revision, str) and _HASH.fullmatch(node.revision) else "",
            "rows_affected": dbt_row_count(node.rows_affected), "execution_time": dbt_execution_time(node.execution_time)}


def _timestamp(value: object) -> bool:
    # Both bounds exclude infinities and NaN without converting an arbitrary-size integer.
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 253402300800


def _metadata(run_id: str, status: str, started: float, finished: float | None, exit_code: int | None,
              reported_rows: int | None) -> None:
    if (not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or status not in _TERMINAL
            or not _timestamp(started) or finished is None or not _timestamp(finished) or finished < started
            or exit_code is not None and not (type(exit_code) is int and -2**31 <= exit_code < 2**32)
            or reported_rows is not None and not (type(reported_rows) is int and 0 <= reported_rows < 2**127)):
        raise ValueError("Invalid or unfinished dbt run history record.")


def _encode(record: RunRecord) -> dict:
    _metadata(record.id, record.status, record.started, record.finished, record.exit_code, record.reported_rows)
    nodes = []
    for key, node in islice(record.nodes.items(), MAX_NODES):
        if isinstance(node, RunNode) and key == node.unique_id and (entry := _node(node)) is not None:
            nodes.append(entry)
    return {"scope": _scope(record.workspace, record.project), "id": record.id, "started": record.started,
            "finished": record.finished, "status": record.status, "exit_code": record.exit_code,
            "label": record.label if record.label in _LABELS else "dbt run", "file": _path(record.file),
            "target": record.target if isinstance(record.target, str) and _TARGET.fullmatch(record.target) else "",
            "reported_rows": record.reported_rows,
            "invocation_id": _invocation_id(record.invocation_id),
            "artifact_dir": _rel_dir(record.artifact_dir),
            "log_dir": _rel_dir(record.log_dir),
            "route_digest": _route_digest(record.route_digest),
            "messages": [s for s in _bounded_messages(record.messages) if _classified(s)], "nodes": nodes}


def _unpack(entry: dict, workspace: str, project: str) -> RunRecord:
    return RunRecord(entry["id"], workspace, project, entry["label"], entry["target"], entry["started"], entry["status"],
                     entry["finished"], entry["exit_code"], list(entry["messages"]),
                     {n["unique_id"]: RunNode(**n) for n in entry["nodes"]}, entry["file"], entry["reported_rows"],
                     entry["invocation_id"], entry["artifact_dir"], entry["log_dir"], entry["route_digest"])


def _document(value: object) -> dict:
    doc = _record(value, {"version", "runs"}, "dbt run history")
    if (type(doc["version"]) is not int or doc["version"] != 1 or not isinstance(doc["runs"], list)
            or len(doc["runs"]) > MAX_TOTAL_RECORDS):
        raise ValueError("Unsupported dbt run history.")
    counts = Counter()
    identities = set()
    total = 0
    for entry in doc["runs"]:
        if isinstance(entry, dict):
            entry.setdefault("reported_rows", None)  # Older journals did not record metrics.
            entry.setdefault("invocation_id", "")
            entry.setdefault("artifact_dir", "")
            entry.setdefault("log_dir", "")
            entry.setdefault("route_digest", "")
        _record(entry, {"scope", "id", "started", "finished", "status", "exit_code", "label", "file", "target",
                        "reported_rows", "invocation_id", "artifact_dir", "log_dir", "route_digest",
                        "messages", "nodes"}, "historical run")
        scope, nodes, messages = entry["scope"], entry["nodes"], entry["messages"]
        try:
            if (not _HASH.fullmatch(scope) or not isinstance(nodes, list) or len(nodes) > MAX_NODES
                    or not isinstance(messages, list) or len(messages) > MAX_MESSAGES or not all(map(_classified, messages))
                    or entry["label"] not in _LABELS or (entry["target"] != "" and not _TARGET.fullmatch(entry["target"]))
                    or _path(entry["file"]) != entry["file"]
                    or (entry["invocation_id"] != "" and _invocation_id(entry["invocation_id"]) != entry["invocation_id"])
                    or (entry["artifact_dir"] != "" and _rel_dir(entry["artifact_dir"]) != entry["artifact_dir"])
                    or (entry["log_dir"] != "" and _rel_dir(entry["log_dir"]) != entry["log_dir"])
                    or (entry["route_digest"] != "" and _route_digest(entry["route_digest"]) != entry["route_digest"])):
                raise ValueError
            node_ids = set()
            for n in nodes:
                if isinstance(n, dict):
                    n.setdefault("rows_affected", None)
                    n.setdefault("execution_time", None)
                _record(n, {"unique_id", "status", "reason", "path", "row", "revision", "rows_affected", "execution_time"},
                        "historical node")
                if _node(RunNode(**n)) != n or n["unique_id"] in node_ids:
                    raise ValueError
                node_ids.add(n["unique_id"])
            _metadata(entry["id"], entry["status"], entry["started"], entry["finished"], entry["exit_code"], entry["reported_rows"])
            identity = scope, entry["id"]
            counts[scope] += 1
            total += len(nodes)
            if identity in identities or counts[scope] > MAX_RECORDS or total > _MAX_TOTAL_NODES:
                raise ValueError
            identities.add(identity)
        except (ValueError, TypeError, KeyError):
            raise ValueError("Invalid dbt run history.") from None
    return doc


class _Journal(_JSONStore):
    """One operation's snapshot. Merge the single incoming finalized run under the OS lock."""

    _lock_timeout = 5.0

    def __init__(self, data_dir: Path, *, writing: bool = False) -> None:
        super().__init__(data_dir, "dbt-runs", {"version": 1, "runs": []}, _document, sweep=writing)
        if self.error:
            raise ValueError(self.error)

    def _read(self) -> bytes | None:
        if self.path.is_symlink() or self.path.is_junction():
            raise ValueError("Refusing linked dbt run history.")
        try:
            with self.path.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                if size > _MAX_BYTES:
                    raise ValueError("Local dbt run history exceeds its size limit.")
                data = stream.read(size + 1)
        except FileNotFoundError:
            return None
        if len(data) != size:
            raise ValueError("Local dbt run history changed while reading.")
        return data

    def _for_disk(self, document: dict, current: bytes | None) -> dict:
        old = self.document if self._snapshot == current else self._decode(current) if current is not None else {"runs": []}
        incoming, = document["runs"]
        runs = [r for r in old["runs"] if (r["scope"], r["id"]) != (incoming["scope"], incoming["id"])]
        runs.append(incoming)
        runs.sort(key=lambda r: (r["started"], r["id"]), reverse=True)
        counts = Counter()
        retained = []
        node_count = 0
        for r in runs:
            if counts[r["scope"]] == MAX_RECORDS:
                continue
            node_count += len(r["nodes"])
            if len(retained) == MAX_TOTAL_RECORDS or node_count > _MAX_TOTAL_NODES:
                break
            counts[r["scope"]] += 1
            retained.append(r)
        return {"version": 1, "runs": retained}


class RunHistory:
    """Lazy local history. Missing files are empty; unreadable or malformed files raise ValueError untouched."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def load(self, workspace: str, project: str) -> list[RunRecord]:
        scope = _scope(workspace, project)
        records = [_unpack(r, workspace, project) for r in _Journal(self.data_dir).document["runs"] if r["scope"] == scope]
        records.sort(key=lambda r: (r.started, r.id), reverse=True)
        return records

    def save(self, record: RunRecord) -> None:
        document = {"version": 1, "runs": [_encode(record)]}
        _Journal(self.data_dir, writing=True)._save(document)
