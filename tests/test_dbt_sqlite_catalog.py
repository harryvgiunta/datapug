"""Confined SQLite dbt metadata reads never execute user queries or create database files."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
import yaml

from datapug_dbt import dbt_sqlite_catalog as catalog
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug.sql import relation_name


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    profile = {"shop": {"target": "dev", "outputs": {"dev": {
        "type": "sqlite", "database": "shop", "schema": "main", "threads": 1,
        "schemas_and_paths": {"main": "shop.sqlite3"}, "schema_directory": ".",
    }}}}
    (root / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    database = root / "shop.sqlite3"
    with closing(sqlite3.connect(database)) as con:
        con.executescript('''
            CREATE TABLE "Parent" ("key a" INTEGER, "key b" TEXT, PRIMARY KEY ("key a", "key b"));
            CREATE TABLE customer (id INTEGER PRIMARY KEY, first INTEGER, second TEXT,
                full_name TEXT GENERATED ALWAYS AS ('customer ' || second) STORED,
                FOREIGN KEY (first, second) REFERENCES "Parent");
            CREATE VIEW customer_view AS SELECT id, full_name FROM customer;
            INSERT INTO customer (id, second) VALUES (1, 'private row value');
        ''')
    target = DbtTargetSettings().resolve(root, {"profile": "shop"})
    assert target is not None
    return root, database, target, profile


def changed_profile(root, profile):
    (root / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    target = DbtTargetSettings().resolve(root, {"profile": "shop"})
    assert target is not None
    return target


def test_tables_views_generated_columns_and_composite_keys_are_metadata_only(project):
    root, database, target, _ = project
    before = database.read_bytes()
    files = set(root.iterdir())
    result = catalog.read_sqlite_catalog(root, target)
    assert set(result.datasets) == {relation_name("main", name) for name in ("Parent", "customer", "customer_view")}
    customer = result.datasets[relation_name("main", "customer")]
    assert [(column.name, column.type) for column in customer["columns"]] == [
        ("id", "INTEGER"), ("first", "INTEGER"), ("second", "TEXT"), ("full_name", "TEXT")]
    foreign_key, = customer["foreign_keys"]
    assert foreign_key.columns == ("first", "second")
    assert foreign_key.target_table == relation_name("main", "Parent")
    assert foreign_key.target_columns == ("key a", "key b")
    assert result.datasets[relation_name("main", "customer_view")]["kind"] == "view"
    assert all(entry["rows"] is None for entry in result.datasets.values())
    assert "private row value" not in repr(result.datasets)
    assert result.default_schema == "main" and result.server_version
    assert catalog.sqlite_catalog_identity(root, target) == result.identity
    assert database.read_bytes() == before and set(root.iterdir()) == files


def test_catalog_reread_observes_created_and_removed_customer_relation(project):
    root, database, target, _ = project
    original = catalog.read_sqlite_catalog(root, target)
    with closing(sqlite3.connect(database)) as con:
        con.execute('CREATE TABLE "new customer" ("email address" TEXT)')
    added = catalog.read_sqlite_catalog(root, target)
    key = relation_name("main", "new customer")
    assert key not in original.datasets and [c.name for c in added.datasets[key]["columns"]] == ["email address"]
    assert original.identity != added.identity
    with closing(sqlite3.connect(database)) as con:
        con.execute('DROP TABLE "new customer"')
    assert key not in catalog.read_sqlite_catalog(root, target).datasets


@pytest.mark.parametrize("change", ["missing", "outside", "traversal", "jinja", "multiple", "extension", "target"])
def test_unsafe_or_unresolved_profiles_never_create_or_read_a_fallback(project, tmp_path, change):
    root, database, target, profile = project
    output = profile["shop"]["outputs"]["dev"]
    missing = root / "missing.sqlite3"
    if change == "missing":
        output["schemas_and_paths"]["main"] = missing.name
    elif change == "outside":
        outside = tmp_path / "outside.sqlite3"
        outside.write_bytes(database.read_bytes())
        output["schemas_and_paths"]["main"] = str(outside)
    elif change == "traversal":
        output["schemas_and_paths"]["main"] = "../project/shop.sqlite3"
    elif change == "jinja":
        output["schemas_and_paths"]["main"] = "{{ env_var('PRIVATE_DATABASE_PATH') }}"
    elif change == "multiple":
        output["schemas_and_paths"]["other"] = database.name
    elif change == "extension":
        output["extensions"] = ["private-extension"]
    target = changed_profile(root, profile)
    if change == "target":
        target = replace(target, database="another-database")
    before = database.read_bytes()
    with pytest.raises(DbtError):
        catalog.read_sqlite_catalog(root, target)
    assert database.read_bytes() == before and not missing.exists()


def test_profile_change_after_target_resolution_is_refused(project):
    root, _, target, profile = project
    profile["shop"]["outputs"]["dev"]["database"] = "other"
    changed_profile(root, profile)
    with pytest.raises(DbtError, match="changed"):
        catalog.read_sqlite_catalog(root, target)


def test_database_change_during_read_never_publishes_partial_metadata(project, monkeypatch):
    root, database, target, _ = project
    original = catalog.sqlite_catalog_identity
    calls = 0

    def identity(root, target):
        nonlocal calls
        calls += 1
        if calls == 2:
            with closing(sqlite3.connect(database)) as con:
                con.execute("create table concurrent_customer (id integer)")
        return original(root, target)

    monkeypatch.setattr(catalog, "sqlite_catalog_identity", identity)
    with pytest.raises(DbtError, match="changed"):
        catalog.read_sqlite_catalog(root, target)


@pytest.mark.parametrize("limit,value", [("_MAX_TABLES", 1), ("_MAX_TOTAL_COLUMNS", 1),
                                         ("_MAX_METADATA_BYTES", 1), ("_MAX_SECONDS", 0)])
def test_metadata_limits_refuse_incomplete_catalog(project, monkeypatch, limit, value):
    root, _, target, _ = project
    monkeypatch.setattr(catalog, limit, value)
    with pytest.raises(DbtError):
        catalog.read_sqlite_catalog(root, target)


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_live_journal_sidecars_are_not_ignored_or_changed(project, suffix):
    root, database, target, _ = project
    sidecar = database.with_name(database.name + suffix)
    sidecar.write_bytes(b"existing writer state")
    before = database.read_bytes()
    with pytest.raises(DbtError, match="checkpointed"):
        catalog.read_sqlite_catalog(root, target)
    assert database.read_bytes() == before and sidecar.read_bytes() == b"existing writer state"


def test_broken_view_errors_do_not_expose_private_sql(project):
    root, database, target, _ = project
    with closing(sqlite3.connect(database)) as con:
        con.execute('CREATE VIEW invalid_view AS SELECT * FROM "private-secret-relation"')
    with pytest.raises(DbtError) as failure:
        catalog.read_sqlite_catalog(root, target)
    assert "private-secret-relation" not in str(failure.value)


def test_symlinked_database_is_not_opened(project):
    root, database, _, profile = project
    link = root / "linked.sqlite3"
    try:
        link.symlink_to(database)
    except OSError:
        pytest.skip("Symlink creation is unavailable")
    profile["shop"]["outputs"]["dev"]["schemas_and_paths"]["main"] = link.name
    target = changed_profile(root, profile)
    with pytest.raises(DbtError, match="symlinks"):
        catalog.read_sqlite_catalog(root, target)
