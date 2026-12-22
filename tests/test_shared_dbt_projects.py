"""Shared checkout settings, source-local choices and output-specific native links."""
import json
from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_profiles import DbtTarget, DbtTargetSettings
from datapug.source_keys import profile_key
from datapug.storage import WorkspaceStore
from datapug.tui.session import DbtProjectConfig, Session


def _native(scope):
    return profile_key(dict(host="localhost", port="5432", database="analytics", user="reader", schema="public",
                            sslmode="prefer", workspace_id=scope * 32))


def _state(home, override="", **settings):
    return dict(document_id="", function_draft=None, active_view="workspace", dbt_project_dir=home,
                dbt_target_override=override, **settings)


def _save(session, key, home, config=None, *, link="", override="", **settings):
    states = deepcopy(session.workspace["source_workspaces"])
    state = states.setdefault(key, _state(home))
    state.update(dbt_project_dir=home, dbt_enabled=True, dbt_target_override=override)
    state.update(settings)
    session.save_workspace(**session.dbt_project_updates(states, key, home, config, link=link))


def test_legacy_bookmark_and_disabled_source_share_paths_without_a_write(tmp_path):
    root = tmp_path / "project"
    session = Session(data_dir=tmp_path, dbt_root=root)
    alias = str(tmp_path / "different" / ".." / root.name)
    native = _native("1")
    states = session.workspace["source_workspaces"]
    states[native] = _state(alias, "prod", dbt_enabled=False, dbt_profiles_path="private", dbt_runtime_path="env",
                            dbt_sources_path="models/in.yml", native_protected=True)
    states[session.source_key()]["linked_postgres"] = native
    session.workspace.pop("dbt_projects")
    original = json.dumps(session.workspace).encode()
    path = tmp_path / "workspace.json"
    path.write_bytes(original)

    restored = Session(data_dir=tmp_path)
    assert not restored.workspace_error and restored.dbt_enabled
    home = str(root.resolve())
    config = DbtProjectConfig("private", "env", "models/in.yml")
    assert restored.dbt_project_config(home) == config
    assert restored.dbt_project_homes() == (home,)
    assert restored.dbt_target_settings(alias) == DbtTargetSettings("private")
    assert restored.dbt_target_settings(home, native) == DbtTargetSettings("private", "prod")
    assert restored.dbt_target_settings(str(tmp_path), native) == DbtTargetSettings()
    assert not restored.dbt_link(home, "a" * 64)  # Legacy links don't identify a particular output.
    restored.restore_source(native)
    assert not restored.dbt_enabled and restored.native_protected()
    assert (restored.dbt_runtime_path, restored.dbt_sources_path) == ("env", "models/in.yml")
    assert path.read_bytes() == original and not root.exists()


def test_disabled_workspace_not_probed_by_another_project(tmp_path, monkeypatch):
    active, disabled = (str(tmp_path.resolve() / name) for name in ("active", "disabled"))
    session = Session(data_dir=tmp_path)
    key = _native("4")
    session.save_workspace(source_workspaces={
        session.source_key(): _state(active, dbt_runtime_path="env"),
        key: _state(disabled, dbt_enabled=False, dbt_profiles_path="offline"),
    })
    resolve = Path.resolve

    def guard(path, *args, **kwargs):
        if path == Path(disabled):
            pytest.fail("Disabled project probed while reading settings")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", guard)
    restored = Session(data_dir=tmp_path)
    assert restored.dbt_runtime_path == "env"
    restored.restore_source(key)
    assert not restored.dbt_enabled and restored.dbt_project_config(disabled) == DbtProjectConfig("offline")


def test_legacy_conflicts_stay_local_until_an_explicit_choice(tmp_path):
    home = str(tmp_path.resolve())
    session = Session(data_dir=tmp_path)
    a, b, c = session.source_key(), _native("2"), _native("3")
    session.save_workspace(source_workspaces={
        a: _state(home, "dev", dbt_profiles_path="a", dbt_runtime_path="env-a"),
        b: _state(home, "qa", dbt_profiles_path="b", dbt_sources_path="models/b.yml"),
    })
    session = Session(data_dir=tmp_path)
    first, second = DbtProjectConfig("a", "env-a"), DbtProjectConfig("b", "", "models/b.yml")
    assert session.dbt_project_config(home) == first
    assert session.dbt_project_config(home, b) == second
    assert session.dbt_project_config(home, c) == DbtProjectConfig()
    assert session.dbt_target_settings(home, c) == DbtTargetSettings()
    _save(session, b, home, link="a" * 64, override="qa")
    _save(session, c, home, link="b" * 64)
    session = Session(data_dir=tmp_path)
    assert session.dbt_project_config(home, b) == second
    assert session.dbt_project_config(home, c) == first  # A fresh destination follows the origin.
    assert session.dbt_target_settings(home, c) == DbtTargetSettings("a")
    assert session.dbt_project_config(home, "unrelated") == DbtProjectConfig()
    assert session.dbt_link(home, "a" * 64) == b
    assert session.dbt_link(home, "b" * 64) == c

    _save(session, a, home, DbtProjectConfig(), override="dev")
    restored = Session(data_dir=tmp_path)
    assert restored.dbt_target_settings(home, a) == DbtTargetSettings("", "dev")
    assert restored.dbt_target_settings(home, b) == DbtTargetSettings("", "qa")
    assert restored.dbt_project_config(home, c) == DbtProjectConfig()
    assert restored.dbt_link(home, "a" * 64) == b
    assert restored.dbt_link(home, "b" * 64) == c


def test_default_only_project_does_not_erase_later_legacy_import_on_link(tmp_path):
    home = str(tmp_path.resolve())
    session = Session(data_dir=tmp_path)
    origin, destination = session.source_key(), _native("d")
    _save(session, origin, home, DbtProjectConfig())
    states = deepcopy(session.workspace["source_workspaces"])
    states[destination] = _state(home, "qa", dbt_profiles_path="imported")
    session.save_workspace(source_workspaces=states)
    _save(session, destination, home, link="d" * 64, override="qa")
    restored = Session(data_dir=tmp_path)
    assert restored.dbt_target_settings(home, destination) == DbtTargetSettings("imported", "qa")
    assert restored.dbt_link(home, "d" * 64) == destination
    _save(restored, origin, home, DbtProjectConfig())
    assert restored.dbt_target_settings(home, destination) == DbtTargetSettings("", "qa")


def test_project_switch_preserves_previous_paths_without_carrying_them_forward(tmp_path):
    old, new = (str(tmp_path.resolve() / name) for name in ("a", "b"))
    session = Session(data_dir=tmp_path)
    key = session.source_key()
    session.save_workspace(source_workspaces={key: _state(old, "dev", dbt_runtime_path="old-runtime")})
    _save(session, key, new, override="ci")
    assert session.dbt_project_homes() == (old, new)
    assert session.dbt_target_settings(old) == DbtTargetSettings()
    assert session.dbt_target_settings(new) == DbtTargetSettings("", "ci")
    assert session.dbt_runtime_path == ""
    _save(session, key, "", dbt_enabled=False)
    restored = Session(data_dir=tmp_path)
    assert not restored.dbt_enabled and not restored.dbt_project_dir
    assert restored.dbt_project_homes() == (old, new)
    assert restored.dbt_project_config("") == DbtProjectConfig()
    _save(restored, key, old)
    assert restored.dbt_runtime_path == "old-runtime"
    assert not restored.dbt_target_settings(old).override


def test_shared_settings_keep_protection_links_and_reconnect_references_independent(tmp_path):
    root = tmp_path.resolve() / "project"
    home, other = str(root), str(root.parent / "other")
    a, b = _native("a"), _native("b")
    dev, prod = (DbtTarget("analytics", root, name, "postgres", "analytics", b"") for name in ("dev", "prod"))
    reference = dict(profiles_dir=home, profile=prod.profile, target=prod.name)
    session = Session(data_dir=tmp_path, dbt_root=root)
    project = session.source_key()
    session.save_workspace(protected_dbt_outputs={prod.protection_key: True})
    config = DbtProjectConfig("private", "venv", "models/sources.yml")
    _save(session, project, home, config, override="local")
    _save(session, a, home, link=dev.protection_key, override="dev")
    _save(session, b, home, link=prod.protection_key, override="prod", dbt_postgres=reference,
          native_protected=True)
    _save(session, _native("c"), other, DbtProjectConfig("elsewhere"), link=dev.protection_key)
    updated = DbtProjectConfig(".dbt", "new-env", "models/new.yml")
    _save(session, a, home, updated, override="dev")
    restored = Session(data_dir=tmp_path)
    for key, name in ((project, "local"), (a, "dev"), (b, "prod")):
        restored.restore_source(key)
        assert restored.dbt_target_settings(home) == DbtTargetSettings(".dbt", name)
        assert restored.dbt_target_settings(other) == DbtTargetSettings("elsewhere")
        assert restored.dbt_runtime_path == "new-env" and restored.dbt_sources_path == "models/new.yml"
        assert restored.native_protected() == (key == b)
        assert restored.workspace["source_workspaces"][key].get("dbt_postgres") == (reference if key == b else None)
    assert restored.dbt_link(home, dev.protection_key) == a
    assert restored.dbt_link(home, prod.protection_key) == b
    assert restored.dbt_link(other, dev.protection_key) == _native("c")
    assert not restored.dbt_link(other, prod.protection_key)
    with pytest.raises(DbtError, match="PROTECTED"):
        restored.check_dbt_dispatch(prod)
    with pytest.raises(FrozenInstanceError):
        setattr(restored.dbt_project_config(home), "profiles_path", "unexpected")


def test_project_and_link_publish_atomically_with_the_source_draft(tmp_path, monkeypatch):
    session = Session(data_dir=tmp_path)
    session.save_workspace(document="query text")
    home, key = str(tmp_path.resolve()), _native("e")
    config = DbtProjectConfig("private")

    def denied(*args):
        raise OSError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("datapug.storage.os.replace", denied)
        with pytest.raises(ValueError, match="Cannot save"):
            _save(session, key, home, config, link="a" * 64, override="test")
    prior = Session(data_dir=tmp_path)
    assert not prior.dbt_project_homes() and key not in prior.workspace["source_workspaces"]
    assert prior.workspace["document"] == "query text"
    session.flush_workspace()
    restored = Session(data_dir=tmp_path)
    assert restored.dbt_link(home, "a" * 64) == key
    assert restored.dbt_target_settings(home, key) == DbtTargetSettings("private", "test")


def test_two_sessions_merge_distinct_outputs_and_reject_competing_links(tmp_path):
    home = str(tmp_path.resolve())
    a, b = Session(data_dir=tmp_path), Session(data_dir=tmp_path)
    first, second = _native("1"), _native("2")
    config = DbtProjectConfig("local")
    _save(a, first, home, config, link="a" * 64)
    _save(b, second, home, link="b" * 64)
    b.save_workspace(document="unrelated draft")
    restored = Session(data_dir=tmp_path)
    assert restored.dbt_project_config(home) == config
    assert restored.dbt_link(home, "a" * 64) == first
    assert restored.dbt_link(home, "b" * 64) == second
    stale = Session(data_dir=tmp_path)
    _save(restored, second, home, link="a" * 64)
    with pytest.raises(ValueError, match="Conflicting edits"):
        _save(stale, _native("3"), home, link="a" * 64)
    assert Session(data_dir=tmp_path).dbt_link(home, "a" * 64) == second
    assert stale.dbt_link(home, "a" * 64) == _native("3")


def test_stale_target_edit_does_not_follow_a_checkout_change(tmp_path):
    a, b = (str(tmp_path.resolve() / name) for name in ("a", "b"))
    session = Session(data_dir=tmp_path)
    key = session.source_key()
    _save(session, key, a, DbtProjectConfig("local"))
    stale = Session(data_dir=tmp_path)
    _save(session, key, b, DbtProjectConfig("other"))
    with pytest.raises(ValueError, match="Conflicting edits"):
        _save(stale, key, a, override="prod")
    restored = Session(data_dir=tmp_path)
    assert restored.dbt_project_dir == b and restored.dbt_target_settings(b) == DbtTargetSettings("other")


def test_competing_configuration_edits_cannot_create_a_hybrid(tmp_path):
    home = str(tmp_path.resolve())
    setup = Session(data_dir=tmp_path)
    key = setup.source_key()
    _save(setup, key, home, DbtProjectConfig("initial"))
    a, b = Session(data_dir=tmp_path), Session(data_dir=tmp_path)
    _save(a, key, home, DbtProjectConfig("remote"))
    with pytest.raises(ValueError, match="Conflicting edits"):
        _save(b, key, home, DbtProjectConfig("initial", "local-runtime"))
    assert Session(data_dir=tmp_path).dbt_project_config(home) == DbtProjectConfig("remote")


@pytest.mark.parametrize("invalid", [None, {}, {"profiles_dir": "dir", "profile": "name", "target": " "},
                                    {"profiles_dir": "dir", "profile": 1, "target": "prod"},
                                    {"profiles_dir": "dir", "profile": "name", "target": "prod", "password": "secret"}])
def test_corrupt_profile_references_block_saves(tmp_path, invalid):
    session = Session(data_dir=tmp_path)
    session.save_workspace(document="draft")
    path = tmp_path / "workspace.json"
    saved = json.loads(path.read_bytes())
    saved["source_workspaces"][session.source_key()]["dbt_postgres"] = invalid
    damaged = json.dumps(saved).encode()
    path.write_bytes(damaged)
    restored = Session(data_dir=tmp_path)
    assert restored.workspace_error
    with pytest.raises(ValueError, match="Local saves are disabled"):
        restored.save_workspace(document="edited")
    assert path.read_bytes() == damaged


def test_invalid_shared_metadata_never_replaces_workspace(tmp_path):
    home = str(tmp_path.resolve())
    setup = Session(data_dir=tmp_path, dbt_root=tmp_path)
    _save(setup, setup.source_key(), home, DbtProjectConfig("private"))
    store = WorkspaceStore(tmp_path)
    original = store.path.read_bytes()
    document = deepcopy(store.document)
    project, = document["dbt_projects"].values()
    for change in ({"home": "relative"}, {"home": ""}, {"password": "secret"}, {"links": []},
                   {"links": {"dev": "native"}}, {"links": {"a" * 64: setup.source_key()}},
                   {"links": {"a" * 64: " "}}, {"config": {**project["config"], "runtime_path": False}},
                   {"config": {**project["config"], "dbt_target_override": "prod"}}):
        key, = document["dbt_projects"]
        with pytest.raises(ValueError):
            store.save({**document, "dbt_projects": {key: {**project, **change}}})
    document["source_workspaces"][setup.source_key()]["dbt_postgres"] = dict(profiles_dir=home, profile="x", target="dev")
    with pytest.raises(ValueError):
        store.save(document)
    assert store.path.read_bytes() == original
