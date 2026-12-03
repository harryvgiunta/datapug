"""Durable workspace identities, built only from public connection settings."""
from __future__ import annotations

import json
import re
from uuid import UUID


POSTGRES_FIELDS = ("host", "port", "database", "user", "schema", "sslmode")
_D1_TARGET = re.compile(r"d1:([0-9a-f]{32}):([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
_COPY_PREFIX = re.compile(r"workspace:([0-9a-f]{32}):")


def workspace_key(target: str, workspace_id: str = "") -> str:
    # Ordinary connections retain their original keys. A copy has its own scope,
    # even for the exact same target, without losing the public reconnect details.
    return f"workspace:{workspace_id}:{target}" if workspace_id else target


def split_workspace_key(key: str) -> tuple[str, str]:
    match = _COPY_PREFIX.match(key)
    return (key[match.end():], match[1]) if match else (key, "")


def profile_key(profile: dict) -> str:
    if "workspace_key" in profile:
        return profile["workspace_key"]  # An edit may move the target, never its workspace.
    if "account_id" in profile:
        target = f"d1:{profile['account_id'].lower()}:{UUID(profile['database'])}"
    else:
        values = [str(profile[field]) for field in POSTGRES_FIELDS]
        target = "saved-postgres:" + json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return workspace_key(target, profile.get("workspace_id", ""))


def is_d1_key(key: str) -> bool:
    target, _ = split_workspace_key(key)
    return _D1_TARGET.fullmatch(target) is not None


def connection_template(key: str, kind: str, display: str, path: str = "") -> dict | None:
    """Recover editable, non-secret fields without opening a file, driver or vault."""
    target, _ = split_workspace_key(key)
    if kind == "parquet" and path:
        fields = {"path": path}
    elif kind == "d1-live" and (match := _D1_TARGET.fullmatch(target)):
        fields = {"account_id": match[1], "database": match[2]}
    elif kind == "postgres-live" and target.startswith("saved-postgres:"):
        try:
            values = json.loads(target.removeprefix("saved-postgres:"))
        except ValueError:
            return None
        if not isinstance(values, list) or len(values) != len(POSTGRES_FIELDS) or not all(isinstance(v, str) for v in values):
            return None
        fields = dict(zip(POSTGRES_FIELDS, values))
    else:
        return None
    return {"kind": kind, "display": display, **fields}
