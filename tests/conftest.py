"""Isolated local state, native vault boundary, and generated Parquet test data."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from zlib import crc32

import pytest
from keyring.errors import PasswordDeleteError


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    # Static fixture dependencies include fixtures requested transitively. Mixed-backend
    # parameterizations mark just their PostgreSQL parameter at the declaration.
    for item in items:
        if "postgres_source" in item.fixturenames or "postgres_routine_source" in item.fixturenames:
            item.add_marker(pytest.mark.postgres)

    shard = os.environ.get("DATAPUG_TEST_SHARD")
    if shard is not None:
        try:
            worker, total = map(int, shard.split("/"))
            if not 1 <= worker <= total:
                raise ValueError
        except ValueError:
            raise pytest.UsageError("DATAPUG_TEST_SHARD requires worker/total, with 1 <= worker <= total") from None
        selected, deselected = [], []
        for item in items:
            bucket = crc32(item.nodeid.encode()) % total + 1
            (selected if bucket == worker else deselected).append(item)
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected


class MemoryKeyring:
    def __init__(self):
        self.values = {}

    def get_password(self, service, username):
        return self.values.get((service, username))

    def set_password(self, service, username, password):
        self.values[service, username] = password

    def delete_password(self, service, username):
        try:
            del self.values[service, username]
        except KeyError:
            raise PasswordDeleteError("missing test credential") from None


@pytest.fixture(autouse=True)
def _isolated_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAPUG_DATA_DIR", str(tmp_path / "datapug-state"))


@pytest.fixture(autouse=True)
def credential_backend(monkeypatch):
    from datapug import credentials

    backend = MemoryKeyring()
    monkeypatch.setattr(credentials, "_secure_backend", lambda: backend)
    return backend


@pytest.fixture(scope="session")
def pagila_release():
    """Fetch once for integration tests, or use the same release ZIP offline."""
    from datapug_dbt.pagila_project import download_release

    path = os.environ.get("DATAPUG_TEST_PAGILA_ARCHIVE")
    return Path(path).read_bytes() if path else download_release()


@pytest.fixture
def pagila_starter(pagila_release, monkeypatch):
    from datapug_dbt import pagila_project

    monkeypatch.setattr(pagila_project, "download_release", lambda: pagila_release)


@pytest.fixture
def parquet_source(tmp_path):
    import duckdb
    from datapug.engine import add_parquet_source, close_source

    path = tmp_path / "records.parquet"
    connection = duckdb.connect()
    try:
        connection.execute(
            "COPY (SELECT * FROM (VALUES (1::BIGINT, 'alpha'), (2, 'beta'), (3, NULL)) AS t(id, label)) "
            "TO ? (FORMAT PARQUET)", [str(path)],
        )
    finally:
        connection.close()
    source = add_parquet_source(str(path))
    try:
        yield source
    finally:
        close_source(source)


@pytest.fixture
def sources(parquet_source):
    return {parquet_source.id: parquet_source}


@pytest.fixture
def d1_harness(monkeypatch):
    from datapug.engine import d1api
    from tests.d1_support import D1Harness

    harness = D1Harness()
    monkeypatch.setattr(d1api, "create_client", harness.client)
    try:
        yield harness
    finally:
        harness.close()


@pytest.fixture
def d1_source(d1_harness):
    from datapug.engine import add_d1_source, close_source
    from tests.d1_support import ACCOUNT_ID, DATABASE_ID, API_TOKEN

    source = add_d1_source("test-d1", account_id=ACCOUNT_ID, database=DATABASE_ID, api_token=API_TOKEN)
    try:
        yield source
    finally:
        close_source(source)


@pytest.fixture
def repo(tmp_path):
    exe = shutil.which("git")
    if exe is None:
        pytest.skip("Git is not installed")
    root = tmp_path / "repo"
    root.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")

    def git(*args, cwd=root):
        return subprocess.run([exe, "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false",
                               "-c", "core.fsmonitor=false",
                               "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                              cwd=cwd, env=env, capture_output=True, timeout=5, check=True).stdout

    git("init", "-q", "-b", "trunk")
    git("config", "core.autocrlf", "false")
    return root, git
