"""Deterministic native SQL persistence and OS-vault boundary tests."""
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
from uuid import uuid4

import pytest

from datapug import credentials, storage
from datapug.ai.client import AIConfig
from datapug.credentials import CredentialError, CredentialVault
from datapug.storage import MemoryStore, SettingsStore, WorkspaceStore


# Old app identities are negative controls, never aliases for this package.
FOREIGN_NAMESPACES = ("d8r", "pgtui")


def profile(password="postgres-secret", **changes):
    return {
        "host": "localhost", "port": "5432", "database": "app", "user": "reader",
        "password": password, "schema": "public", "sslmode": "prefer", "display": "Local",
        **changes,
    }


def functions():
    return {"postgres:local": [{
        "name": "by_id", "params": ["id"], "body": "SELECT * FROM public.items WHERE id = @id",
        "description": "Native SQL, preserved without execution",
    }]}


def locked_backend(monkeypatch):
    def unavailable():
        raise CredentialError("Secure system keyring unavailable or locked.")
    monkeypatch.setattr(credentials, "_secure_backend", unavailable)


@pytest.mark.parametrize("foreign", FOREIGN_NAMESPACES)
def test_data_directory_is_independent(tmp_path, monkeypatch, foreign):
    monkeypatch.delenv("DATAPUG_DATA_DIR", raising=False)
    monkeypatch.setenv(f"{foreign.upper()}_DATA_DIR", str(tmp_path / "original"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert storage.data_directory() == tmp_path / ".datapug"
    assert MemoryStore().path.parent == tmp_path / ".datapug"
    assert not (tmp_path / ".datapug").exists()
    monkeypatch.setenv("DATAPUG_DATA_DIR", str(tmp_path / "isolated"))
    assert storage.data_directory() == tmp_path / "isolated"


@pytest.mark.parametrize("foreign", FOREIGN_NAMESPACES)
def test_vault_namespace_never_reads_original_entries(tmp_path, credential_backend, foreign):
    reference = "a" * 32
    canonical = os.path.normcase(str(tmp_path.resolve()))
    digest = hashlib.sha256(os.fsencode(canonical)).hexdigest()
    original = (f"{foreign}:{digest}:{reference}", "credential")
    credential_backend.values[original] = "original-secret"
    vault = CredentialVault(tmp_path)
    assert vault.get(reference) is None
    saved = vault.put("fork-secret")
    assert (f"datapug:{digest}:{saved}", "credential") in credential_backend.values
    vault.delete(saved)
    assert credential_backend.values == {original: "original-secret"}


def test_postgres_functions_and_password_roundtrip(tmp_path, credential_backend):
    store = MemoryStore(tmp_path)
    store.save(functions(), [profile()])
    disk = json.loads(store.path.read_text(encoding="utf-8"))
    assert disk["version"] == 2
    assert "password" not in disk["postgres_profiles"][0]
    assert "postgres-secret" not in store.path.read_text(encoding="utf-8")
    reference = disk["postgres_profiles"][0]["credential_ref"]
    assert CredentialVault(tmp_path).get(reference) == "postgres-secret"
    loaded = MemoryStore(tmp_path)
    assert not loaded.error
    assert loaded.document["functions"] == functions()
    assert loaded.document["postgres_profiles"] == [profile()]
    loaded.save({})
    assert loaded.document["postgres_profiles"] == [profile()]
    assert len(credential_backend.values) == 1
    loaded.save({}, [])
    assert not credential_backend.values


@pytest.mark.parametrize("changes", [
    {"port": "0"}, {"port": "65536"}, {"port": "１２"}, {"sslmode": "unsafe"},
    {"database": ""}, {"backend": "sqlite"},
])
def test_postgres_profile_validation(changes):
    with pytest.raises(ValueError):
        MemoryStore.validate_profile(profile(**changes))


def test_validation_precedes_any_vault_write(tmp_path, credential_backend):
    store = MemoryStore(tmp_path)
    with pytest.raises(ValueError, match="duplicate PostgreSQL"):
        store.save(functions(), [profile(), profile()])
    assert not store.path.exists()
    assert not credential_backend.values


def test_passwordless_profiles_work_without_keyring(tmp_path, monkeypatch):
    locked_backend(monkeypatch)
    store = MemoryStore(tmp_path)
    store.save(functions(), [profile("")])
    assert json.loads(store.path.read_text())["postgres_profiles"][0]["credential_ref"] is None
    loaded = MemoryStore(tmp_path)
    assert not loaded.credential_warning
    assert loaded.document["postgres_profiles"] == [profile("")]


def test_locked_keyring_preserves_profiles_and_references(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path)
    store.save({}, [profile()])
    reference = json.loads(store.path.read_text())["postgres_profiles"][0]["credential_ref"]
    locked_backend(monkeypatch)
    loaded = MemoryStore(tmp_path)
    missing = loaded.document["postgres_profiles"][0]
    assert missing["credentials_missing"] is True
    assert missing["password"] == ""
    assert loaded.credential_warning
    loaded.save(functions())
    assert json.loads(store.path.read_text())["postgres_profiles"][0]["credential_ref"] == reference
    with pytest.raises(CredentialError, match="Re-enter"):
        loaded.save({}, [{**missing, "host": "elsewhere"}])
    with pytest.raises(CredentialError):
        loaded.save({}, [profile("new-secret")])
    assert json.loads(store.path.read_text())["postgres_profiles"][0]["credential_ref"] == reference


def test_stale_writer_rolls_back_new_credential(tmp_path, credential_backend):
    first, stale = MemoryStore(tmp_path), MemoryStore(tmp_path)
    first.save(functions(), [profile()])
    original = first.path.read_bytes()
    entries = dict(credential_backend.values)
    with pytest.raises(ValueError, match="changed outside"):
        stale.save({}, [profile("stale-secret")])
    assert first.path.read_bytes() == original
    assert credential_backend.values == entries
    assert stale.document["postgres_profiles"] == []


def test_failed_replace_preserves_old_file_and_secret(tmp_path, monkeypatch, credential_backend):
    store = MemoryStore(tmp_path)
    store.save(functions(), [profile()])
    original = store.path.read_bytes()
    entries = dict(credential_backend.values)

    def fail_replace(*args):
        raise OSError("driver-secret must not be exposed")

    with monkeypatch.context() as patch:
        patch.setattr(storage.os, "replace", fail_replace)
        with pytest.raises(ValueError, match="Nothing was changed") as caught:
            store.save({}, [profile("replacement-secret")])
    assert "driver-secret" not in str(caught.value)
    assert store.path.read_bytes() == original
    assert store.document["functions"] == functions()
    assert credential_backend.values == entries
    assert not list(tmp_path.glob(".memory-*.tmp"))
    reopened = MemoryStore(tmp_path)
    reopened.save({}, [profile()])
    assert reopened.document["functions"] == {}


@pytest.mark.parametrize("contents", [
    b'{"version":2,"version":2}',
    b'{"version":2,"functions":{},"postgres_profiles":[],"backend_profiles":[]}',
    b'{"version":1,"functions":{},"postgres_profiles":[]}',
    b'{"version":2,"functions":{},"postgres_profiles":NaN}',
    b'not-json-secret',
])
def test_corrupt_and_legacy_memory_are_not_migrated(tmp_path, contents, credential_backend):
    path = tmp_path / "memory.json"
    path.write_bytes(contents)
    store = MemoryStore(tmp_path)
    assert store.error
    assert "not-json-secret" not in store.error
    with pytest.raises(ValueError):
        store.save({}, [])
    assert path.read_bytes() == contents
    assert not credential_backend.values


def _own_lock_until_exit(directory, pipe):
    store = MemoryStore(directory)
    with store._writer_lock():
        pipe.send("owned")
        pipe.recv()
        os._exit(0)  # Deliberately bypass finally: the OS must release the lock.


def test_aged_lock_cannot_be_stolen_and_process_exit_releases_ownership(tmp_path):
    lock = tmp_path / "memory.lock"
    lock.touch()
    os.utime(lock, (1, 1))
    identity = lock.stat()
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    owner = ctx.Process(target=_own_lock_until_exit, args=(tmp_path, child))
    owner.start()
    child.close()
    try:
        assert parent.poll(15) and parent.recv() == "owned"
        contender = MemoryStore(tmp_path)
        with pytest.raises(ValueError, match="busy"):
            contender.save({}, [])
        assert not contender.path.exists()
        parent.send("exit")
        owner.join(10)
        assert owner.exitcode == 0
        contender.save({}, [])
        assert contender.path.is_file()
        assert os.path.samestat(identity, lock.stat())
    finally:
        parent.close()
        if owner.is_alive():
            owner.terminate()
        owner.join(10)
        owner.close()


def test_optional_authored_dbt_view_preserves_exact_text_and_rejects_nontext(tmp_path):
    store = WorkspaceStore(tmp_path)
    document = workspace(store)
    views = {"project_dir": str(tmp_path), "jinja": "{{ value }}\n", "sql": "42\n", "authored": "42\r\n"}
    document["pages"][0]["dbt_views"] = views
    store.save(document)
    assert WorkspaceStore(tmp_path).document["pages"][0]["dbt_views"] == views
    saved = store.path.read_bytes()
    views["authored"] = None
    with pytest.raises(ValueError, match="authored"):
        store.save(document)
    assert store.path.read_bytes() == saved


def test_only_stale_temporary_files_are_swept(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.time, "time", lambda: 10_000.0)
    old, fresh = tmp_path / ".memory-old.tmp", tmp_path / ".memory-fresh.tmp"
    old.write_text("old")
    fresh.write_text("fresh")
    os.utime(old, (9_000, 9_000))
    os.utime(fresh, (10_000, 10_000))
    MemoryStore(tmp_path)
    assert not old.exists()
    assert fresh.exists()


def ai_settings(store, api_key="ai-secret", headers="X-Token: header-secret"):
    document = deepcopy(store.document)
    config = asdict(AIConfig(base_url="https://api.example.test/v1", model="test-model", api_key=api_key, headers=headers))
    if document["ai_providers"]:
        document["ai_providers"][0]["config"] = config
    else:
        identity = str(uuid4())
        document["ai_providers"] = [{"id": identity, "name": "Default", "config": config, "remember": True}]
        document["ai_active_provider"] = identity
    return document


def test_settings_have_no_cross_dialect_preferences(tmp_path):
    store = SettingsStore(tmp_path)
    assert store.document["source"] == "postgres"
    assert "dialect" not in store.document
    assert "source_dialects" not in store.document
    for key, value in (("dialect", "duckdb"), ("source_dialects", {})):
        with pytest.raises(ValueError, match="invalid settings fields"):
            store.save({**store.document, key: value})
    store.save(store.document)
    assert SettingsStore(tmp_path).document == store.document


def test_auto_complete_settings_default_and_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    original = b'{"version":3,"ai_providers":[]}'
    path.write_bytes(original)
    store = SettingsStore(tmp_path)
    keys = ("completion_auto_from", "completion_auto_cte_from", "completion_qualify_columns")
    assert all(store.document[key] is True for key in keys)
    assert path.read_bytes() == original
    store.save({**store.document, **dict.fromkeys(keys, False)})
    loaded = SettingsStore(tmp_path)
    assert all(loaded.document[key] is False for key in keys)
    saved = path.read_bytes()
    for key in keys:
        with pytest.raises(ValueError, match=key):
            loaded.save({**loaded.document, key: "yes"})
        assert path.read_bytes() == saved


def test_post_hooks_restore_order_without_rewriting_legacy_settings(tmp_path):
    from datapug.tui.session import Session

    path = tmp_path / "settings.json"
    original = b'{"version":3,"ai_providers":[],"ai_test_queries":true}'
    path.write_bytes(original)
    session = Session(data_dir=tmp_path)
    assert session.ai_post_hooks == () and path.read_bytes() == original
    hooks = ["test", "list", "compile"]
    session.update_settings(ai_post_hooks=hooks)
    hooks.reverse()
    saved = path.read_bytes()
    assert json.loads(saved)["ai_post_hooks"] == ["test", "list", "compile"]
    assert session.ai_post_hooks == Session(data_dir=tmp_path).ai_post_hooks == ("test", "list", "compile")
    for invalid in (None, False, "list", {"test"}, {"compile": True}, ["run", "run"], ["build --full-refresh"],
                    ["run; echo hello"], ["seed"], ["COMPILE"], [1], [["run"]]):
        with pytest.raises(ValueError, match="ai_post_hooks"):
            session.update_settings(ai_post_hooks=invalid)
        assert path.read_bytes() == saved and session.ai_post_hooks == ("test", "list", "compile")
    session.update_settings(ai_post_hooks=())
    assert Session(data_dir=tmp_path).ai_post_hooks == ()


def test_formatting_profiles_accept_older_settings_and_reject_invalid_or_stale_saves(tmp_path):
    path = tmp_path / "settings.json"
    before = b'{"version":3,"ai_providers":[],"default_rows":23}'
    path.write_bytes(before)
    store, stale = SettingsStore(tmp_path), SettingsStore(tmp_path)
    assert store.document["formatting"] == {} and path.read_bytes() == before
    for invalid in ({"sqlite": {"indent_size": True}}, {"postgres": {"keyword_case": "title"}},
                    {"postgres": {"normalize_spacing": "false"}}, {"duckdb": {"operator_spacing": "align"}},
                    {"duckdb": {"missing": "value"}}, {"mysql": {}}):
        with pytest.raises(ValueError):
            store.save({**store.document, "formatting": invalid})
        assert path.read_bytes() == before

    overrides = {"postgres": {"keyword_case": "upper", "normalize_spacing": False, "comma_spacing": "preserve"},
                 "duckdb": {"use_tabs": True}}
    store.save({**store.document, "formatting": overrides})
    with pytest.raises(ValueError, match="changed outside"):
        stale.save({**stale.document, "formatting": {"sqlite": {"alias_case": "lower"}}})
    assert stale.document["formatting"] == {}
    loaded = SettingsStore(tmp_path)
    assert loaded.document["formatting"] == overrides and loaded.document["default_rows"] == 23
    loaded.save({**loaded.document, "formatting": {**overrides, "postgres": {"keyword_case": "preserve"}}})
    assert SettingsStore(tmp_path).document["formatting"] == {"duckdb": {"use_tabs": True}}


def test_existing_provider_without_output_tokens_loads_as_auto_without_rewriting(tmp_path, credential_backend):
    store = SettingsStore(tmp_path)
    store.save(ai_settings(store))
    document = json.loads(store.path.read_bytes())
    del document["ai_providers"][0]["config"]["max_output_tokens"]
    original = json.dumps(document).encode()
    store.path.write_bytes(original)
    vault = dict(credential_backend.values)

    restored = SettingsStore(tmp_path)
    config = restored.document["ai_providers"][0]["config"]
    assert config["max_output_tokens"] is None
    assert (config["api_key"], config["headers"]) == ("ai-secret", "X-Token: header-secret")
    assert restored.path.read_bytes() == original and credential_backend.values == vault


def test_ai_secret_roundtrip_locked_preferences_and_forgetting(tmp_path, monkeypatch, credential_backend):
    store = SettingsStore(tmp_path)
    store.save(ai_settings(store))
    assert "ai-secret" not in store.path.read_text()
    assert "header-secret" not in store.path.read_text()
    loaded = SettingsStore(tmp_path)
    assert loaded.document["ai_providers"][0]["config"]["api_key"] == "ai-secret"
    assert loaded.document["ai_providers"][0]["config"]["headers"] == "X-Token: header-secret"
    config = json.loads(store.path.read_text())["ai_providers"][0]["config"]
    with monkeypatch.context() as locked:
        locked_backend(locked)
        loaded = SettingsStore(tmp_path)
        assert loaded.ai_credentials_missing
        assert loaded.document["ai_providers"][0]["config"]["api_key"] == ""
        assert loaded.document["ai_providers"][0]["config"]["headers"] == ""
        loaded.save({**loaded.document, "default_rows": 75})
        assert json.loads(store.path.read_text())["ai_providers"][0]["config"] == config
    loaded = SettingsStore(tmp_path)
    loaded.save(ai_settings(loaded, "", ""))
    assert not loaded.ai_credentials_missing
    assert not credential_backend.values
    saved = json.loads(store.path.read_text())["ai_providers"][0]["config"]
    assert saved["api_key_ref"] is None
    assert saved["headers_ref"] is None


def test_plaintext_settings_rejected_without_migration(tmp_path, credential_backend):
    store = SettingsStore(tmp_path)
    original = json.dumps(ai_settings(store)).encode()
    store.path.write_bytes(original)
    loaded = SettingsStore(tmp_path)
    assert loaded.error
    assert loaded.document["ai_providers"] == []
    assert loaded.path.read_bytes() == original
    assert not credential_backend.values


def workspace(store):
    document = deepcopy(store.document)
    document.update(document="SELECT * FROM data", document_id="page1", source="parquet:local", dialect="duckdb")
    document["sources"] = {"parquet:local": {
        "id": "local", "display": "Local Parquet", "kind": "parquet", "path": "/local/data.parquet",
    }}
    document["pages"] = [{
        "id": "page1", "title": "Data", "description": "Native SQL", "document": "SELECT * FROM data",
        "cursor": [0, 4], "source": "parquet:local", "dialect": "duckdb",
    }]
    document["history"] = [{
        "at": "2026-11-12T12:00:00", "source": "local", "dialect": "duckdb", "rows": 3,
        "ms": 1.25, "doc": "SELECT * FROM data", "target": "parquet:local",
    }]
    document["chats"] = {"chat1": {
        "messages": [{"role": "user", "content": "Show data"}, {"role": "assistant", "content": "SELECT * FROM data"}],
        "transcript": "SQL discussion", "input": "", "turns": 1, "visible": True,
        "target_key": "parquet:local", "title": "Data", "status": "idle", "status_text": "",
        "unread": False, "selected": True,
    }}
    return document


def test_native_pages_history_and_chats_roundtrip(tmp_path):
    store = WorkspaceStore(tmp_path)
    document = workspace(store)
    store.save(document)
    assert WorkspaceStore(tmp_path).document == document


@pytest.mark.parametrize("bad", [None, "page1", [""], ["  "], [1], [["page1"]], ["page1", "page1"]])
def test_invalid_open_page_bookmarks_leave_durable_selection_alone(tmp_path, bad):
    store = WorkspaceStore(tmp_path)
    doc = workspace(store)
    state = {"document_id": "page1", "function_draft": None, "active_view": "workspace", "open_pages": ["page1"]}
    doc["source_workspaces"] = {doc["source"]: state}
    store.save(doc)
    state["open_pages"] = bad
    with pytest.raises(ValueError, match="open pages"):
        store.save(doc)
    assert WorkspaceStore(tmp_path).document["source_workspaces"][doc["source"]]["open_pages"] == ["page1"]


@pytest.mark.parametrize("location", ["workspace", "page", "history"])
def test_non_native_dialect_metadata_rejected(tmp_path, location):
    store = WorkspaceStore(tmp_path)
    document = workspace(store)
    target = document if location == "workspace" else document["pages" if location == "page" else "history"][0]
    target["dialect"] = "mysql"
    with pytest.raises(ValueError, match="dialect"):
        store.save(document)
    assert not store.path.exists()


def test_incomplete_chat_exchange_never_persists(tmp_path):
    store = WorkspaceStore(tmp_path)
    document = workspace(store)
    document["chats"]["chat1"]["messages"].pop()
    with pytest.raises(ValueError, match="incomplete saved conversation"):
        store.save(document)
    assert not store.path.exists()


def test_locked_vault_rejects_new_remembered_secret_without_file(tmp_path, monkeypatch):
    locked_backend(monkeypatch)
    store = MemoryStore(tmp_path)
    with pytest.raises(CredentialError):
        store.save({}, [profile()])
    assert not store.path.exists()
    assert store.document["postgres_profiles"] == []


def test_rotating_password_retires_only_previous_reference(tmp_path, credential_backend):
    store = MemoryStore(tmp_path)
    store.save({}, [profile()])
    old = json.loads(store.path.read_text())["postgres_profiles"][0]["credential_ref"]
    unrelated = CredentialVault(tmp_path / "another-directory").put("unrelated-secret")
    store.save(functions(), [profile("replacement-secret")])
    new = json.loads(store.path.read_text())["postgres_profiles"][0]["credential_ref"]
    vault = CredentialVault(tmp_path)
    assert old != new
    assert vault.get(old) is None
    assert vault.get(new) == "replacement-secret"
    assert CredentialVault(tmp_path / "another-directory").get(unrelated) == "unrelated-secret"
    assert len(credential_backend.values) == 2


def test_vault_cleanup_failure_does_not_undo_committed_metadata(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path)
    store.save({}, [profile()])

    def denied(self, reference):
        raise CredentialError("Denied deletion")

    monkeypatch.setattr(CredentialVault, "delete", denied)
    store.save(functions(), [])
    assert store.document["postgres_profiles"] == []
    assert json.loads(store.path.read_text())["postgres_profiles"] == []
    assert "unused credential could not be removed" in store.credential_warning


def test_complete_tool_exchange_roundtrips_without_execution(tmp_path):
    store = WorkspaceStore(tmp_path)
    document = workspace(store)
    document["chats"]["chat1"]["messages"] = [
        {"role": "user", "content": "Check SQL"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call1", "type": "function",
            "function": {"name": "validate_sql", "arguments": '{"sql":"SELECT 1"}'},
        }]},
        {"role": "tool", "tool_call_id": "call1", "content": "Lexically valid"},
        {"role": "assistant", "content": "Ready"},
    ]
    store.save(document)
    assert WorkspaceStore(tmp_path).document == document


@pytest.mark.parametrize("configured", [False, True])
def test_legacy_settings_migrate_in_memory_without_rewriting(tmp_path, credential_backend, configured):
    config = asdict(AIConfig(max_attempts=2, sample_rows=7))
    config.pop("headers")
    config.pop("api_key")
    for field in ("thinking_level", "reasoning_effort", "request_usage"):
        config.pop(field)
    reference = None
    if configured:
        config.update(base_url="https://legacy.example.test/v1", model="legacy-model")
        reference = CredentialVault(tmp_path).put("legacy-key")
    config["api_key_ref"] = reference
    legacy = {"version": 2, "ai": config, "ai_remember_key": True, "default_rows": 87}
    path = tmp_path / "settings.json"
    original = json.dumps(legacy).encode()
    path.write_bytes(original)
    loaded = SettingsStore(tmp_path)
    assert not loaded.error
    assert path.read_bytes() == original
    profile = loaded.document["ai_providers"][0]
    assert profile["name"] == "Default"
    assert profile["config"]["max_attempts"] == 2
    assert profile["config"]["sample_rows"] == 7
    assert profile["config"]["api_key"] == ("legacy-key" if configured else "")
    assert profile["config"]["headers"] == ""
    assert profile["config"]["thinking_level"] == profile["config"]["reasoning_effort"] == ""
    assert profile["config"]["request_usage"] is False
    assert loaded.document["ai_active_provider"] == profile["id"]
    assert SettingsStore(tmp_path).document["ai_providers"][0]["id"] == profile["id"]
    loaded.save(loaded.document)
    disk = json.loads(path.read_text())
    assert disk["version"] == 3
    assert "ai" not in disk and "ai_remember_key" not in disk
    assert disk["ai_providers"][0]["config"]["api_key_ref"] == reference
    assert "api_key" not in disk["ai_providers"][0]["config"]
    assert "headers" not in disk["ai_providers"][0]["config"]


def test_locked_legacy_migration_retains_original_reference(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    legacy = {"version": 2, "ai": {"base_url": "https://legacy.example.test/v1", "model": "legacy",
                                      "api_key_ref": "legacy-reference"}}
    original = json.dumps(legacy).encode()
    path.write_bytes(original)
    locked_backend(monkeypatch)
    loaded = SettingsStore(tmp_path)
    assert not loaded.error
    assert loaded.ai_credentials_missing
    assert path.read_bytes() == original
    loaded.save({**loaded.document, "default_rows": 90})
    assert json.loads(path.read_text())["ai_providers"][0]["config"]["api_key_ref"] == "legacy-reference"


def test_provider_stale_writer_rolls_back_both_new_secrets(tmp_path, credential_backend):
    first, stale = SettingsStore(tmp_path), SettingsStore(tmp_path)
    first.save(ai_settings(first))
    original = first.path.read_bytes()
    vault = dict(credential_backend.values)
    with pytest.raises(ValueError, match="changed outside"):
        stale.save(ai_settings(stale, "stale-key", "X-Token: stale-header"))
    assert first.path.read_bytes() == original
    assert credential_backend.values == vault
    assert stale.document["ai_providers"] == []


def test_provider_failed_replace_rolls_back_both_new_secrets(tmp_path, monkeypatch, credential_backend):
    store = SettingsStore(tmp_path)
    store.save(ai_settings(store))
    original, runtime = store.path.read_bytes(), deepcopy(store.document)
    vault = dict(credential_backend.values)

    def fail_replace(*args):
        raise OSError("private detail")

    monkeypatch.setattr(storage.os, "replace", fail_replace)
    with pytest.raises(ValueError, match="Cannot save local settings"):
        store.save(ai_settings(store, "new-key", "X-Token: new-header"))
    assert store.path.read_bytes() == original
    assert store.document == runtime
    assert credential_backend.values == vault


def test_second_secret_vault_failure_rolls_back_first(tmp_path, monkeypatch, credential_backend):
    store = SettingsStore(tmp_path)
    put = store._vault.put

    def fail_headers(value):
        if value.startswith("X-Token:"):
            raise CredentialError("vault locked")
        return put(value)

    monkeypatch.setattr(store._vault, "put", fail_headers)
    with pytest.raises(CredentialError):
        store.save(ai_settings(store))
    assert not store.path.exists()
    assert not credential_backend.values
    assert store.document["ai_providers"] == []


@pytest.mark.parametrize("secret", ["api_key", "headers"])
def test_v3_plaintext_secret_is_rejected(tmp_path, credential_backend, secret):
    store = SettingsStore(tmp_path)
    store.save(ai_settings(store))
    disk = json.loads(store.path.read_text())
    disk["ai_providers"][0]["config"][secret] = "plaintext-secret"
    original = json.dumps(disk).encode()
    store.path.write_bytes(original)
    loaded = SettingsStore(tmp_path)
    assert loaded.error
    assert loaded.path.read_bytes() == original
    with pytest.raises(ValueError):
        loaded.save(loaded.document)


def test_provider_references_are_data_directory_scoped(tmp_path, credential_backend):
    first = SettingsStore(tmp_path / "first")
    first.save(ai_settings(first))
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    (second_dir / "settings.json").write_bytes(first.path.read_bytes())
    second = SettingsStore(second_dir)
    assert not second.error
    assert second.ai_credentials_missing
    config = second.document["ai_providers"][0]["config"]
    assert config["api_key"] == config["headers"] == ""
    second.save({**second.document, "default_rows": 10})
    assert SettingsStore(first.path.parent).document["ai_providers"][0]["config"]["api_key"] == "ai-secret"


def test_invalid_headers_are_rejected_before_any_vault_write(tmp_path, credential_backend):
    store = SettingsStore(tmp_path)
    with pytest.raises(ValueError):
        store.save(ai_settings(store, headers="Host: unsafe.example.test"))
    assert not store.path.exists()
    assert not credential_backend.values


def test_workspace_legacy_reasoning_and_usage_restore_without_rewriting(tmp_path):
    store = WorkspaceStore(tmp_path)
    legacy = workspace(store)
    legacy.pop("ai_usage")
    original = json.dumps(legacy).encode()
    store.path.write_bytes(original)
    loaded = WorkspaceStore(tmp_path)
    assert not loaded.error and loaded.path.read_bytes() == original
    assert loaded.document["ai_usage"] == {}
    chat = loaded.document["chats"]["chat1"]
    assert chat["thinking_level"] is chat["reasoning_effort"] is None
    chat.update(thinking_level="", reasoning_effort="high")
    loaded.save(loaded.document)
    assert WorkspaceStore(tmp_path).document["chats"]["chat1"] == chat


@pytest.mark.parametrize("field,value", [("thinking_level", "secret-like-invalid"), ("reasoning_effort", False)])
def test_workspace_rejects_invalid_chat_overrides(tmp_path, field, value):
    store = WorkspaceStore(tmp_path)
    document = workspace(store)
    document["chats"]["chat1"][field] = value
    with pytest.raises(ValueError, match="invalid saved chat reasoning option"):
        store.save(document)
    assert not store.path.exists()


def test_usage_counters_survive_failed_save_and_are_key_scoped(tmp_path, monkeypatch):
    from datapug.ai.client import AIUsage
    from datapug.tui.session import Session

    session = Session(data_dir=tmp_path)
    key = session.source_key()
    old_key = "previous-workspace"
    report = session.ai_usage_recorder(old_key, "chat")
    report("request", None)
    report("usage", AIUsage())
    report("request", None)
    report("usage", AIUsage(prompt_tokens=12, completion_tokens=0))
    inline = session.ai_usage_recorder(key, "inline")
    inline("request", None)
    inline("usage", AIUsage(total_tokens=5))
    utility = session.ai_usage_recorder(key, "utility")
    utility("request", None)
    utility("usage", AIUsage(prompt_tokens=0, completion_tokens=3))
    with monkeypatch.context() as patch:
        def broken(document):
            raise ValueError("Workspace unavailable")

        patch.setattr(session._workspace, "save", broken)
        session.record_ai_accept(old_key, "chat")
        assert session.workspace_error == "Workspace unavailable"
        assert session.ai_usage(old_key)["chat"]["accepts"] == 1
    session.record_ai_accept(key, "inline")
    restored = Session(data_dir=tmp_path)
    assert restored.ai_usage(old_key)["chat"] == {
        "requests": 2, "turns": 1, "accepts": 1, "usage_requests": 1,
        "manual_accepts": 1, "auto_accepts": 0,
        "prompt_tokens": 12, "completion_tokens": 0, "total_tokens": 0,
        "prompt_tokens_requests": 1, "completion_tokens_requests": 1, "total_tokens_requests": 0,
    }
    assert restored.ai_usage(key)["inline"]["total_tokens"] == 5
    assert restored.ai_usage(key)["inline"]["accepts"] == 1
    assert restored.ai_usage(key)["chat"]["requests"] == 0
    assert restored.ai_usage(key)["utility"]["requests"] == 1
    assert restored.ai_usage(key)["utility"]["turns"] == 0
    assert restored.ai_usage(key)["utility"]["prompt_tokens_requests"] == 1
    assert restored.ai_usage(key)["utility"]["completion_tokens"] == 3
    assert restored.ai_usage(old_key)["inline"]["requests"] == 0


def test_legacy_accept_totals_remain_unclassified(tmp_path):
    from datapug.tui.session import Session
    from datapug.tui.settings import ai_usage_rows

    store = WorkspaceStore(tmp_path)
    doc = workspace(store)
    stats = storage.empty_ai_usage()
    for counts in stats.values():
        del counts["manual_accepts"], counts["auto_accepts"]
    stats["chat"]["accepts"] = 4
    doc["ai_usage"] = {doc["source"]: stats}
    original = json.dumps(doc).encode()
    store.path.write_bytes(original)
    session = Session(data_dir=tmp_path)
    assert store.path.read_bytes() == original
    session.record_ai_accept(doc["source"], "chat", automatic=True)
    session.record_ai_accept(doc["source"], "chat")
    usage = Session(data_dir=tmp_path).ai_usage(doc["source"])
    assert (usage["chat"]["manual_accepts"], usage["chat"]["auto_accepts"], usage["chat"]["accepts"]) == (1, 1, 6)
    assert "4 legacy unclassified" in ai_usage_rows(usage)[0].detail


@pytest.mark.parametrize("change", [{"ai_allow_query_history": 1}, {"ai_allow_query_history": "true"}])
def test_history_permission_requires_an_explicit_boolean(tmp_path, change):
    store = WorkspaceStore(tmp_path)
    doc = workspace(store)
    doc["source_workspaces"] = {doc["source"]: {"document_id": "page1", "function_draft": None,
                                             "active_view": "workspace", **change}}
    with pytest.raises(ValueError, match="history permission"):
        store.save(doc)


@pytest.mark.parametrize("manual,automatic", [(2, 0), (1, True), (-1, 1)])
def test_invalid_accept_breakdown_rejected(tmp_path, manual, automatic):
    store = WorkspaceStore(tmp_path)
    doc = workspace(store)
    stats = storage.empty_ai_usage()
    stats["chat"].update(accepts=1, manual_accepts=manual, auto_accepts=automatic)
    doc["ai_usage"] = {doc["source"]: stats}
    with pytest.raises(ValueError, match="AI usage count"):
        store.save(doc)


@pytest.mark.parametrize("previous", [False, True])
def test_history_permission_fails_closed_on_save_error(tmp_path, monkeypatch, previous):
    from datapug.tui.session import Session

    session = Session(data_dir=tmp_path)
    if previous:
        session.set_chat_history_access(True)

    def broken(document):
        raise ValueError("Workspace unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(session._workspace, "save", broken)
        with pytest.raises(ValueError, match="Workspace unavailable"):
            session.set_chat_history_access(not previous)
        assert session.chat_history_grant() is None
    session.flush_workspace()
    assert Session(data_dir=tmp_path).chat_history_grant() is None
