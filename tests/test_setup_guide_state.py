"""First-run detection and guide outcomes, using only disposable application homes."""
import json
from pathlib import Path

import pytest

from datapug.ai.client import AIConfig
from datapug.engine import load
from datapug.migration import migrate_from_pgtui
from datapug.storage import MemoryStore, WorkspaceStore
from datapug.tui.session import Session
from tests.test_pgtui_migration import memory, provider, saved_pg, workspace_state, write_json


def test_blank_session_uses_only_its_own_directory(tmp_path, monkeypatch):
    legacy, effective, explicit = (tmp_path / name for name in ("legacy", "effective", "explicit"))
    legacy.mkdir()
    (legacy / "memory.json").write_bytes(b"unreadable legacy document")
    monkeypatch.setenv("PGTUI_DATA_DIR", str(legacy))
    monkeypatch.setenv("DATAPUG_DATA_DIR", str(effective))
    read_bytes = Path.read_bytes

    def read_local(path):
        assert legacy not in path.parents
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_local)
    assert Session().offer_setup_guide and not effective.exists()
    MemoryStore(effective).save({})
    assert not Session().offer_setup_guide
    session = Session(data_dir=explicit)
    assert session.offer_setup_guide and session.setup_guide == "" and not explicit.exists()
    session.save_workspace()
    assert session.offer_setup_guide  # Mount-time autosave must not consume this launch's offer.
    assert not Session(data_dir=explicit).offer_setup_guide


def test_explicit_sources_or_project_disable_first_run(tmp_path):
    assert not Session(load(), data_dir=tmp_path).offer_setup_guide
    assert not Session({}, data_dir=tmp_path).offer_setup_guide
    assert not Session(data_dir=tmp_path, dbt_root=tmp_path / "offline project").offer_setup_guide
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["memory", "settings", "workspace", "schema_cache"])
def test_empty_existing_store_is_not_first_run(tmp_path, name):
    documents = {"memory": memory(), "settings": {"version": 4, "ai_providers": []},
                 "workspace": WorkspaceStore(tmp_path).document, "schema_cache": {"version": 1, "snapshots": {}}}
    write_json(tmp_path, name, documents[name])
    path = tmp_path / f"{name}.json"
    original = path.read_bytes()
    session = Session(data_dir=tmp_path)
    assert not session.offer_setup_guide and session.setup_guide == ""
    assert path.read_bytes() == original and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("name", ["memory", "settings", "workspace", "schema_cache"])
@pytest.mark.parametrize("unreadable", [False, True])
def test_unreadable_or_corrupt_file_cannot_look_new(tmp_path, name, unreadable):
    path = tmp_path / f"{name}.json"
    if unreadable:
        path.mkdir()  # A directory in place of a file fails even for a privileged test process.
    else:
        path.write_bytes(b"{truncated")
    assert not Session(data_dir=tmp_path).offer_setup_guide
    assert path.is_dir() if unreadable else path.read_bytes() == b"{truncated"


def test_skipping_setup_preserves_a_dangling_settings_link(tmp_path):
    linked = tmp_path / "settings.json"
    target = tmp_path / "unmounted-settings.json"
    try:
        linked.symlink_to(target)
    except OSError:
        pytest.skip("Creating symlinks is not permitted on this host")
    session = Session(data_dir=tmp_path)
    with pytest.raises(ValueError, match="settings"):
        session.update_settings(setup_guide="skipped")
    assert linked.is_symlink() and not target.exists()


def test_recovered_workspace_without_primary_file_is_not_first_run(tmp_path):
    recovered = WorkspaceStore(tmp_path / ("workspace-recovery-" + "a" * 32))
    recovered.save({**recovered.document, "document": "recovered draft"})
    original = recovered.path.read_bytes()
    assert not Session(data_dir=tmp_path).offer_setup_guide
    assert recovered.path.read_bytes() == original and not (tmp_path / "workspace.json").exists()


@pytest.mark.parametrize("kind", ["connection", "bookmark", "ai", "dbt"])
def test_only_applied_import_suppresses_offer(tmp_path, monkeypatch, kind):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    monkeypatch.setenv("DATAPUG_DATA_DIR", str(new))
    if kind == "connection":
        write_json(old, "memory", memory(saved_pg("analytics")))
    elif kind == "ai":
        profile = provider("Imported")
        write_json(old, "settings", {"version": 3, "ai_providers": [profile], "ai_active_provider": profile["id"]})
    else:
        workspace = WorkspaceStore(old).document
        if kind == "bookmark":
            path = str(tmp_path / "offline.parquet")
            workspace["sources"][path] = {"id": "pq", "kind": "parquet", "display": "Parquet", "path": path}
        else:
            workspace["source_workspaces"]["postgres"] = workspace_state(dbt_project_dir=str(tmp_path / "project"))
        write_json(old, "workspace", workspace)
    migrate_from_pgtui(str(old))
    assert Session().offer_setup_guide and not new.exists()
    migrate_from_pgtui(str(old), apply=True)
    assert not Session().offer_setup_guide
    assert not (tmp_path / "offline.parquet").exists() and not (tmp_path / "project").exists()


@pytest.mark.parametrize("outcome", ["skipped", "completed"])
def test_outcome_durable_and_stale_writer_cannot_replace_it(tmp_path, outcome):
    session, stale = Session(data_dir=tmp_path), Session(data_dir=tmp_path)
    session.update_settings(setup_guide=outcome)
    assert not session.offer_setup_guide and session.setup_guide == outcome
    original = session.settings_path.read_bytes()
    with pytest.raises(ValueError, match="changed outside"):
        stale.update_settings(setup_guide="completed" if outcome == "skipped" else "skipped")
    assert stale.offer_setup_guide and stale.setup_guide == ""
    assert session.settings_path.read_bytes() == original
    restored = Session(data_dir=tmp_path)
    assert restored.setup_guide == outcome and not restored.offer_setup_guide


@pytest.mark.parametrize("invalid", ["dismissed", False, []])
def test_invalid_outcome_is_rejected_before_save(tmp_path, invalid):
    session = Session(data_dir=tmp_path)
    with pytest.raises(ValueError, match="setup_guide"):
        session.update_settings(setup_guide=invalid)
    assert session.offer_setup_guide and not session.settings_path.exists()
    write_json(tmp_path, "settings", {"version": 4, "ai_providers": [], "setup_guide": invalid})
    original = session.settings_path.read_bytes()
    restored = Session(data_dir=tmp_path)
    assert not restored.offer_setup_guide
    with pytest.raises(ValueError, match="Cannot load local settings"):
        restored.update_settings(setup_guide="skipped")
    assert restored.settings_path.read_bytes() == original


@pytest.mark.parametrize("remember", [False, True])
def test_saving_outcome_preserves_provider_refs_and_remember_policy(tmp_path, credential_backend, remember):
    session = Session(data_dir=tmp_path)
    config = AIConfig(base_url="https://example.test/v1", model="sample", api_key="test-only-secret",
                      headers="X-Token: test-only-header")
    session.update_settings(ai=config, remember_ai_key=remember)
    before = json.loads(session.settings_path.read_bytes())["ai_providers"]
    vault = credential_backend.values.copy()
    session.update_settings(setup_guide="completed")
    assert json.loads(session.settings_path.read_bytes())["ai_providers"] == before
    assert credential_backend.values == vault and bool(vault) is remember
    assert config.api_key not in session.settings_path.read_text() and config.headers not in session.settings_path.read_text()
    assert session.ai_config == config
    assert Session(data_dir=tmp_path).ai_config.api_key == (config.api_key if remember else "")
