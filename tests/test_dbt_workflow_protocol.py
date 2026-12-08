"""Regressions for provider plan recovery, SQL identifier identity and live evidence prerequisites."""
from __future__ import annotations

import asyncio
from copy import deepcopy

import pytest
import yaml

from datapug.ai.dbt_workflow_contract import EDITS_SCHEMA, PLAN_SCHEMA, workflow_payload
from datapug.dbt import DbtError
from datapug.dbt_edits import save_dbt_drafts
from datapug.dbt_files import DbtFiles
from datapug.sql import ColumnDef, PgVisibility, SchemaContext, TableDef, relation_name
from tests.test_dbt_ai_workflow import discover, model, new, plan, properties, set_plan, stage, workflow


@pytest.mark.parametrize("fields", [{"models": ["a", "b"]}, {"model": "a"}, {"model": "a", "columns": ["id"]}])
def test_bad_properties_plan_identifies_exact_field_and_recovers(tmp_path, fields):
    home, _, flow = workflow(tmp_path)
    valid = plan(model("a"), model("b", deps=["a"]))
    invalid = deepcopy(valid)
    invalid["files"][2].update(fields)

    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError) as caught:
            await set_plan(flow, invalid)
        message = str(caught.value)
        assert "plan.files[2]" in message and next(iter(fields)) in message and "schema_path" in message
        assert flow.plan is None and not flow.drafts and not (home / "models").exists()
        with pytest.raises(DbtError, match="plan.files"):
            flow.proposal()
        await set_plan(flow, valid)
        await stage(flow, new("a", "select 1 as id"), new("b", "select id from {{ ref('a') }}"),
                    properties("a"), properties("b"))
        proposal = flow.proposal()
        assert proposal is not None
        assert {draft.path for draft in proposal.dbt_drafts} == {"models/a.sql", "models/b.sql", "models/schema.yml"}
        save_dbt_drafts(DbtFiles(home), proposal.dbt_drafts)
        assert {entry["name"] for entry in yaml.safe_load((home / "models/schema.yml").read_text())["models"]} == {"a", "b"}
    asyncio.run(scenario())


def test_duplicate_shared_yaml_is_actionable_not_silently_deduplicated(tmp_path):
    _, _, flow = workflow(tmp_path)
    data = plan(model("a"), model("b"))
    data["files"].append(dict(data["files"][-1]))
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match=r"plan.files\[3\].path duplicates models/schema.yml.*schema_path"):
            await set_plan(flow, data)
        assert flow.plan is None and not flow.drafts
    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["raw.customers", '"raw"."customers"', 'raw."customers"'])
def test_native_equivalent_table_names_refresh_once_and_publish_canonical_identity(tmp_path, name):
    canonical = relation_name("raw", "customers")
    _, ctx, flow = workflow(tmp_path, tables=(TableDef(canonical, columns=(ColumnDef("id", "integer"),)),))
    async def scenario():
        await discover(flow)
        result = await flow.call("inspect_dbt_table", {"table": name})
        assert result["table"] == canonical and result["columns_complete"] and result["refreshed_this_workflow"]
        assert result["items"][0]["name"] == "id" and ctx.refreshes == 1
        await flow.call("inspect_dbt_table", {"table": canonical, "offset": 0})
        await flow.call("refresh_dbt_schema", {})
        assert ctx.refreshes == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["customers", "raw.Customers", '"other"."customers"', "raw.customers; drop table customers"])
def test_names_do_not_guess_search_path_case_or_qualified_identity(tmp_path, name):
    canonical = relation_name("raw", "Customers")
    _, _, flow = workflow(tmp_path, tables=(TableDef(canonical, columns=(ColumnDef("id", "integer"),)),))
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match="unambiguous catalog binding"):
            await flow.call("inspect_dbt_table", {"table": name})
        assert not flow.drafts
    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["inspect", "plan", "profile", "refresh"])
def test_disconnected_cached_schema_cannot_become_live_evidence(tmp_path, operation):
    canonical = relation_name("raw", "customers")
    files = {"models/sources.yml": "version: 2\nsources: [{name: feed, schema: raw, tables: [{name: customers}]}]\n"}
    _, ctx, flow = workflow(tmp_path, files, (TableDef(canonical, columns=(ColumnDef("id", "integer"),)),))
    ctx.connected = False
    ctx.samples_allowed = True
    ctx.session.schema = SchemaContext(tables=ctx.session.schema.tables,
        pg_visibility=PgVisibility(search_path=(), bare_tables=frozenset(), database="warehouse", complete_tables=frozenset()))
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match="disconnected.*Reconnect"):
            if operation == "inspect":
                await flow.call("inspect_dbt_table", {"table": "raw.customers"})
            elif operation == "profile":
                await flow.call("profile_dbt_table", {"table": canonical, "columns": ["id"]})
            elif operation == "refresh":
                await flow.call("refresh_dbt_schema", {})
            else:
                await set_plan(flow, plan(model("a", deps=["source:feed.customers"])))
        assert ctx.refreshes == 0 and not flow._live_refreshed and flow.plan is None and not flow.drafts
        with pytest.raises(DbtError, match="disconnected"):
            flow.ensure_request_grants()  # The provider cannot burn the remaining rounds pretending cached data is live.
    asyncio.run(scenario())


@pytest.mark.parametrize("changed", ["disconnected", "replaced"])
def test_refreshed_evidence_is_revoked_when_connection_changes(tmp_path, changed):
    _, ctx, flow = workflow(tmp_path, tables=(TableDef("raw.customers", columns=(ColumnDef("id", "integer"),)),))
    async def scenario():
        await discover(flow)
        await flow.call("inspect_dbt_table", {"table": "raw.customers"})
        if changed == "disconnected":
            ctx.connected = False
        else:
            ctx.source.con = object()
        with pytest.raises(DbtError, match="disconnected|connection changed"):
            await set_plan(flow, plan(model("a")))
        assert flow.plan is None and not flow.drafts
    asyncio.run(scenario())


@pytest.mark.parametrize("payload,schema,path", [
    ('{"files":[]}', PLAN_SCHEMA, "plan"), ('[]', EDITS_SCHEMA, "edits"),
    ({"files": [{"kind": "properties", "path": "models/schema.yml", "action": "create", "models": []}]}, PLAN_SCHEMA, "plan.files[0]"),
    ({"files": [{"kind": "model", "path": "models/a.sql", "action": "create"}]}, PLAN_SCHEMA, "plan.files[0]"),
    ([{"kind": "model", "path": "models/a.sql", "sql": "select 1", "edits": []}], EDITS_SCHEMA, "edits[0]"),
    ([{"kind": "properties", "model": "a", "columns": [{"name": "id", "tests": "unique"}]}], EDITS_SCHEMA, "edits[0].columns[0].tests"),
])
def test_structured_contract_rejects_wrong_shapes_with_a_location(payload, schema, path):
    with pytest.raises(DbtError) as caught:
        workflow_payload(payload, schema, "plan" if schema is PLAN_SCHEMA else "edits")
    assert path in str(caught.value)


def test_json_structure_budget_stops_cycles_and_deep_values():
    circular = {}
    circular["files"] = [circular]
    with pytest.raises(DbtError, match="structure budget"):
        workflow_payload(circular, PLAN_SCHEMA, "plan")


def test_nine_model_warehouse_plan_shares_two_yaml_files_without_guessing(tmp_path):
    raw = {
        "customers": ("id", "created_at"),
        "usage_events": ("id", "customer_id", "units", "occurred_at"),
        "billing_events": ("id", "customer_id", "amount_cents"),
        "subscription_packs": ("id", "customer_id"),
    }
    tables = tuple(TableDef(relation_name("raw", name), columns=tuple(
        ColumnDef(column, "timestamp" if column.endswith("_at") else "integer") for column in columns))
        for name, columns in raw.items())
    source_text = "version: 2\r\nsources:\r\n- name: feed\r\n  schema: raw\r\n  tables:\r\n" + "".join(
        f"  - name: {name}\r\n" for name in raw)
    home, ctx, flow = workflow(tmp_path, {"models/sources.yml": source_text}, tables)
    models, operations = [], []
    for table, columns in raw.items():
        name = "stg_" + table
        models.append(model(name, columns, [f"source:feed.{table}"], schema_path="models/staging.yml"))
        operations.append(new(name, "select " + ", ".join("s." + c for c in columns) + f" from {{{{ source('feed', '{table}') }}}} as s"))
    marts = [
        ("dim_customers", ("id", "created_at"), ["stg_customers"],
         "select c.id, c.created_at from {{ ref('stg_customers') }} as c"),
        ("fct_usage_daily", ("customer_id", "usage_date", "units"), ["stg_usage_events"],
         "select u.customer_id, cast(u.occurred_at as date) as usage_date, sum(u.units) as units "
         "from {{ ref('stg_usage_events') }} as u group by u.customer_id, cast(u.occurred_at as date)"),
        ("fct_usage_summary", ("customer_id", "total_units"), ["fct_usage_daily"],
         "select d.customer_id, sum(d.units) as total_units from {{ ref('fct_usage_daily') }} as d group by d.customer_id"),
        ("fct_retention", ("id", "has_usage"), ["dim_customers", "fct_usage_summary"],
         "select c.id, coalesce(u.total_units, 0) > 0 as has_usage from {{ ref('dim_customers') }} as c "
         "left join {{ ref('fct_usage_summary') }} as u on u.customer_id = c.id"),
        ("fct_billing", ("id", "amount_cents", "pack_count"), ["dim_customers", "stg_billing_events", "stg_subscription_packs"],
         "with billing as (select b.customer_id, sum(b.amount_cents) as amount_cents from {{ ref('stg_billing_events') }} as b group by b.customer_id), "
         "packs as (select p.customer_id, count(p.id) as pack_count from {{ ref('stg_subscription_packs') }} as p group by p.customer_id) "
         "select c.id, coalesce(b.amount_cents, 0) as amount_cents, coalesce(p.pack_count, 0) as pack_count "
         "from {{ ref('dim_customers') }} as c left join billing as b on b.customer_id = c.id left join packs as p on p.customer_id = c.id"),
    ]
    for name, columns, dependencies, sql in marts:
        entry = model(name, columns, dependencies, layer="mart", schema_path="models/marts.yml")
        if name == "fct_usage_daily":
            entry["keys"] = ["customer_id", "usage_date"]
        models.append(entry)
        operations.append(new(name, sql))
    data = {"files": [*models, {"kind": "properties", "path": "models/staging.yml", "action": "create"},
                       {"kind": "properties", "path": "models/marts.yml", "action": "create"}], "sources": []}
    for entry in models:
        columns = [{"name": column, "tests": (["not_null", "unique"] if len(entry["keys"]) == 1 else ["not_null"])
                   if column in entry["keys"] else []} for column in entry["columns"]]
        operations.append({"kind": "properties", "model": entry["name"], "columns": columns})

    async def scenario():
        await discover(flow)
        await set_plan(flow, data)  # Existing source dependencies still force a live metadata capture.
        assert ctx.refreshes == 1 and len(flow.model_paths) == 9 and not flow.drafts
        await stage(flow, *operations)
        proposal = flow.proposal()
        assert proposal is not None
        assert len(proposal.dbt_drafts) == 11 and flow.validate_replacement(proposal) is None
        saved = save_dbt_drafts(DbtFiles(home), proposal.dbt_drafts)
        assert set(saved) == {entry["path"] for entry in data["files"]}
        assert (home / "models/sources.yml").read_bytes() == source_text.encode()
        names = {entry["name"] for path in ("models/staging.yml", "models/marts.yml")
                 for entry in yaml.safe_load((home / path).read_text())["models"]}
        assert names == {entry["name"] for entry in models}
        for draft in proposal.dbt_drafts:
            flow.record_publication(draft.path, saved[draft.path])
        flow.publication_complete(proposal)
        assert "fct_retention" in flow.summary() and "fct_billing" in flow.summary()
    asyncio.run(scenario())


def test_connection_replaced_during_catalog_refresh_cannot_publish_metadata(tmp_path):
    _, ctx, flow = workflow(tmp_path, tables=(TableDef("raw.customers", columns=(ColumnDef("id", "integer"),)),))
    def replace_connection(source):
        source.con = object()
    ctx.session.reload_schema = replace_connection
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match="connection changed during catalog refresh"):
            await flow.call("inspect_dbt_table", {"table": "raw.customers"})
        assert not flow._live_refreshed and not flow.drafts
    asyncio.run(scenario())


def test_daily_scenario_recovers_and_publishes_only_the_complete_batch(tmp_path):
    name, report = 'stg_subscriptions', 'daily_costs'
    source = {'path': 'models/sources.yml', 'schema': 'raw', 'table': 'packs', 'catalog': 'raw.packs'}
    table = TableDef('raw.packs', columns=(ColumnDef('id', 'text'), ColumnDef('ends', 'text'),
                                          ColumnDef('enabled', 'bigint')))
    home, _, flow = workflow(tmp_path, tables=(table,))
    staging = new(name, "select p.id, case when pg_input_is_valid(p.ends, 'timestamptz') then "
                       "p.ends::timestamptz end as ends_at, coalesce(p.enabled, 0) = 1 as active "
                       "from {{ source('raw', 'packs') }} as p")
    template = "{% set horizon = var('report_end', '2026-12-19') %}\n"
    sql = """with days as (
    select g.day::date as scenario_date from generate_series(current_date::timestamp,
        '{{ dbt.escape_single_quotes(horizon | string) }}'::timestamp, interval '1 day') as g(day)
), prices as (
    select v.plan_id, v.price from (values ('pro', 39::numeric), ('fleet', 100::numeric)) as v(plan_id, price)
), costs as (
    select d.scenario_date, count(s.id) filter (where s.active) as customers, sum(p.price) as amount
    from days as d left join {{ ref('stg_subscriptions') }} as s on s.ends_at::date > d.scenario_date
    left join prices as p on p.plan_id = s.id group by d.scenario_date
)
select c.scenario_date, c.customers, c.amount,
    row_number() over (order by c.amount, c.scenario_date) = 1 as lowest from costs as c"""
    mart = new(report, template + sql)
    stage_props = properties(name, ('id', 'ends_at', 'active'))
    for col, typ in zip(stage_props['columns'], ('text', 'timestamp with time zone', 'boolean')):
        col['data_type'] = typ
    mart_props = properties(report, ('scenario_date', 'customers', 'amount', 'lowest'))
    ops = [mart_props, mart, stage_props, staging, {'kind': 'source', 'schema': 'raw', 'table': 'packs',
                                                   'columns': [{'name': 'id'}]}]

    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model(report, tuple(c['name'] for c in mart_props['columns']), [name]),
                                  model(name, ('id', 'ends_at', 'active'), ['source:raw.packs']), sources=[source]))
        bad_date = new(report, (template + sql).replace("'{{ dbt.escape_single_quotes(horizon | string) }}'", '{{ horizon }}'))
        with pytest.raises(DbtError, match=r'edits\[1\].*daily_costs\.sql.*(?i:literal|quot)'):
            await stage(flow, ops[0], bad_date, *ops[2:])
        assert not flow.drafts and not (home / 'models').exists()
        stage_props['columns'][1]['data_type'] = 'timestamp without time zone'
        with pytest.raises(DbtError, match=r'edits\[2\].*stg_subscriptions.*ends_at\.data_type'):
            await stage(flow, *ops)
        assert not flow.drafts and not (home / 'models').exists()
        stage_props['columns'][1]['data_type'] = 'timestamp with time zone'
        receipt = await stage(flow, *ops)
        assert not receipt['missing_models'] and not receipt['missing_properties'] and not receipt['executed']
        proposal = flow.proposal()
        assert flow.validate_replacement(proposal) is None and not (home / 'models').exists()
        save_dbt_drafts(DbtFiles(home), proposal.dbt_drafts)
        assert (home / mart['path']).read_text() == mart['sql']
        assert (home / staging['path']).read_text() == staging['sql']
        docs = {m['name']: m['columns'] for m in yaml.safe_load((home / 'models/schema.yml').read_bytes())['models']}
        assert docs[name][1]['data_type'] == 'timestamp with time zone'
        assert docs[report][0]['tests'] == ['not_null', 'unique']
    asyncio.run(scenario())
