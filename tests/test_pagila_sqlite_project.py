"""The SQLite example uses the PostgreSQL example's models and an independent data file."""
import os
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from datapug.dbt import DbtError
from datapug.dbt_profiles import DbtTargetSettings
from datapug.dbt_setup import (
    DbtScaffold, ScaffoldBinary, SetupInput, plan_pagila_postgres, plan_pagila_sqlite,
    setup_directory, write_scaffold,
)


REPLICA = Path(__file__).resolve().parents[1] / "examples/pagila-sqlite/pagila.sqlite3"


def test_sqlite_pagila_project_has_matching_models_and_writable_private_copy(tmp_path, monkeypatch):
    root = tmp_path / "SQLite Pagila with spaces"
    plan = plan_pagila_sqlite(str(root))
    postgres = dict(plan_pagila_postgres(str(tmp_path / "postgres"), SetupInput("public", "film", ("film_id",))).files)
    files = dict(plan.files)
    shared = {"dbt_project.yml", "models/stg_film.sql", "models/pagila_analytics_row_count.sql",
              "models/properties.yml", "tests/valid_row_count.sql", "tests/valid_input_key.sql"}
    for name in shared:
        assert files[name] == postgres[name]
    source, = yaml.safe_load(files["models/sources.yml"])["sources"]
    assert (source["schema"], source["tables"][0]["identifier"]) == ("main", "film")
    database, = plan.binaries
    preview = plan.preview()
    assert database.name in preview and database.sha256 in preview and f"{database.size:,}" in preview
    assert not root.exists()

    write_scaffold(plan, binary_sources={database.name: REPLICA})
    assert (root / "PAGILA-LICENSE.txt").read_bytes() == REPLICA.with_name("LICENSE.txt").read_bytes()
    monkeypatch.delenv("DBT_PROFILES_DIR", raising=False)
    target = DbtTargetSettings().resolve(root, yaml.safe_load(files["dbt_project.yml"]))
    assert target and (target.name, target.adapter, target.schema, target.profiles_dir) == ("dev", "sqlite", "main", root)
    output = yaml.safe_load((root / "profiles.yml").read_bytes())[target.profile]["outputs"][target.name]
    copy = root / output["schemas_and_paths"]["main"]
    assert copy.name == database.name and not copy.samefile(REPLICA)
    with closing(sqlite3.connect(copy.as_uri() + "?mode=rw", uri=True)) as db:
        assert db.execute("select count(*) from film").fetchone() == (1000,)
        db.execute("create table project_only (id integer)")
    with closing(sqlite3.connect(REPLICA.as_uri() + "?mode=ro", uri=True)) as db:
        assert not db.execute("select 1 from sqlite_schema where name = 'project_only'").fetchone()


def _binary_plan(root):
    data = b"reviewed bytes"
    spec = ScaffoldBinary("sample.bin", len(data), sha256(data).hexdigest())
    return DbtScaffold(setup_directory(root), (("model.sql", "select 1"),), (spec,)), spec, data


@pytest.mark.parametrize("as_path", [False, True])
@pytest.mark.parametrize("bad", [b"truncated", b"replaced bytes"])
def test_corrupt_binary_refused_before_publication(tmp_path, as_path, bad):
    root = tmp_path / "new"
    plan, spec, _ = _binary_plan(root)
    source = tmp_path / "source.bin"
    source.write_bytes(bad)
    with pytest.raises(DbtError, match="size and SHA-256"):
        write_scaffold(plan, binary_sources={spec.name: source if as_path else bad})
    assert not root.exists() and source.read_bytes() == bad


def test_binary_destination_collision_preserves_user_changes(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    plan, spec, data = _binary_plan(root)
    real_link = os.link

    def intercept(source, destination):
        if destination == root / spec.name:
            destination.write_bytes(b"external binary")
            (root / "model.sql").write_bytes(b"select 2")  # Same size, changed since publication.
        real_link(source, destination)

    monkeypatch.setattr(os, "link", intercept)
    with pytest.raises(DbtError, match="Rollback incomplete"):
        write_scaffold(plan, binary_sources={spec.name: data})
    assert {p.name: p.read_bytes() for p in root.iterdir()} == {
        spec.name: b"external binary", "model.sql": b"select 2",
    }
