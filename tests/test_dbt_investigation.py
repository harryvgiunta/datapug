"""Verified failure rows, per-key grain captures and value-free handoff."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from textual.widgets import Button, DataTable, Select, Static

from pugtui import dbt_run as dbt
from pugtui.dbt import DbtError
from pugtui.dbt_files import DbtFiles
from pugtui.dbt_investigation import Capture, Sample, guarded_query, read_sample, review_summary, verify_inputs, verify_target
from pugtui.dbt_profiles import DbtTargetSettings
from pugtui.engine import DataSource, execute_sql
from pugtui.sql import relation_name
from pugtui.tui.app import PugTUIApp
from pugtui.tui.dbt import DbtRunScreen
from pugtui.tui.dbt_investigation import InvestigationScreen
from pugtui.tui.session import Session
from tests.test_dbt_run import _CURRENT, _MANIFEST_SCHEMA, _RESULTS_SCHEMA, _event
from tests.test_native_engine import postgres_source
from tests.test_native_tui import async_test


KEY = "private-row-value"
MODEL = f"with base as (select '{KEY}' as id union all select null as id) select * from base union all select * from base"
TEST = f"select '{KEY}' as from_field union all select null as from_field"
TEST_ID = "test.demo.relationships_private_arg_private_row_value.abc123"


def report(tmp_path, *, connection=None, stored=True, table="odd.table", sql=TEST, result_sql=None, relation=None):
    root = tmp_path / "project"
    (root / "models").mkdir(parents=True)
    (root / "dbt_project.yml").write_text("name: demo\nprofile: demo\n", encoding="utf8")
    params = {"host": "localhost", "port": 5432, "database": "warehouse", "user": "analyst", "schema": "public"}
    if connection is not None:
        params = {k: connection.postgres[k] for k in params}
    profile = {"demo": {"target": "dev", "outputs": {"dev": {"type": "postgres", **params, "pass": "private-password"}}}}
    (root / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf8")
    model_path, schema_path = "models/orders.sql", "models/schema.yml"
    (root / model_path).write_text(MODEL, encoding="utf8")
    (root / schema_path).write_text("models:\n- name: orders\n  data_tests:\n    - relationships\n", encoding="utf8")
    settings = DbtTargetSettings(str(root))
    run = dbt.prepare_dbt_run(str(root), model_path, DbtFiles(root).read(model_path).revision, settings, "build")
    before = dbt._before_run(run)
    db, schema = params["database"], params["schema"]
    model = {"unique_id": "model.demo.orders", "package_name": "demo", "name": "orders", "resource_type": "model",
             "original_file_path": model_path, "raw_code": MODEL, "compiled_code": MODEL, "compiled": True}
    parent = {"unique_id": "model.demo.accounts", "package_name": "demo", "resource_type": "model", "name": "accounts"}
    test = {"unique_id": TEST_ID, "package_name": "demo", "resource_type": "test", "original_file_path": schema_path,
            "test_metadata": {"name": "relationships"}, "attached_node": model["unique_id"],
            "depends_on": {"nodes": [model["unique_id"], parent["unique_id"]]}, "compiled_code": sql, "compiled": True,
            "config": {"store_failures": stored}, "database": db, "schema": schema, "alias": table,
            "relation_name": relation_name(db, schema, table)}
    meta = {"invocation_id": _CURRENT, "project_name": "demo", "adapter_type": "postgres"}
    manifest = {"metadata": {**meta, "dbt_schema_version": _MANIFEST_SCHEMA},
                "nodes": {n["unique_id"]: n for n in (model, parent, test)}}
    rows = [{"unique_id": model["unique_id"], "status": "success", "compiled": True, "compiled_code": MODEL},
            {"unique_id": TEST_ID, "status": "fail", "failures": 47, "compiled": True,
             "compiled_code": sql if result_sql is None else result_sql,
             "relation_name": relation if relation is not None else test["relation_name"]}]
    results = {"metadata": {**meta, "dbt_schema_version": _RESULTS_SCHEMA}, "results": rows,
               "args": {"which": "build", "profile": "demo", "target": "dev", "profiles_dir": str(root)}}
    run.artifact_dir.mkdir(parents=True, exist_ok=True)
    for name, payload in (("manifest.json", manifest), ("run_results.json", results)):
        (run.artifact_dir / name).write_text(json.dumps(payload), encoding="utf8")
    events = dbt._Events("build", 1, None)
    _event(events, "MainReportVersion", "A001")
    result = dbt._run_result(run, before, 1, events)
    assert len(result.nodes) == 2
    return run, result, result.nodes[1].evidence, settings


def test_relationship_evidence_only_uses_this_invocation(tmp_path):
    run, result, e, _ = report(tmp_path, result_sql="select 123", relation='"db"."other"."table"; select 1')
    assert e and e.kind == "relationships" and e.parents == ("model.demo.orders", "model.demo.accounts")
    assert e.sql == "" and not e.relation
    assert [m.resource for m in e.models] == ["model.demo.orders"]
    assert KEY not in repr(result)
    verify_inputs(run, e, e.models[0])
    (run.artifact_dir / "manifest.json").write_text("{}", encoding="utf8")
    with pytest.raises(DbtError, match="changed"):
        verify_inputs(run, e)


@pytest.mark.parametrize("change", ["host", "database", "user", "port", "schema", "profile", "reconnected"])
def test_identity_mismatch_refuses_before_sql(tmp_path, change):
    run, _, e, settings = report(tmp_path)
    info = SimpleNamespace(host="localhost", port=5432, dbname="warehouse", user="analyst")
    connection = SimpleNamespace(info=info)
    source = DataSource("p", "p", "", "postgres-live", "postgres", con=connection, default_schema="public")
    verify_target(run, source, connection)
    if change == "profile":
        path = run.root / "profiles.yml"
        path.write_text(path.read_text(encoding="utf8") + "\n", encoding="utf8")
    elif change == "schema":
        source.default_schema = "other"
    elif change == "reconnected":
        source.con = SimpleNamespace(info=info)
    else:
        setattr(info, "dbname" if change == "database" else change, "other")
    with pytest.raises(DbtError, match="changed|unavailable"):
        read_sample(run, e, source, connection, Event(), "stored")


@pytest.mark.parametrize("sql", ["select 1; delete from public.orders", "with gone as (delete from public.orders returning id) select * from gone",
                                  "select secret_function()", "select public.user_side_effect(1)", "select id from orders",
                                  "select id into temporary stolen from public.orders", "select id from public.orders for update"])
def test_unverified_sql_shapes_are_not_dispatched(sql):
    with pytest.raises(DbtError):
        guarded_query(sql)


def test_compiled_relationship_cte_and_redacted_bounded_summary(tmp_path):
    sql = ("with child as (select id as from_field from public.orders where id is not null), "
           "parent as (select id as to_field from public.accounts) "
           "select child.from_field from child left join parent on child.from_field = parent.to_field where parent.to_field is null")
    assert guarded_query(sql) == (sql, ("child", "parent"))
    prefix = sql[:sql.index("select child.from_field")].rstrip()
    assert guarded_query(sql, "child")[0] == prefix + '\nSELECT * FROM "child"'
    native = " /* keep */ select 7 / 2  AS ratio; -- trailing comment\r\n"
    assert guarded_query(native)[0] == native.replace("ratio;", "ratio")
    with pytest.raises(DbtError):
        guarded_query(sql, "ambiguous")
    run, _, e, _ = report(tmp_path, stored=False)
    assert not e.relation and e.sql == TEST
    summary = review_summary(replace(run, vars_override="private-override"), TEST_ID, e, "Fresh recheck",
                             Sample(("id",), ((KEY,),)), Capture("model.demo.orders / CTE base", "id", 1, False, True),
                             Capture("model.demo.orders / output", "id", 25, True, True))
    assert all(word not in summary for word in (KEY, "private_arg", "private-password", "private-override", "select '"))
    assert all(word in summary for word in ("relationships", "model.demo.accounts", "demo/dev", "47", "24+ extra", "25+ null", "not exact", _CURRENT))


async def open_report(pilot, app, run, result):
    app.set_dbt_enabled(True)
    app.set_dbt_project_dir(str(run.root), target_settings=DbtTargetSettings(str(run.root)))
    app._show_dbt_run(None, completed=(run, result))
    await pilot.pause()
    assert isinstance(app.screen, DbtRunScreen)
    assert await pilot.click("#dbt-investigate")
    await pilot.pause()
    assert isinstance(app.screen, InvestigationScreen)
    return app.screen


@async_test
async def test_pilot_disconnected_report_is_inspectable_without_read(tmp_path):
    run, result, _, _ = report(tmp_path, stored=False)
    session = Session(data_dir=tmp_path / "state")
    app = PugTUIApp(session)
    async with app.run_test(size=(140, 50)) as pilot:
        screen = await open_report(pilot, app, run, result)
        assert screen.query_one("#invest-stored", Button).disabled and screen.query_one("#invest-fresh", Button).disabled
        assert "same literal PostgreSQL" in str(screen.query_one("#invest-status", Static).content)
        assert await pilot.click("#invest-copy")
        assert "No row inspection captured" in app.clipboard and "private_arg" not in app.clipboard
        await pilot.press("escape")
        assert isinstance(app.screen, DbtRunScreen) and not session.history


@pytest.mark.postgres
@async_test
async def test_postgres_pilot_stored_fresh_and_key_grain_comparison(tmp_path, postgres_source):
    source = postgres_source
    table = "invest_" + uuid4().hex[:14]
    relation = relation_name(source.default_schema, table)
    execute_sql(source, f"CREATE TABLE {relation} (from_field text)")
    try:
        execute_sql(source, f"INSERT INTO {relation} VALUES ('stored-private-value')")
        run, result, e, _ = report(tmp_path, connection=source, table=table)
        assert e.relation == (source.postgres["database"], source.default_schema, table)
        session = Session({source.id: source}, data_dir=tmp_path / "state")
        app = PugTUIApp(session)
        async with app.run_test(size=(144, 54)) as pilot:
            screen = await open_report(pilot, app, run, result)
            assert screen.sample is None and not session.history
            async def read_button(name):
                assert await pilot.click("#invest-" + name)
                async with asyncio.timeout(4):
                    while screen._busy:
                        await pilot.pause(.02)
                await pilot.pause()
            await read_button("stored")
            assert screen.sample.rows == (("stored-private-value",),), screen.query_one("#invest-status", Static).content
            await read_button("fresh")
            assert screen.sample.rows == ((KEY,), (None,)) and "Fresh" in screen.origin
            grid = screen.query_one("#invest-rows", DataTable)
            grid.focus()
            await pilot.press("enter")
            screen.query_one("#invest-column").value = "id"  # relationships exposes from_field, not the model column
            screen.query_one("#invest-stage", Select).value = "cte:base"
            await read_button("before")
            screen.query_one("#invest-stage", Select).value = "output"
            await read_button("after")
            assert screen.before.count == 1 and screen.after.count == 2
            assert await pilot.click("#invest-copy")
            assert "Match-count change: +1" in app.clipboard and "1 extra at grain" in app.clipboard
            assert KEY not in app.clipboard and "private_arg" not in app.clipboard
            grid.focus()
            await pilot.press("down", "enter")
            assert screen.before is None and screen.after is None
            screen.query_one("#invest-column").value = "id"
            await read_button("before")
            assert screen.before.null and screen.before.count == 2
            assert not session.history
            execute_sql(source, f"INSERT INTO {relation} SELECT 'bounded' FROM generate_series(1, 26)")
            await read_button("stored")
            assert len(screen.sample.rows) == 25 and screen.sample.count == "25+"
    finally:
        if source.con is not None:
            execute_sql(source, f"DROP TABLE {relation}")
