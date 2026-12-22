"""Standalone fixtures for datapug-dbt extension tests (no dependency on core tests/)."""
from __future__ import annotations

import pytest
from keyring.errors import PasswordDeleteError


class _MemoryKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        try:
            del self.values[service, username]
        except KeyError:
            raise PasswordDeleteError("missing test credential") from None


@pytest.fixture(autouse=True)
def _isolated_datapug_state(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAPUG_DATA_DIR", str(tmp_path / "datapug-state"))


@pytest.fixture(autouse=True)
def _isolated_keyring(monkeypatch):
    from datapug import credentials

    backend = _MemoryKeyring()
    monkeypatch.setattr(credentials, "_secure_backend", lambda: backend)
    return backend
