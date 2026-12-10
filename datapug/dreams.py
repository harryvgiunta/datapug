"""Local, opt-in review receipts. This store does not read workspace history or dbt artifacts."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from datapug.sql import SqlError, lex_sql
from datapug.storage import _JSONStore

RETENTION_US = 30 * 86400 * 1_000_000
MAX_RECEIPTS = 4096  # Most recent per scope; never imply full workload coverage.
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_FAILURE = {"fail", "error", "runtime error"}
_EXECUTED = _FAILURE | {"pass", "success", "warn"}


def _digest(text: object) -> bool:
    return isinstance(text, str) and _DIGEST.fullmatch(text) is not None


def _mac(key: str, domain: str, *values: str) -> str:
    mac = hmac.new(bytes.fromhex(key), digestmod=hashlib.sha256)
    for value in (domain, *values):
        encoded = value.encode("utf-8")
        mac.update(len(encoded).to_bytes(8, "big"))
        mac.update(encoded)
    return mac.hexdigest()


def _shape(key: str, sql: str, dialect: str) -> str:
    if not sql or len(sql) > 1_000_000 or dialect not in {"postgres", "duckdb", "sqlite"}:
        return ""
    parts = []
    for token in lex_sql(sql, dialect=dialect):
        if token.kind in {"whitespace", "comment"} or token.text == ";":
            continue
        word = token.text.lower() if token.kind == "word" else token.text
        if token.kind in {"string", "dollar_string", "number", "parameter"} or (
                token.kind == "word" and word in {"true", "false", "null"}):
            parts.append("literal")
        else:
            parts.append(token.kind + ":" + word)
    return _mac(key, "statement", dialect, *parts) if parts else ""


@dataclass(frozen=True, slots=True)
class Ticket:
    scope: str
    generation: str
    run_id: str
    started: int


@dataclass(frozen=True, slots=True)
class Receipt:
    subject: str
    invocation: str
    receipt: str
    at: int
    outcome: str
    revision: str = ""
    client_us: int = 0


@dataclass(frozen=True, slots=True)
class Card:
    subject: str
    fingerprint: str
    receipts: tuple[Receipt, ...]
    workload_us: int = 0

    @property
    def statement(self) -> bool:
        return self.receipts[0].outcome == "statement"

    @property
    def total_us(self) -> int:
        return sum(row.client_us for row in self.receipts)

    @property
    def title(self) -> str:
        if not self.statement:
            return f"Test {self.subject[:12]} failed in its last two observed executions"
        return (f"Statement {self.subject[:12]}: {self.total_us / 1000:,.1f} ms "
                f"({self.total_us / self.workload_us:.0%} of captured client time)")

    def reviewed_evidence(self) -> str:
        """Exact provider payload; identifiers, absolute times and scope stay local."""
        if self.statement:
            evidence = {"observation": "recurring native statement shape", "successful_statements": len(self.receipts),
                        "distinct_user_runs": len({r.invocation for r in self.receipts}),
                        "total_client_ms": self.total_us / 1000, "captured_client_ms_all_shapes": self.workload_us / 1000,
                        "scope": "retained successful client statements only; can include previews"}
        else:
            first, last = self.receipts
            evidence = {"observation": "last two observed executions of the same dbt test",
                        "distinct_verified_invocations": 2, "outcomes": [first.outcome, last.outcome],
                        "same_test_revision": first.revision == last.revision}
        return json.dumps(evidence, indent=2)


@dataclass(frozen=True, slots=True)
class View:
    enabled: bool = False
    cards: tuple[Card, ...] = ()
    receipt_count: int = 0
    expires_at: int = 0
    generation: str = field(default="", repr=False)


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Invalid review inbox data")


def _validate(doc: object) -> dict:
    if not isinstance(doc, dict):
        raise ValueError("Invalid review inbox data")
    _require(doc.keys() == {"version", "key", "scopes"} and type(doc["version"]) is int
             and doc["version"] == 1 and isinstance(doc["scopes"], dict))
    _require(_digest(doc["key"]) if doc["scopes"] else doc["key"] == "")
    for key, state in doc["scopes"].items():
        _require(_digest(key) and isinstance(state, dict) and state.keys() == {"generation", "key", "events", "dismissed"})
        _require(_digest(state["generation"]) and _digest(state["key"]) and isinstance(state["dismissed"], dict)
                 and all(_digest(k) and _digest(v) for k, v in state["dismissed"].items()))
        _require(isinstance(state["events"], list) and len(state["events"]) <= MAX_RECEIPTS)
        for row in state["events"]:
            _require(isinstance(row, dict) and row.keys() == Receipt.__dataclass_fields__.keys())
            _require(all(_digest(row[k]) for k in ("subject", "receipt", "invocation")) and type(row["at"]) is int
                     and 0 < row["at"] < 253402214400000000 and type(row["client_us"]) is int and 0 <= row["client_us"] < 2**63)
            status = row["outcome"]
            _require(isinstance(status, str) and ((status == "statement" and row["revision"] == "") or (
                status in _EXECUTED and _digest(row["revision"]) and row["client_us"] == 0)))
    return doc


def _cards(state: dict) -> tuple[Card, ...]:
    groups = defaultdict(list)
    workload = 0
    for item in state["events"]:
        row = Receipt(**item)
        groups[row.subject].append(row)
        workload += row.client_us
    cards = []
    for subject, rows in groups.items():
        if len(rows) < 2:
            continue
        total = 0
        if rows[-1].outcome == "statement":
            total = workload
            # A repeated shape must account for at least 20% of retained client time.
            if (not total or sum(r.client_us for r in rows) * 5 < total
                    or len({r.invocation for r in rows}) < 2):
                continue
        else:
            rows = rows[-2:]
            if not all(r.outcome in _FAILURE for r in rows):
                continue
        fingerprint = _mac(state["key"], "card", str(total), *(r.receipt for r in rows))
        if state["dismissed"].get(subject) != fingerprint:
            cards.append(Card(subject, fingerprint, tuple(rows), total))
    return tuple(sorted(cards, key=lambda c: (c.statement, -c.total_us, -c.receipts[-1].at, c.subject)))


class DreamStore:
    """Operations load fresh, validate, then atomically compare-and-replace an isolated file."""

    def __init__(self, data_dir: Path, *, now: Callable[[], int] = lambda: time.time_ns() // 1000) -> None:
        self.data_dir = data_dir
        self.now = now

    def _load(self) -> _JSONStore:
        store = _JSONStore(self.data_dir, "dreams", {"version": 1, "key": "", "scopes": {}}, _validate)
        if store.error:
            raise ValueError("Review inbox is unreadable. The original file has not been changed.")
        expired = False
        cutoff = self.now() - RETENTION_US
        for state in store.document["scopes"].values():
            events = state["events"]
            if events and events[0]["at"] <= cutoff:
                state["events"] = [r for r in events if r["at"] > cutoff]
                remaining = {r["subject"] for r in state["events"]}
                state["dismissed"] = {k: v for k, v in state["dismissed"].items() if k in remaining}
                expired = True
        if expired:
            store._save(store.document)
        return store

    @staticmethod
    def _scope(doc: dict, identity: tuple[str, ...]) -> str:
        return _mac(doc["key"], "workspace/project/target", *identity) if doc["key"] and identity else ""

    def enable(self, identity: tuple[str, ...]) -> None:
        if not identity:
            raise ValueError("No resolved target for this workspace.")
        store = self._load()
        doc = store.document
        if not doc["key"]:
            doc["key"] = secrets.token_hex(32)
        scope = self._scope(doc, identity)
        if scope not in doc["scopes"]:
            doc["scopes"][scope] = {"generation": secrets.token_hex(32), "key": secrets.token_hex(32),
                                    "events": [], "dismissed": {}}
            store._save(doc)

    def disable(self, identity: tuple[str, ...]) -> None:
        store = self._load()
        doc = store.document
        if doc["scopes"].pop(self._scope(doc, identity), None) is not None:
            if not doc["scopes"]:
                doc["key"] = ""
            store._save(doc)

    def forget_all(self, identity: tuple[str, ...], generation: str) -> None:
        store = self._load()
        state = store.document["scopes"].get(self._scope(store.document, identity))
        if not state or state["generation"] != generation:
            raise ValueError("Consent changed. Review the current inbox first.")
        state.update(generation=secrets.token_hex(32), key=secrets.token_hex(32), events=[], dismissed={})
        store._save(store.document)

    def capture(self, identity: tuple[str, ...]) -> Ticket | None:
        doc = self._load().document
        scope = self._scope(doc, identity)
        if state := doc["scopes"].get(scope):
            return Ticket(scope, state["generation"], secrets.token_hex(16), self.now())
        return None

    def view(self, identity: tuple[str, ...]) -> View:
        doc = self._load().document
        state = doc["scopes"].get(self._scope(doc, identity))
        if not state:
            return View()
        events = state["events"]
        return View(True, _cards(state), len(events), events[0]["at"] + RETENTION_US if events else 0, state["generation"])

    def _append(self, ticket: Ticket | None, collect: Callable[[str], Iterable[Receipt]]) -> None:
        if ticket is None or ticket.started <= self.now() - RETENTION_US:
            return
        store = self._load()
        state = store.document["scopes"].get(ticket.scope)
        if not state or ticket.generation != state["generation"]:
            return
        events = state["events"]
        seen = {r["receipt"] for r in events}
        before = len(events)
        for row in collect(state["key"]):
            if row.receipt not in seen:
                seen.add(row.receipt)
                events.append(asdict(row))
        if len(events) != before:
            events.sort(key=lambda r: (r["at"], r["receipt"]))
            del events[:-MAX_RECEIPTS]
            subjects = {r["subject"] for r in events}
            state["dismissed"] = {k: v for k, v in state["dismissed"].items() if k in subjects}
            store._save(store.document)

    def native(self, ticket: Ticket | None, statements: Iterable[tuple[str, str, float]]) -> None:
        """Only successful, actually executed native statements, never entire RunOutcome objects."""
        if ticket is None:
            return

        def collect(key):
            invocation = _mac(key, "native run", ticket.run_id)
            for index, (sql, dialect, ms) in enumerate(statements):
                if not math.isfinite(ms) or not 0 <= ms < 2**53:
                    continue
                try:
                    subject = _shape(key, sql, dialect)
                except (SqlError, UnicodeError):
                    continue
                if subject:
                    yield Receipt(subject, invocation, _mac(key, "native receipt", invocation, str(index)), ticket.started,
                                  "statement", client_us=round(ms * 1000))
        self._append(ticket, collect)

    def tests(self, ticket: Ticket | None, invocation_id: str, rows: Iterable[tuple[str, str, str]]) -> None:
        """The invocation and test revisions must come from the verified run-result boundary."""
        if ticket is None or not invocation_id:
            return

        def collect(key):
            invocation = _mac(key, "dbt invocation", invocation_id)
            for uid, status, revision in rows:
                if not revision or not uid.startswith(("test.", "unit_test.")) or status not in _EXECUTED:
                    continue
                subject = _mac(key, "test", uid)
                yield Receipt(subject, invocation, _mac(key, "test receipt", invocation, subject), ticket.started,
                              status, revision=_mac(key, "revision", revision))
        self._append(ticket, collect)

    def review(self, identity: tuple[str, ...], card: Card, *, forget: bool) -> None:
        store = self._load()
        state = store.document["scopes"].get(self._scope(store.document, identity))
        if not state or card not in _cards(state):
            raise ValueError("Evidence changed. Review the current card first.")
        if forget:
            state["events"] = [r for r in state["events"] if r["subject"] != card.subject]
            state["dismissed"].pop(card.subject, None)
            state["generation"] = secrets.token_hex(32)  # A late publication cannot undo Forget.
        else:
            state["dismissed"][card.subject] = card.fingerprint
        store._save(store.document)
