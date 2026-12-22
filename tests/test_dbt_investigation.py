"""Verified failure rows, per-key grain captures and value-free handoff."""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from textual.widgets import Button, DataTable, Input, OptionList, Static

from datapug_dbt import dbt_run as dbt
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_investigation import Capture, Sample, guarded_query, read_sample, review_summary, verify_inputs, verify_target
from datapug_dbt.dbt_profiles import DbtTargetSettings, postgres_route
from datapug_dbt.dbt_setup import _profile
from datapug.engine import DataSource, execute_sql
from datapug.sql import relation_name
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_investigation import InvestigationScreen
from datapug.tui.session import Session
from tests.test_dbt_run import _CURRENT, _MANIFEST_SCHEMA, _RESULTS_SCHEMA, _event
from tests.test_native_engine import postgres_source
from tests.test_native_tui import async_test


KEY = "private-row-value"
MODEL = f"with base as (select '{KEY}' as id union all select null as id) select * from base union all select * from base"
TEST = f"select '{KEY}' as from_field union all select null as from_field"
TEST_ID = "test.demo.relationships_private_arg_private_row_value.abc123"


def report(tmp_path, *, connection=None, stored=True, table="odd.table", sql=TEST, result_sql=None, relation=None,
           output=None):
    root = tmp_path / "project"
    (root / "models").mkdir(parents=True)
    (root / "dbt_project.yml").write_text("name: demo\nprofile: demo\n", encoding="utf8")
    params = {"host": "localhost", "port": 5432, "database": "warehouse", "user": "analyst", "schema": "public"}
    if connection is not None:
        params = {k: connection.postgres[k] for k in params}
    profile = {"demo": {"target": "dev", "outputs": {"dev": {"type": "postgres", **params, "pass": "private-password"}}}}
    if output is not None:
        profile["demo"]["outputs"]["dev"] = output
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
    events.route = postgres_route(run.target, run._env())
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
    verify_target(run, e, source, connection)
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


@pytest.fixture
def wizard_output(monkeypatch):
    for key, value in {"HOST": "localhost", "DATABASE": "warehouse", "USER": "analyst", "SSLMODE": "prefer"}.items():
        monkeypatch.setenv("DBT_PG_" + key, value)
    for key in ("DBT_PG_PORT", "DBT_PG_SCHEMA", "PGOPTIONS", "PGHOSTADDR", "PGSERVICE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DBT_ENV_SECRET_PG_PASSWORD", "private-execution-secret")
    return yaml.safe_load(_profile("postgres", "demo"))["demo"]["outputs"]["dev"]


@pytest.mark.parametrize("name,new", [("DBT_PG_HOST", "elsewhere"), ("DBT_PG_PORT", "5433"),
                        ("DBT_PG_DATABASE", "other"), ("DBT_PG_USER", "owner"), ("DBT_PG_SCHEMA", "public"),
                        ("DBT_PG_SSLMODE", "require"), ("PGOPTIONS", "-c search_path=other")])
def test_wizard_destination_bound_to_invocation(tmp_path, wizard_output, monkeypatch, name, new):
    run, result, evidence, _ = report(tmp_path, output=wizard_output)
    connection = SimpleNamespace(info=SimpleNamespace(host="localhost", port=5432, dbname="warehouse", user="analyst"))
    source = DataSource("p", "p", "", "postgres-live", "postgres", con=connection, default_schema="dbt_demo")
    assert evidence.route.schema == "dbt_demo" and evidence.route.port == "5432"
    assert result.invocation_id == evidence.invocation and len(result.nodes[-1].test_revision) == 64
    assert result.invocation_route is evidence.route
    assert dbt.invocation_route(run.target, result.invocation_id, *(s[-1] for s in evidence.stamps)) == evidence.route
    assert dbt.invocation_route(run.target, result.invocation_id, "0" * 64, evidence.stamps[1][-1]) is None
    assert os.environ["DBT_ENV_SECRET_PG_PASSWORD"] not in repr((evidence, result, evidence.route))
    monkeypatch.setenv("DBT_ENV_SECRET_PG_PASSWORD", "new-password-is-not-routing")
    verify_target(run, evidence, source, connection)
    monkeypatch.setenv(name, new)
    with pytest.raises(DbtError, match="unavailable"):
        read_sample(run, evidence, source, connection, Event(), "fresh")


@pytest.mark.parametrize("key,value", [("host", "prefix{{ env_var('DBT_PG_HOST') }}"),
                        ("dbname", "{{ env_var('DBT_ENV_SECRET_PG_PASSWORD') }}"),
                        ("schema", "{{ env_var('DBT_PG_SCHEMA', 'dbt_demo') | lower }}"),
                        ("password", "{{ arbitrary_macro() }}"), ("role", "analyst"),
                        ("database", "different"), ("port", "{{ env_var('OTHER_PORT') | int }}")])
def test_unsupported_routing_has_no_read_receipt(tmp_path, wizard_output, key, value):
    run, result, evidence, _ = report(tmp_path, output={**wizard_output, key: value})
    assert result.nodes and evidence.route is result.invocation_route is None
    assert dbt.invocation_route(run.target, result.invocation_id, *(s[-1] for s in evidence.stamps)) is None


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


async def completed_run(app, pilot, *, previous=None, timeout=5):
    async with asyncio.timeout(timeout):
        while app.runs.busy or not (records := app.runs.records) or records[0].id == previous:
            await pilot.pause(.02)
    await pilot.pause()
    assert app.screen is app.screen_stack[0] and app.runs_panel.is_on_screen
    return records[0]


async def click_run_node(app, pilot, unique_id, *, control=False):
    nodes = app.runs_panel.query_one("#runs-nodes", OptionList)
    index = nodes.get_option_index(unique_id)
    # Hit a painted row, including when the preceding node wraps in the dock.
    x = nodes.content_region.x + 1
    y = next(y for y in range(nodes.content_region.y, nodes.content_region.bottom)
             if app.screen.get_style_at(x, y).meta.get("option") == index)
    assert await pilot.click(nodes, offset=(x - nodes.region.x, y - nodes.region.y), control=control)
    await pilot.pause()


async def open_report(pilot, app, run, result):
    app.set_dbt_enabled(True)
    app.set_dbt_project_dir(str(run.root), target_settings=DbtTargetSettings(str(run.root)))
    await app.workers.wait_for_complete()  # Resolve the displayed target before submitting the run.

    async def execute(plan, progress=None, *, node_progress=None):
        assert plan is run
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(dbt.DbtRun, "execute", execute)
        app._launch_dbt(lambda _: run, label="Build")
        record = await completed_run(app, pilot)
    assert record.status == "failed" and record.exit_code == 1
    await click_run_node(app, pilot, TEST_ID)
    assert await pilot.click("#runs-investigate")
    await pilot.pause()
    assert isinstance(app.screen, InvestigationScreen)
    return app.screen


def test_open_stage_requires_exact_source_not_a_name_in_compiled_output(tmp_path):
    from datapug_dbt.dbt_files import file_revision
    from datapug_dbt.tui.dbt_investigation import CapturedEvidence, ModelVisit

    _, _, evidence, _ = report(tmp_path)
    sql = "-- base is also mentioned here\nwith\n  base as (select 1 as id)\nselect * from base"
    model = replace(evidence.models[0], sql=sql, revision=file_revision(sql))
    observation = CapturedEvidence(TEST_ID, "", Sample(("id",), ((1,),)), (0, 0), None)
    visit = ModelVisit(model, "base", observation)
    assert visit.source_row() == 2
    assert replace(visit, cte="").source_row() is None
    assert replace(visit, cte="absent").source_row() is None
    template = "{{ config(materialized='view') }}\n" + sql
    assert replace(visit, model=replace(model, revision=file_revision(template))).source_row() is None


@async_test
async def test_pilot_disconnected_report_is_inspectable_without_read(tmp_path):
    run, result, _, _ = report(tmp_path, stored=False)
    session = Session(data_dir=tmp_path / "state")
    app = DataPugApp(session)
    async with app.run_test(size=(140, 50)) as pilot:
        screen = await open_report(pilot, app, run, result)
        assert not screen.query_one("#invest-cancel").display and not screen.query_one("#invest-compare").display
        assert not screen.query_one("#invest-rows").display
        await pilot.resize_terminal(40, 28)
        await pilot.pause()
        assert not screen.query_one('#invest-tools').display
        assert await pilot.click('#invest-more')
        await pilot.pause()
        for name in ('stored', 'fresh', 'copy', 'regression', 'close'):
            button = screen.query_one('#invest-' + name, Button)
            assert button.region.width >= len(str(button.label))
        await pilot.resize_terminal(140, 50)
        await pilot.pause()
        assert screen.query_one("#invest-stored", Button).disabled and screen.query_one("#invest-fresh", Button).disabled
        assert await pilot.click("#invest-copy")
        assert "No row inspection captured" in app.clipboard and "private_arg" not in app.clipboard
        await pilot.press("escape")
        assert app.screen is app.screen_stack[0] and app.runs_panel.is_on_screen and not session.history
        panel = app.runs_panel
        region = panel.region
        frame = '\n'.join(strip.crop(region.x, region.right).text for strip in
                          app.screen._compositor.render_strips()[region.y:region.bottom])
        for label in ('Expected matching keys', '47 reported failures', 'models/schema.yml:4',
                      'Investigate failing keys', 'Definition', 'Executed SQL', 'Ask AI'):
            assert frame.count(label) == 1, frame
        assert panel.investigation_unavailable() and not panel.investigate_selected()
        assert app.screen is app.screen_stack[0] and not session.history
        run_id = app.runs.records[0].id

    restored = DataPugApp(Session(data_dir=tmp_path / "state"))
    async with restored.run_test(size=(140, 50)) as pilot:
        restored.show_runs()
        await restored.workers.wait_for_complete()
        await pilot.pause()
        record, = restored.runs.records
        assert record.id == run_id and not restored.runs.can_repeat(run_id)
        restored.open_dbt_file(str(run.root), "models/orders.sql")
        await pilot.pause()
        await click_run_node(restored, pilot, TEST_ID)
        inspect = restored.runs_panel.query_one("#runs-investigate", Button)
        assert inspect.disabled or not inspect.display
        assert restored._dbt_file["path"] == "models/orders.sql"
        # Ctrl+Click on a failed test opens the executed test query without running it.
        await click_run_node(restored, pilot, TEST_ID, control=True)
        await pilot.pause()
        assert restored._dbt_file is None
        assert "as from_field" in restored.editor.text
        assert not restored.session.history
        # Enter on the highlighted test row still opens the authored test definition.
        restored.open_dbt_file(str(run.root), "models/orders.sql")
        await pilot.pause()
        await click_run_node(restored, pilot, TEST_ID)
        restored.runs_panel.query_one("#runs-nodes").focus()
        await pilot.press("enter")
        definition = record.nodes[TEST_ID]
        assert restored._dbt_file["path"] == definition.path == "models/schema.yml"
        assert restored.editor.cursor_location[0] == definition.row == 3

        restored.open_dbt_file(str(run.root), "models/orders.sql")
        path = run.root / definition.path
        path.write_text("# replaced after the run\n", encoding="utf8")
        await click_run_node(restored, pilot, TEST_ID)
        restored.runs_panel.query_one("#runs-nodes").focus()
        await pilot.press("enter")
        assert restored._dbt_file["path"] == "models/orders.sql" and restored.editor.text == MODEL
        path.unlink()
        await click_run_node(restored, pilot, TEST_ID)
        restored.runs_panel.query_one("#runs-nodes").focus()
        await pilot.press("enter")
        assert restored._dbt_file["path"] == "models/orders.sql" and restored.editor.text == MODEL


@async_test
async def test_compact_comparison_preserves_visible_counts_and_invalidates_changed_grain(tmp_path):
    run, result, evidence, settings = report(tmp_path)
    connection = SimpleNamespace(info=SimpleNamespace(host='localhost', port=5432, dbname='warehouse', user='analyst'))
    source = DataSource('p', 'p', '', 'postgres-live', 'postgres', con=connection, default_schema='public')
    app = DataPugApp(Session(data_dir=tmp_path / 'state'))
    async with app.run_test(size=(80, 24)) as pilot:
        screen = InvestigationScreen(run, result.nodes[1], source, app._query_runner, lambda: True, settings, 5)
        await app.push_screen(screen)
        await pilot.pause()
        # Exercise rendering independently of the optional live PostgreSQL fixture.
        screen._publish('fresh', Sample(('from_field',), ((KEY,), (None,))), None, '', '', None)
        await pilot.pause()
        await pilot.press('enter', 'ctrl+shift+a', 'i', 'd', 'enter')
        stages = screen.query_one('#invest-stage', OptionList)
        assert stages.has_focus and screen.query_one('#invest-column', Input).value == 'id'
        assert screen.before is None and screen.after is None
        model, = evidence.models
        screen._publish('before', Sample(('id',), ((KEY,),)), model, 'base', 'id', KEY)
        screen._buttons()
        await pilot.press('down')
        assert stages.highlighted_option.id == 'output' and screen.after is None
        assert not app._query_runner.running and not app.session.history
        screen._publish('after', Sample(('id',), ((KEY,),) * 25, more=True), model, '', 'id', KEY)
        screen._buttons()
        await pilot.pause()
        frame = '\n'.join(strip.text for strip in screen._compositor.render_strips())
        for label in ('Grain column:', 'base · Before: 1 match', 'Model output · After: 25+ matches',
                      'change not exact', 'not proof of cause', 'Open model', 'Read before', 'Read after'):
            assert label in frame, frame
        assert '+24' not in frame and 'Cancel read' not in frame and 'AI provider' not in frame
        assert await pilot.click('#invest-column')
        await pilot.press('ctrl+shift+a', 'x')
        assert screen.before is None and screen.after is None
        assert screen.query_one('#invest-after', Button).disabled
        assert not screen.query_one('#invest-captures').display
        assert all('Not read' in str(option.prompt) for option in stages.options)
        screen.query_one('#invest-rows', DataTable).focus()
        await pilot.press('down', 'enter')
        assert screen.key_cell == (1, 0) and stages.highlighted_option.id == 'output'
        assert not app._query_runner.running and not app.session.history


@pytest.mark.postgres
@async_test
async def test_postgres_pilot_stored_fresh_and_key_grain_comparison(tmp_path, postgres_source, wizard_output, monkeypatch):
    source = postgres_source
    for field in ("host", "port", "database", "user", "schema", "sslmode"):
        monkeypatch.setenv("DBT_PG_" + field.upper(), str(source.postgres[field]))
    table = "invest_" + uuid4().hex[:14]
    relation = relation_name(source.default_schema, table)
    execute_sql(source, f"CREATE TABLE {relation} (from_field text)")
    try:
        execute_sql(source, f"INSERT INTO {relation} VALUES ('stored-private-value')")
        run, result, e, _ = report(tmp_path, connection=source, table=table, output=wizard_output)
        assert e.relation == (source.postgres["database"], source.default_schema, table)
        session = Session({source.id: source}, data_dir=tmp_path / "state")
        app = DataPugApp(session)
        async with app.run_test(size=(144, 54)) as pilot:
            screen = await open_report(pilot, app, run, result)
            assert screen.sample is None and not session.history
            assert not screen.query_one("#invest-compare").display and not screen.query_one("#invest-cancel").display
            await pilot.press('escape')
            assert not app.runs_panel.investigation_unavailable()
            assert app.runs_panel.investigate_selected()
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, InvestigationScreen) and screen.sample is None and not session.history
            async def read_button(name):
                assert await pilot.click("#invest-" + name)
                async with asyncio.timeout(4):
                    while screen._busy:
                        await pilot.pause(.02)
                await pilot.pause()
            await read_button("stored")
            assert screen.sample.rows == (("stored-private-value",),), screen.query_one("#invest-status", Static).content
            assert not screen.query_one("#invest-compare").display
            assert await pilot.click("#invest-change")
            await read_button("fresh")
            assert screen.sample.rows == ((KEY,), (None,)) and "Fresh" in screen.origin
            grid = screen.query_one("#invest-rows", DataTable)
            grid.focus()
            await pilot.press("enter")
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            grain = screen.query_one('#invest-column', Input)
            assert grain.has_focus and grain.value == 'from_field'
            await pilot.press('ctrl+shift+a', 'i', 'd')  # relationships renamed the model grain
            assert grain.value == 'id'
            stages = screen.query_one("#invest-stage", OptionList)
            stages.highlighted = stages.get_option_index("cte:base")
            await pilot.pause()
            assert screen.before is None and screen.query_one("#invest-after", Button).disabled
            await read_button("before")
            stages.highlighted = stages.get_option_index("output")
            await pilot.pause()
            assert screen.after is None and '1 match' in str(stages.get_option('cte:base').prompt)
            await read_button("after")
            assert screen.before.count == 1 and screen.after.count == 2
            assert '2 matches' in str(stages.get_option('output').prompt)
            frame = '\n'.join(strip.text for strip in screen._compositor.render_strips())
            for text in ('demo/dev', 'Grain column:', 'base · Before: 1 match', 'Model output · After: 2 matches',
                         'Read before', 'Read after', '+1 match', 'not proof of cause', 'Open model'):
                assert text in frame, frame
            assert not screen.query_one("#invest-cancel").display
            assert await pilot.click("#invest-copy")
            assert "Match-count change: +1" in app.clipboard and "1 extra at grain" in app.clipboard
            assert KEY not in app.clipboard and "private_arg" not in app.clipboard
            grid.focus()
            await pilot.press("down", "enter")
            assert screen.before is None and screen.after is None
            await pilot.press('ctrl+shift+a', 'i', 'd')
            await read_button("before")
            assert screen.before.null and screen.before.count == 2
            assert not session.history
            execute_sql(source, f"INSERT INTO {relation} SELECT 'bounded' FROM generate_series(1, 26)")
            assert await pilot.click("#invest-change")
            await read_button("stored")
            assert len(screen.sample.rows) == 25 and screen.sample.count == "25+"
            assert not screen.query_one("#invest-compare").display and screen.before is None
            grid.focus()
            await pilot.press('enter')
            assert await pilot.click('#invest-open')
            await pilot.pause()
            assert app._dbt_file['path'] == 'models/orders.sql' and app.editor.text == MODEL
            (run.root / 'models/orders.sql').write_text('select 0 as id', encoding='utf8')
            app.runs.invalidate(str(run.root))
            await pilot.press('alt+3')
            assert await pilot.click('#runs-return')
            await pilot.pause()
            assert 'Historical' in str(app.screen.query_one('#capture-status', Static).content)
            assert app.screen.query_one('#invest-rows', DataTable).row_count == 25
            assert not app.screen.query('#invest-fresh, #invest-before, #invest-regression') and not session.history
            await pilot.press('escape')
            await pilot.resize_terminal(144, 54)
            await pilot.pause()
            assert await pilot.click('#runs-verify')
            await pilot.pause()
            assert app.screen.query_one('#verify-run', Button).disabled
            assert 'demo/dev' in '\n'.join(strip.text for strip in app.screen._compositor.render_strips())
            reviewed = app.screen.prepare('period: new')
            assert reviewed.source_revision == DbtFiles(run.root).read('models/orders.sql').revision != run.source_revision
            assert reviewed.target == run.target and reviewed.vars_override
            assert reviewed.selected_ids == ('model.demo.orders', TEST_ID) and reviewed.indirect_selection == 'empty'
            assert not reviewed.full_refresh and not reviewed.store_failures and not reviewed.defer
            assert not app.runs.busy and len(app.runs.records) == 1 and not session.history
            await pilot.press('escape')
    finally:
        if source.con is not None:
            execute_sql(source, f"DROP TABLE {relation}")
