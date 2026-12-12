"""Bounded, redacted, in-memory AI diagnostics; never part of model context."""
from __future__ import annotations

import json
from collections import deque
from collections.abc import Iterable
from datetime import datetime, timezone
from urllib.parse import quote

MAX_LOG_CHARS = 2_097_152
MAX_ENTRY_CHARS = 262_144
MAX_LOG_ENTRIES = 2_000


def secret_forms(secrets: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({variant for secret in secrets if secret for variant in (
        secret, json.dumps(secret, ensure_ascii=False)[1:-1],
        json.dumps(secret, ensure_ascii=True)[1:-1], quote(secret, safe=""),
    )}, key=len, reverse=True))


class AIDiagnostics:
    def __init__(self) -> None:
        self._entries: deque[str] = deque()
        self._size = 0
        self._omitted = 0
        self._secrets: tuple[str, ...] = ()

    def protect(self, secrets: list[str]) -> None:
        self._secrets = tuple(sorted(set(self._secrets).union(secret_forms(secrets)), key=len, reverse=True))

    def record(self, stage: str, detail: str) -> None:
        # Removing controls can join credential fragments. Redact both representations.
        for secret in self._secrets:
            detail = detail.replace(secret, "[REDACTED]")
        clean = "".join(ch for ch in detail if ch in "\n\t" or ch.isprintable())
        if clean != detail:
            for secret in self._secrets:
                clean = clean.replace(secret, "[REDACTED]")
        detail = clean
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        entry = f"[{stamp}] {stage}\n{detail}\n\n"
        if len(entry) > MAX_ENTRY_CHARS:
            marker = "\n[Entry truncated]\n\n"
            entry = entry[:MAX_ENTRY_CHARS - len(marker)] + marker
        self._entries.append(entry)
        self._size += len(entry)
        while self._size > MAX_LOG_CHARS or len(self._entries) > MAX_LOG_ENTRIES:
            self._size -= len(self._entries.popleft())
            self._omitted += 1

    @property
    def text(self) -> str:
        prefix = f"[{self._omitted} older log entries omitted]\n\n" if self._omitted else ""
        return prefix + "".join(self._entries)

    def clear(self) -> None:
        self._entries.clear()
        self._size = self._omitted = 0
        self._secrets = ()
