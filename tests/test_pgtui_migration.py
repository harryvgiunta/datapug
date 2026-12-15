"""Exercise the migration CLI and its keyring boundary using only disposable homes."""
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from datapug import credentials, storage
from datapug.cli import main
from datapug.source_keys import profile_key, workspace_key
from datapug.storage import MemoryStore, SettingsStore, WorkspaceStore
from datapug.tui.session import Session


def write_json(home, name, data):
    (home / (name + ".json")).write_text(json.dumps(data), encoding="utf-8")


def legacy_key(home, reference):
    digest = hashlib.sha256(os.fsencode(os.path.normcase(str(home.resolve())))).hexdigest()
    return f"pgtui:{digest}:{reference}", "credential"


def saved_pg(db, ref=None, **fields):
    return {"database": db, "host": "localhost", "port": "5432", "schema": "public", "user": "reader",
            "sslmode": "require", "display": db, "credential_ref": ref, **fields}


def saved_d1(ref):
    return {"account_id": "a" * 32, "database": "5b92ba03-c6d3-42c2-a0a8-027f99722088", "display": "Cloud", "credential_ref": ref}


def memory(*postgres, d1=()):
    return {"version": 2, "postgres_profiles": list(postgres), "d1_profiles": list(d1), "functions": {}}


def workspace_state(**fields):
    return {"document_id": "", "function_draft": None, "active_view": "workspace", **fields}


def provider(name, key=None, headers=None):
    return {"name": name, "id": str(uuid4()), "remember": True,
            "config": {"model": "sample", "base_url": "https://example.test/v1", "api_key_ref": key, "headers_ref": headers}}


@pytest.fixture
def homes(tmp_path, monkeypatch):
    old, new = tmp_path / "pgtui-old", tmp_path / "datapug-new"
    old.mkdir()
    monkeypatch.setenv("PGTUI_DATA_DIR", str(old))
    monkeypatch.setenv("DATAPUG_DATA_DIR", str(new))
    return old, new


def test_preview_never_opens_vault_changes_files_or_launches_session(homes, monkeypatch, capsys):
    old, new = homes
    ref = uuid4().hex
    write_json(old, "memory", {"version": 2, "functions": {}, "postgres_profiles": [saved_pg("sensitive-label", ref)]})
    ai = provider("private provider", uuid4().hex, uuid4().hex)
    write_json(old, "settings", {"version": 3, "ai_providers": [ai], "ai_active_provider": ai["id"]})
    workspace = WorkspaceStore(old).document
    workspace["source_workspaces"]["postgres"] = workspace_state(dbt_project_dir="private project path")
    workspace["protected_dbt_outputs"] = {"a" * 64: True}
    write_json(old, "workspace", workspace)
    stale = old / ".memory-orphan.tmp"
    stale.write_bytes(b"legacy staging")
    os.utime(stale, (1, 1))
    before = {p.name: p.read_bytes() for p in old.iterdir()}
    monkeypatch.setattr(credentials, "_secure_backend", lambda: pytest.fail("preview opened the vault"))
    monkeypatch.setattr("datapug.tui.session.Session", lambda **kw: pytest.fail("migration launched a session"))
    main(["--migrate-from-pgtui"])
    preview = capsys.readouterr().out
    assert "1 PostgreSQL" in preview and "1 AI provider" in preview and "--apply" in preview
    assert "1 dbt workspace configuration" in preview and "1 protected dbt target" in preview
    assert all(private not in preview for private in (ref, "sensitive-label", ai["name"], ai["config"]["api_key_ref"],
                                                     ai["config"]["headers_ref"], "private project path", "a" * 64))
    assert not new.exists() and {p.name: p.read_bytes() for p in old.iterdir()} == before


def test_merge_preserves_current_logins_and_imports_only_missing_profiles(homes, credential_backend, monkeypatch, capsys):
    old, new = homes
    pg_ref, d1_ref, collision = (uuid4().hex for _ in range(3))
    original = {legacy_key(old, pg_ref): "old PG password", legacy_key(old, d1_ref): "old D1 token",
                legacy_key(old, collision): "do not import"}
    credential_backend.values.update(original)
    local = MemoryStore(new)
    existing = saved_pg("already-present")
    existing.pop("credential_ref")
    fn = {"local": [{"name": "keep_me", "params": [], "body": "select 1", "description": ""}]}
    local.save(fn, [{**existing, "password": "newer password"}])
    credentials_before = dict(credential_backend.values)
    d1 = saved_d1(d1_ref)
    write_json(old, "memory", memory(saved_pg("already-present", collision), saved_pg("sales", pg_ref),
                                     saved_pg("no-password"), d1=[d1]))
    old_source = (old / "memory.json").read_bytes()
    old_workspace = WorkspaceStore(old).document
    no_login = saved_pg("session-only")
    key = workspace_key(profile_key(no_login), "1" * 32)
    parquet = str(old.parent / "data.parquet")  # A bookmark, not a file to open during migration.
    old_workspace["sources"] = {key: {"id": "copy", "kind": "postgres-live", "display": "Copy", "path": ""},
                                parquet: {"id": "pq", "kind": "parquet", "display": "Parquet", "path": parquet}}
    write_json(old, "workspace", old_workspace)
    # The connections-only import must not even parse old AI settings.
    (old / "settings.json").write_bytes(b"not valid JSON")
    main(["--migrate-from-pgtui", str(old), "--connections-only", "--apply"])
    output = capsys.readouterr().out
    assert "Existing records skipped: 1" in output and "Connections needing credential re-entry: 1" in output
    disk = (new / "memory.json").read_text()
    saved = json.loads(disk)
    assert saved["functions"] == fn and saved["postgres_profiles"][1]["credential_ref"] != pg_ref
    assert all(value not in output + disk for value in original.values())
    assert all(credential_backend.values[k] == v for k, v in credentials_before.items())
    assert (old / "memory.json").read_bytes() == old_source
    restored = Session(data_dir=new)
    assert [p["password"] for p in restored.postgres_profiles] == ["newer password", "old PG password", "", ""]
    assert restored.saved_source_profile(key)["credentials_missing"]
    assert restored.saved_source_profile(profile_key(d1))["api_token"] == "old D1 token"
    assert restored.saved_source_profile(parquet)["path"] == parquet and not Path(parquet).exists()
    assert not restored.history and not (new / "settings.json").exists()
    before = {p.name: p.read_bytes() for p in new.glob("*.json")}
    monkeypatch.setattr(credentials, "_secure_backend", lambda: pytest.fail("repeated import touched a credential"))
    main(["--migrate-from-pgtui", "--connections-only", "--apply"])
    assert "Nothing to import" in capsys.readouterr().out and before == {p.name: p.read_bytes() for p in new.glob("*.json")}


def test_rerun_after_connection_import_restores_dbt_settings_and_project_bookmark(homes, monkeypatch, capsys):
    old, new = homes
    home = old.parent / "offline project"
    pg = saved_pg("analytics", workspace_id="1" * 32)
    pg_key = profile_key(pg)
    write_json(old, "memory", memory(pg))
    source = Session(data_dir=old, dbt_root=home)
    project_key = source.source_key()
    options = {"dbt_project_dir": str(home), "dbt_profiles_path": str(home / "private" / "profiles.yml"),
               "dbt_target_override": "staging", "dbt_runtime_path": str(home / "venv"),
               "dbt_sources_path": "models/sources.yml", "dbt_preferences": {"final_cte": True}}
    workspaces = source.workspace["source_workspaces"]
    workspaces[pg_key] = workspace_state(**options, dbt_enabled=False)
    workspaces[project_key].update(linked_postgres=pg_key, document_id="old-page", active_view="function")
    source.workspace.update(document="old private draft", protected_dbt_outputs={"a" * 64: True})
    write_json(old, "workspace", source.workspace)
    original = (old / "workspace.json").read_bytes()
    monkeypatch.setattr(credentials, "_secure_backend", lambda: pytest.fail("no credentials to migrate"))

    main(["--migrate-from-pgtui", "--connections-only", "--apply"])
    assert not (new / "workspace.json").exists()
    existing = WorkspaceStore(new).document
    existing.update(source=pg_key, dialect="postgres", document="keep my draft", document_id="my-page")
    existing["source_workspaces"][pg_key] = workspace_state(document_id="my-page", native_protected=True)
    write_json(new, "workspace", existing)
    login = (new / "memory.json").read_bytes()

    main(["--migrate-from-pgtui", "--apply"])
    result = capsys.readouterr().out
    assert "2 dbt workspace configurations" in result and "1 dbt project bookmark" in result
    restored = Session(data_dir=new)
    assert restored.source_key() == pg_key and restored.workspace["document"] == "keep my draft"
    assert restored.workspace["source_workspaces"][pg_key]["document_id"] == "my-page" and restored.native_protected()
    assert not restored.dbt_enabled and restored.dbt_project_dir == str(home)
    target = restored.dbt_target_settings(str(home))
    assert (target.profiles_path, target.override) == (options["dbt_profiles_path"], "staging")
    assert restored.dbt_runtime_path == options["dbt_runtime_path"] and restored.dbt_sources_path == "models/sources.yml"
    assert restored.dbt_preferences.final_cte and project_key in dict((key, label) for label, key in restored.source_options())
    restored.restore_source(project_key)
    assert restored.dbt_enabled and restored.dbt_project_dir == str(home)
    state = restored.workspace["source_workspaces"][project_key]
    assert state["linked_postgres"] == pg_key and not state["document_id"] and state["active_view"] == "workspace"
    assert restored.workspace["protected_dbt_outputs"] == {"a" * 64: True}
    assert "old private draft" not in (new / "workspace.json").read_text() and not home.exists()
    assert (old / "workspace.json").read_bytes() == original and (new / "memory.json").read_bytes() == login

    before = (new / "workspace.json").read_bytes()
    main(["--migrate-from-pgtui", "--apply"])
    assert "Nothing to import" in capsys.readouterr().out and (new / "workspace.json").read_bytes() == before


def test_configured_destination_wins_but_missing_dbt_protection_is_added(homes, capsys):
    old, new = homes
    new.mkdir()
    for directory, state, protected in (
        (old, workspace_state(dbt_project_dir="old home", dbt_target_override="prod"), ("a", "b")),
        (new, workspace_state(dbt_project_dir="local home", dbt_enabled=False), ("b", "c")),
    ):
        workspace = WorkspaceStore(directory).document
        workspace["source_workspaces"]["postgres"] = state
        workspace["protected_dbt_outputs"] = {key * 64: True for key in protected}
        write_json(directory, "workspace", workspace)
    main(["--migrate-from-pgtui", "--apply"])
    assert "1 protected dbt target" in capsys.readouterr().out
    restored = Session(data_dir=new)
    assert not restored.dbt_enabled and restored.dbt_project_dir == "local home"
    assert not restored.dbt_target_settings("local home").override
    assert restored.workspace["protected_dbt_outputs"] == {key * 64: True for key in "abc"}
    assert not (new / "memory.json").exists() and not (new / "settings.json").exists()


def test_default_import_rekeys_provider_key_and_headers_without_changing_sharing(homes, credential_backend, capsys):
    old, new = homes
    config = provider("Old provider", uuid4().hex, uuid4().hex)
    opts = config["config"]
    credential_backend.values[legacy_key(old, opts["api_key_ref"])] = "old AI secret"
    credential_backend.values[legacy_key(old, opts["headers_ref"])] = "X-Secret: old header"
    unavailable = provider("Missing", opts["api_key_ref"], uuid4().hex)
    write_json(old, "settings", {"version": 3, "ai_providers": [config, unavailable], "ai_active_provider": config["id"],
                                "ai_auto_accept": True, "ai_allow_sample_data": True})
    existing = provider("Existing")
    new.mkdir()
    write_json(new, "settings", {"version": 4, "ai_providers": [existing], "ai_active_provider": existing["id"],
                                 "ai_auto_accept": False, "ai_allow_sample_data": False})
    main(["--migrate-from-pgtui", "--apply"])
    output = capsys.readouterr().out
    current = SettingsStore(new).document
    assert "AI providers skipped for missing credentials: 1" in output
    assert current["ai_active_provider"] == existing["id"] and not current["ai_auto_accept"] and not current["ai_allow_sample_data"]
    assert [p["name"] for p in current["ai_providers"]] == ["Existing", "Old provider"]
    imported = current["ai_providers"][1]["config"]
    assert (imported["api_key"], imported["headers"]) == ("old AI secret", "X-Secret: old header")
    for value in ("old AI secret", "old header", opts["api_key_ref"], opts["headers_ref"]):
        assert value not in output + (new / "settings.json").read_text()
    assert len(credential_backend.values) == 4


def test_missing_password_is_not_mistaken_for_passwordless_login(homes, credential_backend, capsys):
    old, new = homes
    write_json(old, "memory", memory(saved_pg("requires-secret", uuid4().hex), saved_pg("session", remember=False)))
    main(["--migrate-from-pgtui", "--apply"])
    assert "Connections needing credential re-entry: 2" in capsys.readouterr().out
    profiles = MemoryStore(new).document["postgres_profiles"]
    assert all(p["credentials_missing"] and p["remember"] is False for p in profiles)
    assert not credential_backend.values


@pytest.mark.parametrize("failure", ["locked", "dest changed", "second file"])
def test_failed_apply_keeps_only_refs_owned_by_published_files(homes, credential_backend, monkeypatch, capsys, failure):
    old, new = homes
    ref = uuid4().hex
    write_json(old, "memory", memory(saved_pg("sales", ref)))
    src_key = legacy_key(old, ref)
    credential_backend.values[src_key] = "private payload"
    new.mkdir()
    original = (old / "memory.json").read_bytes()
    state = WorkspaceStore(old).document
    file = str(old.parent / "sample.pq")
    state["sources"] = {file: {"kind": "parquet", "display": "File", "id": "file", "path": file}}
    write_json(old, "workspace", state)
    get, replace = credential_backend.get_password, os.replace

    def read(service, user):
        if (service, user) == src_key:
            if failure == "locked":
                raise RuntimeError("private payload")
            if failure == "dest changed":
                write_json(new, "memory", memory(saved_pg("changed-by-another-writer")))
        return get(service, user)

    def publish(tmp, path):
        if failure == "second file" and path == new / "workspace.json":
            raise OSError("private payload")
        replace(tmp, path)

    monkeypatch.setattr(credential_backend, "get_password", read)
    monkeypatch.setattr(storage.os, "replace", publish)
    with pytest.raises(SystemExit) as error:
        main(["--migrate-from-pgtui", "--apply"])
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert "private payload" not in message and (old / "memory.json").read_bytes() == original
    assert credential_backend.values[src_key] == "private payload"
    if failure == "second file":
        assert "Already imported: memory" in message and not (new / "workspace.json").exists()
        assert MemoryStore(new).document["postgres_profiles"][0]["password"] == "private payload"
        assert len(credential_backend.values) == 2
        monkeypatch.setattr(storage.os, "replace", replace)
        main(["--migrate-from-pgtui", "--apply"])
        assert file in WorkspaceStore(new).document["sources"] and len(credential_backend.values) == 2
    else:
        assert credential_backend.values == {src_key: "private payload"}
        if failure == "locked":
            assert "Unlock" in message and not (new / "memory.json").exists()
        else:
            assert "changed" in message and "changed-by-another-writer" in (new / "memory.json").read_text()


def test_refuses_overlapping_directories_and_plaintext_without_vault(homes, monkeypatch, capsys):
    old, new = homes
    monkeypatch.setattr(credentials, "_secure_backend", lambda: pytest.fail("invalid input touched the vault"))
    write_json(old, "memory", {"version": 1, "functions": {}, "postgres_profiles": [{"password": "do-not-print"}]})
    with pytest.raises(SystemExit):
        main(["--migrate-from-pgtui", "--apply"])
    assert "do-not-print" not in capsys.readouterr().err and not new.exists()
    monkeypatch.setenv("DATAPUG_DATA_DIR", str(old))
    with pytest.raises(SystemExit):
        main(["--migrate-from-pgtui", "--apply"])
    assert "non-overlapping" in capsys.readouterr().err
