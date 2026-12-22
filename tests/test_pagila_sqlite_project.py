"""The SQLite example uses the PostgreSQL example's models and an independent data file."""
import asyncio
import os
import sqlite3
from contextlib import closing
from hashlib import sha256

import pytest
import yaml

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_run import prepare_dbt_run
from datapug_dbt.dbt_setup import DbtScaffold, ScaffoldBinary, setup_directory, write_scaffold
from datapug_dbt.pagila_project import load_pagila
from datapug_dbt.pagila_sqlite import SQLITE_UV_RUNTIME


def test_sqlite_pagila_project_has_matching_models_and_writable_private_copy(tmp_path, monkeypatch, pagila_starter):
    root = tmp_path / "SQLite Pagila with spaces"
    starter = load_pagila(setup_directory(root), "sqlite")
    postgres = dict(load_pagila(setup_directory(tmp_path / "postgres"), "postgres").plan.files)
    files = dict(starter.plan.files)

    def shared(project):
        return {name: text for name, text in project.items() if name == "dbt_project.yml" or
                (name.startswith(("models/", "tests/")) and name != "models/sources.yml")}

    assert shared(files) == shared(postgres)
    source, = yaml.safe_load(files["models/sources.yml"])["sources"]
    postgres_source, = yaml.safe_load(postgres["models/sources.yml"])["sources"]
    assert source["schema"] == "main" and postgres_source == {**source, "schema": "public"}
    database, = starter.plan.binaries
    assert not root.exists()

    starter.write()
    assert (root / "data/LICENSE.txt").is_file()
    monkeypatch.delenv("DBT_PROFILES_DIR", raising=False)
    target = DbtTargetSettings().resolve(root, yaml.safe_load(files["dbt_project.yml"]))
    assert target and (target.name, target.adapter, target.schema, target.profiles_dir) == ("dev", "sqlite", "main", root)
    output = yaml.safe_load((root / "profiles.yml").read_bytes())[target.profile]["outputs"][target.name]
    copy = root / output["schemas_and_paths"]["main"]
    assert copy.name == database.name
    with closing(sqlite3.connect(copy.as_uri() + "?mode=rw", uri=True)) as db:
        assert db.execute("select count(*) from film").fetchone() == (1000,)
        db.execute("create table project_only (id integer)")
    second = tmp_path / "another copy"
    load_pagila(setup_directory(second), "sqlite").write()
    with closing(sqlite3.connect((second / database.name).as_uri() + "?mode=ro", uri=True)) as db:
        assert not db.execute("select 1 from sqlite_schema where name = 'project_only'").fetchone()


def test_modified_release_rejected_before_publishing_any_files(tmp_path, monkeypatch, pagila_release):
    from datapug_dbt import pagila_project

    root = tmp_path / "new"
    corrupted = bytearray(pagila_release)
    corrupted[-1] ^= 1
    monkeypatch.setattr(pagila_project, "download_release", lambda: corrupted)
    with pytest.raises(DbtError, match="SHA-256"):
        load_pagila(setup_directory(root), "sqlite")
    assert not root.exists()


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
def test_sqlite_pagila_preview_and_reviewed_build(tmp_path, monkeypatch, pagila_starter):
    monkeypatch.setenv("UV_OFFLINE", "1")
    root = tmp_path / "SQLite Pagila with spaces"
    load_pagila(setup_directory(root), "sqlite").write()

    def plan(command, **options):
        return prepare_dbt_run(str(root), "", "", DbtTargetSettings(str(root)), command,
                               runtime_path=SQLITE_UV_RUNTIME, **options)

    async def review_and_build():
        preview = await plan("show", preview_sql="select count(*) as films from main.film", limit=1).execute()
        assert preview.preview_available and preview.preview == ({"films": 1000},), preview.message

        build = plan("build", select="package:pagila_analytics")
        nodes, count = await build.list_nodes()
        assert count == len(nodes)
        assert {"model.pagila_analytics.dim_staff", "model.pagila_analytics.fct_rentals"}.isdisjoint(nodes)
        assert not build.artifact_dir.exists() and not build.log_dir.exists()
        result = await build.execute()
        assert result.exit_code == 0, result.message
        assert {n.unique_id for n in result.nodes} == set(nodes)
        assert all(n.status == ("pass" if n.unique_id.startswith("test.") else "success") for n in result.nodes)

        sql = ("select title, copy_count, rental_count, revenue_cents from main.fct_film_performance "
               "order by revenue_cents desc, film_id")
        built = await plan("show", preview_sql=sql, limit=1).execute()
        assert built.preview_available and built.preview == (
            {"title": "TELEGRAPH VOYAGE", "copy_count": 7, "rental_count": 27, "revenue_cents": 23173},
        ), built.message

        with closing(sqlite3.connect(root / "pagila.sqlite3")) as db, db:
            assert db.execute("select row_count from pagila_analytics_row_count").fetchone() == (1000,)
            staff = db.execute("select * from stg_staff limit 0")
            assert [col[0] for col in staff.description] == ["staff_id", "first_name", "last_name", "home_store_id"]
            assert db.execute("""
                select s.staff_id, count(r.rental_id), count(r.rental_id) - count(r.returned_at)
                from stg_staff as s left join stg_rental as r on r.staff_id = s.staff_id
                group by s.staff_id order by s.staff_id
            """).fetchall() == [(1, 8040, 85), (2, 8004, 98)]
            assert db.execute("select count(*), sum(copy_count), sum(rental_count), sum(payment_count), "
                              "sum(revenue_cents) from fct_film_performance").fetchone() == (
                                  1000, 4581, 16044, 16049, 6741651)
            assert db.execute("select count(*) from fct_film_performance where copy_count = 0").fetchone() == (42,)
            assert db.execute("select count(*), sum(amount_cents) from fct_payments where rental_id = 4591"
                              ).fetchone() == (6, 1394)
            assert db.execute("select count(*) from fct_payments where amount_cents = 0").fetchone() == (24,)
            assert db.execute("select count(*) from fct_inventory where stock_status = 'rented'").fetchone() == (183,)
            assert db.execute("select inventory_id, stock_status from fct_inventory where rental_count = 0"
                              ).fetchall() == [(5, "available")]
            assert db.execute("select count(*), count(distinct country) from dim_customer").fetchone() == (599, 108)
            assert db.execute("select city, country from dim_store order by store_id").fetchall() == [
                ("Lethbridge", "Canada"), ("Woodridge", "Australia")]
            assert db.execute("select rating, runtime_minutes, rental_days, rental_rate_cents "
                              "from dim_film where film_id = 879").fetchone() == ("PG", 148, 3, 499)
            # Joining all three dimensions must neither multiply nor lose receipts.
            assert db.execute("""
                select count(*), sum(p.amount_cents),
                       sum(case when s.store_id <> c.home_store_id then 1 else 0 end)
                from fct_payments as p
                join dim_customer as c on c.customer_id = p.payer_id
                join dim_store as s on s.store_id = p.store_id
                join dim_film as f on f.film_id = p.film_id
            """).fetchone() == (16049, 6741651, 8022)

            # Break the grain, availability, totals and payer relationship in this project's copy.
            db.execute("insert into fct_payments select * from fct_payments limit 1")
            db.execute("update fct_inventory set stock_status = 'rented' where inventory_id = 5")
            db.execute("update fct_film_performance set rental_count = rental_count + 1 where film_id = 879")
            db.execute("delete from dim_customer where customer_id = 182")

        retest = await plan("test", select="package:pagila_analytics").execute()
        failures = {n.unique_id for n in retest.nodes if n.status == "fail"}
        assert retest.exit_code == 1 and "test.pagila_analytics.valid_inventory_status" in failures
        assert "test.pagila_analytics.reconcile_film_performance" in failures
        assert any(uid.startswith("test.pagila_analytics.unique_fct_payments_payment_id.") for uid in failures)
        assert any(uid.startswith("test.pagila_analytics.relationships_fct_payments_payer_id_") for uid in failures)

    asyncio.run(asyncio.wait_for(review_and_build(), timeout=90))


def _binary_plan(root):
    data = b"expected bytes"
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
