"""Evidence-bound dbt bundles, without providers, database execution or disk publication."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from datapug.ai.dbt_workflow import DbtWorkflow
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFile, file_revision
from datapug.sql import ColumnDef, ForeignKey, IndexDef, SchemaContext, TableDef


def put(home, path, text):
    target = home / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="")
    return target


class Context:
    """Only the context's read/guard boundary; all project indexing/analysis is real."""
    def __init__(self, home, tables=(), dialect="postgres"):
        self.yaml = SimpleNamespace(home=str(home))
        self.source_id = "test"
        self.source = SimpleNamespace(dialect=dialect, datasets={t.name: {"columns": t.columns} for t in tables})
        self.sample_rows = 20
        self.revoked = ""
        self.idle = False
        self.schema_allowed = True
        self.samples_allowed = False
        self.refreshes = 0
        self.samples = []
        self.session = SimpleNamespace(schema=SchemaContext(tables=tables, dialect=dialect,
                                                           default_schema="main" if dialect != "postgres" else "public"),
            dbt_sources_path="models/sources.yml", dbt_target_settings=lambda *args: None,
            reload_schema=self.refresh)

    def refresh(self, source):
        assert source is self.source
        self.refreshes += 1

    def _project_error(self):
        return self.revoked or ("Provider is idle" if self.idle else None)

    def _workspace_error(self):
        return self.revoked or None

    def _read_permission_error(self, name):
        return "Permission disabled" if (name == "schema" and not self.schema_allowed or
                                         name == "sample_rows" and not self.samples_allowed) else None

    def _schema(self, args):
        return {"tables": list(self.source.datasets)}

    async def _sample(self, table, limit, columns):
        return {"columns": columns, "rows": self.samples[:limit]}


def workflow(tmp_path, files=None, tables=(), dialect="postgres"):
    home = tmp_path / "project"
    put(home, "dbt_project.yml", "name: demo\nversion: '1'\nconfig-version: 2\nmodel-paths: [models]\n")
    for path, text in (files or {}).items():
        put(home, path, text)
    context = Context(home, tables, dialect)
    flow = DbtWorkflow(context, lambda project, path: project.read(path, missing=True))
    return home, context, flow


def model(name, columns=("id",), deps=(), *, action="create", layer="staging", **extra):
    return {"kind": "model", "path": f"models/{name}.sql", "action": action, "name": name,
            "layer": layer, "grain": "one row per " + columns[0], "keys": [columns[0]],
            "materialization": "view", "depends_on": list(deps), "columns": list(columns),
            "schema_path": "models/schema.yml", "warnings": [], **extra}


def plan(*models, existing_yaml=False, sources=()):
    files = [*models, {"kind": "properties", "path": "models/schema.yml",
                       "action": "modify" if existing_yaml else "create"}]
    for source in sources:
        if not any(f["path"] == source["path"] for f in files):
            files.append({"kind": "source", "path": source["path"], "action": "create"})
    return {"files": files, "sources": list(sources)}


def properties(name, columns=("id",), extra=None):
    records = [{"name": col, **({"tests": ["not_null", "unique"]} if i == 0 else {})}
               for i, col in enumerate(columns)]
    for col, tests in (extra or {}).items():
        next(item for item in records if item["name"] == col).setdefault("tests", []).extend(tests)
    return {"kind": "properties", "model": name, "columns": records}


async def discover(flow, *, refresh=False):
    receipt = await flow.call("discover_dbt_project", {})
    assert receipt["read_only"]
    for path in flow._inventory:
        offset = 0
        while True:
            receipt = await flow.call("read_dbt_project", {"path": path, "offset": offset})
            offset = receipt["next_offset"]
            if offset is None:
                break
    if refresh:
        await flow.call("refresh_dbt_schema", {})


async def set_plan(flow, data):
    return await flow.call("plan_dbt_workflow", {"plan": json.dumps(data)})


async def stage(flow, *ops):
    return await flow.call("stage_dbt_workflow", {"edits": json.dumps(ops)})


def new(name, sql):
    return {"kind": "model", "path": f"models/{name}.sql", "sql": sql}


def edit(name, old, new):
    return {"kind": "model", "path": f"models/{name}.sql", "edits": [{"old_text": old, "new_text": new}]}


def test_greenfield_customer_usage_multiple_layers_no_writes(tmp_path):
    tables = (TableDef("raw.customers", columns=(ColumnDef("id", "integer"), ColumnDef("account_tier", "text"))),
              TableDef("raw.usage", columns=(ColumnDef("id", "integer"), ColumnDef("customer_id", "integer"),
                                             ColumnDef("units", "integer"))))
    home, ctx, flow = workflow(tmp_path, tables=tables)
    sources = [{"path": "models/sources.yml", "schema": "raw", "table": name, "catalog": "raw." + name}
               for name in ("customers", "usage")]
    async def scenario():
        await discover(flow, refresh=True)
        receipt = await set_plan(flow, plan(model("stg_customers", ("id", "account_tier"), ("source:raw.customers",)),
            model("stg_usage", ("id", "customer_id", "units"), ("source:raw.usage",)),
            model("customer_usage", ("id", "total_units"), ("stg_customers", "stg_usage"), layer="mart"), sources=sources))
        assert receipt["planned"] and not flow.drafts
        ops = [{"kind": "source", "schema": "raw", "table": name, "columns": [{"name": c.name, "data_type": c.type}
                for c in tables[i].columns]} for i, name in enumerate(("customers", "usage"))]
        ops += [new("stg_customers", "select id, account_tier from {{ source('raw', 'customers') }}\n"),
                new("stg_usage", "select id, customer_id, units from {{ source('raw', 'usage') }}\n"),
                new("customer_usage", "select c.id, sum(u.units) as total_units from {{ ref('stg_customers') }} c "
                    "left join {{ ref('stg_usage') }} u on u.customer_id = c.id group by c.id\n"),
                properties("stg_customers", ("id", "account_tier")),
                properties("stg_usage", ("id", "customer_id", "units"), {"customer_id": [
                    {"relationships": {"to": "ref('stg_customers')", "field": "id"}}]}),
                properties("customer_usage", ("id", "total_units"))]
        await stage(flow, *ops)
        proposal = flow.proposal()
        assert [d.path for d in proposal.dbt_drafts if d.new_model] == list(flow.model_paths)
        assert len(proposal.dbt_drafts) == 5 and flow.validate_replacement(proposal) is None
        assert "relationships" in flow.drafts["models/schema.yml"].text
        assert (await stage(flow, *ops))["idempotent"]
        assert flow.proposal() == proposal
        assert not (home / "models").exists() and ctx.refreshes == 1
    asyncio.run(scenario())


def test_brownfield_new_columns_propagate_without_losing_yaml_or_config(tmp_path):
    files = {"models/raw_accounts.sql": "select 1 as id, 'paid' as account_tier, 'us' as billing_region\n",
             "models/stg_accounts.sql": "-- Keep this comment\n{{ config(materialized='view', tags=['finance']) }}\n"
                                        "select id from {{ ref('raw_accounts') }}\n",
             "models/dim_accounts.sql": "select id from {{ ref('stg_accounts') }}\n",
             "models/schema.yml": "version: 2\n# Keep YAML note\nmodels:\n  - name: stg_accounts\n"
                                  "    description: Keep this description\n    meta: {owner: finance}\n"
                                  "    columns:\n      - name: id\n        tests: [not_null, unique]\n"}
    home, _, flow = workflow(tmp_path, files)
    cols = ("id", "account_tier", "billing_region")
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("stg_accounts", cols, ("raw_accounts",), action="modify"),
                                 model("dim_accounts", cols, ("stg_accounts",), action="modify", layer="mart"), existing_yaml=True))
        await stage(flow, edit("stg_accounts", "select id", "select id, account_tier, billing_region"),
                    edit("dim_accounts", "select id", "select id, account_tier, billing_region"),
                    properties("stg_accounts", cols), properties("dim_accounts", cols))
        proposal = flow.proposal()
        assert flow.brownfield and len(proposal.dbt_drafts) == 3
        assert flow.drafts["models/stg_accounts.sql"].text.startswith(files["models/stg_accounts.sql"].split("select")[0])
        assert "# Keep YAML note" in flow.drafts["models/schema.yml"].text
        assert "description: Keep this description" in flow.drafts["models/schema.yml"].text
        assert "meta: {owner: finance}" in flow.drafts["models/schema.yml"].text
        assert (home / "models/stg_accounts.sql").read_text() == files["models/stg_accounts.sql"]
    asyncio.run(scenario())


def test_test_account_filter_refactor_preserves_relationships(tmp_path):
    files = {"models/accounts.sql": "select 1 as id, false as is_test\n",
             "models/usage.sql": "select 1 as id, 1 as account_id\n",
             "models/active_accounts.sql": "select id, is_test from {{ ref('accounts') }} where id > 0\n",
             "models/account_usage.sql": "select u.id, u.account_id from {{ ref('usage') }} u "
                                         "join {{ ref('active_accounts') }} a on u.account_id = a.id\n"}
    _, _, flow = workflow(tmp_path, files)
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("active_accounts", ("id", "is_test"), ("accounts",), action="modify"),
                                 model("account_usage", ("id", "account_id"), ("usage", "active_accounts"), action="modify")))
        await stage(flow, edit("active_accounts", "where id > 0", "where not is_test"),
                    edit("account_usage", "select u.id", "select u.id"), properties("active_accounts", ("id", "is_test")),
                    properties("account_usage", ("id", "account_id"), {"account_id": [
                        {"relationships": {"arguments": {"to": "ref('active_accounts')", "field": "id"}}}]}))
        assert "where not is_test" in flow.drafts["models/active_accounts.sql"].text
        assert "relationships" in flow.drafts["models/schema.yml"].text
        assert flow.proposal() is not None
    asyncio.run(scenario())


@pytest.mark.parametrize("sql,deps,error", [
    ("select missing as id from {{ ref('base') }}", ["base"], "evidence|column"),
    ("select id from {{ ref('absent') }}", [], "unresolved"),
    ("select {{ absent_macro() }} as id", [], "macro"),
    ("select id from invented_schema.invented_table", [], "partial|evidence|column"),
    ("select * from {{ ref('base') }}", ["base"], "SELECT"),
    ("select id from {{ ref(var('name')) }}", [], "dynamic"),
])
def test_unknown_sql_and_new_stars_are_never_authorized(tmp_path, sql, deps, error):
    _, _, flow = workflow(tmp_path, {"models/base.sql": "select 1 as id\n"})
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("result", deps=deps)))
        with pytest.raises(DbtError, match=error):
            await stage(flow, new("result", sql), properties("result"))
        assert not flow.drafts
        with pytest.raises(DbtError, match="failed"):
            flow.proposal()
    asyncio.run(scenario())


@pytest.mark.parametrize("models,error", [
    ([model("a", deps=["b"]), model("b", deps=["a"])], "cycle"),
    ([model("a", deps=["missing"])], "Unresolved"),
])
def test_plan_rejects_cycles_and_dangling_dependencies(tmp_path, models, error):
    _, _, flow = workflow(tmp_path)
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match=error):
            await set_plan(flow, plan(*models))
        assert flow.plan is None and not flow.drafts
    asyncio.run(scenario())


def test_stage_requires_plan_and_topological_order_and_properties(tmp_path):
    _, _, flow = workflow(tmp_path)
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match="plan"):
            await stage(flow, new("a", "select 1 as id"))
        await set_plan(flow, plan(model("b", deps=["a"]), model("a")))
        with pytest.raises(DbtError, match="upstream"):
            await stage(flow, new("b", "select id from {{ ref('a') }}"))
        await stage(flow, new("a", "select 1 as id"), new("b", "select id from {{ ref('a') }}"))
        with pytest.raises(DbtError, match="coverage"):
            flow.proposal()
        await stage(flow, properties("a"), properties("b"))
        assert flow.model_paths == ("models/a.sql", "models/b.sql")
        assert flow.proposal() is not None
    asyncio.run(scenario())


@pytest.mark.parametrize("mutation", ["addition", "disk", "schema", "grant", "workspace"])
def test_apply_revalidates_inventory_evidence_and_permissions(tmp_path, mutation):
    home, ctx, flow = workflow(tmp_path)
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("a")))
        await stage(flow, new("a", "select 1 as id"), properties("a"))
        proposal = flow.proposal()
        ctx.idle = True
        assert flow.validate_replacement(proposal) is None
        if mutation == "addition":
            put(home, "models/unrelated.sql", "select 2 as id\n")
        elif mutation == "disk":
            put(home, "dbt_project.yml", "name: changed\n")
        elif mutation == "schema":
            ctx.session.schema = SchemaContext(tables=(TableDef("new_table"),))
        elif mutation == "grant":
            ctx.schema_allowed = False
        else:
            ctx.revoked = "Workspace replaced"
        assert flow.validate_replacement(proposal)
    asyncio.run(scenario())


def test_publication_rebase_and_bounded_reviewable_repairs(tmp_path):
    home, ctx, flow = workflow(tmp_path)
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("a")))
        await stage(flow, new("a", "select 1 as id\n"), properties("a"))
        proposal = flow.proposal()
        for draft in proposal.dbt_drafts:
            put(home, draft.path, draft.text)
            flow.record_publication(draft.path, DbtFile(draft.text, file_revision(draft.text)))
            assert flow.validate_replacement(proposal) is None
        flow.publication_complete(proposal)
        assert not flow.drafts and "published" in flow.summary()
        for round_ in range(3):
            flow.begin_repair("Actual compile failure: expression needs correction")
            before = (home / "models/a.sql").read_text()
            await stage(flow, edit("a", before, f"select {round_ + 2} as id\n"), properties("a"))
            repair = flow.proposal()
            assert len(repair.dbt_drafts) == 1 and not repair.dbt_drafts[0].new_model
            for draft in repair.dbt_drafts:
                put(home, draft.path, draft.text)
                flow.record_publication(draft.path, DbtFile(draft.text, file_revision(draft.text)))
            flow.publication_complete(repair)
        with pytest.raises(DbtError, match="three"):
            flow.begin_repair("still failing")
    asyncio.run(scenario())


def test_incremental_localized_edit_preserves_entire_branch(tmp_path):
    prefix = "-- Keep history\n{{ config(materialized='incremental', unique_key='id', on_schema_change='append_new_columns') }}\n"
    branch = "{% if is_incremental() %}\nwhere id > (select max(id) from {{ this }})\n{% endif %}\n"
    original = prefix + "select id from {{ ref('raw_accounts') }}\n" + branch
    _, _, flow = workflow(tmp_path, {"models/raw_accounts.sql": "select 1 as id, 'paid' as account_tier\n",
                                   "models/accounts.sql": original})
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("accounts", ("id", "account_tier"), ("raw_accounts",), action="modify",
            materialization="incremental", warnings=["Incremental additions need full-refresh/backfill; preserve the id unique key."])))
        with pytest.raises(DbtError, match="incremental"):
            await stage(flow, edit("accounts", "where id >", "where id >="))
        await stage(flow, edit("accounts", "select id from", "select id, account_tier from"),
                    properties("accounts", ("id", "account_tier")))
        text = flow.drafts["models/accounts.sql"].text
        assert text.startswith(prefix) and text.endswith(branch)
        assert flow.proposal() and "full-refresh" in flow.summary()
    asyncio.run(scenario())


def test_hidden_drop_and_grain_change_rejected(tmp_path):
    _, _, flow = workflow(tmp_path, {"models/base.sql": "select 1 as id, 2 as amount\n",
                                   "models/a.sql": "select id, amount from {{ ref('base') }}\n"})
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match="removed"):
            await set_plan(flow, plan(model("a", deps=["base"], action="modify")))
        await set_plan(flow, plan(model("a", ("id", "amount"), ["base"], action="modify")))
        with pytest.raises(DbtError, match="grain"):
            await stage(flow, edit("a", "select id, amount", "select distinct id, amount"))
        with pytest.raises(DbtError, match="grain"):
            await stage(flow, edit("a", "select id, amount", "select max(id) as id, sum(amount) as amount"))
        assert not flow.drafts
    asyncio.run(scenario())


def test_live_schema_and_sampling_permission_and_cancellation_guards(tmp_path):
    _, ctx, flow = workflow(tmp_path, tables=(TableDef("anything", columns=(ColumnDef("id", "integer"),)),))
    async def scenario():
        await discover(flow)
        ctx.schema_allowed = False
        with pytest.raises(DbtError, match="disabled"):
            await flow.call("refresh_dbt_schema", {})
        assert ctx.refreshes == 0
        ctx.schema_allowed = True
        with pytest.raises(DbtError, match="disabled"):
            await flow.call("profile_dbt_table", {"table": "anything", "columns": ["id"]})
        ctx.samples_allowed = True
        entered = asyncio.Event()
        async def cancelled_sample(*args):
            entered.set()
            await asyncio.Event().wait()
        ctx._sample = cancelled_sample
        pending = asyncio.create_task(flow.call("profile_dbt_table", {"table": "anything", "columns": ["id"]}))
        await entered.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not flow._profiles and not flow._sample_used and not flow.drafts
        async def revoked_sample(*args):
            ctx.samples_allowed = False
            return {"columns": ["id"], "rows": [[1]]}
        ctx._sample = revoked_sample
        with pytest.raises(DbtError, match="disabled"):
            await flow.call("profile_dbt_table", {"table": "anything", "columns": ["id"]})
        assert not flow._profiles
    asyncio.run(scenario())


@pytest.mark.parametrize("dialect,catalog", [("postgres", "raw.accounts"), ("sqlite", "accounts"), ("duckdb", "data")])
def test_source_columns_require_live_evidence_and_native_identity(tmp_path, dialect, catalog):
    schema, table = catalog.split(".") if "." in catalog else ("main", catalog)
    _, ctx, flow = workflow(tmp_path, tables=(TableDef(catalog, columns=(ColumnDef("id", "integer"),)),), dialect=dialect)
    source = {"path": "models/sources.yml", "schema": schema, "table": table, "catalog": catalog}
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match="Refresh live"):
            await set_plan(flow, plan(model("a", deps=[f"source:{schema}.{table}"]), sources=[source]))
        await flow.call("refresh_dbt_schema", {})
        await set_plan(flow, plan(model("a", deps=[f"source:{schema}.{table}"]), sources=[source]))
        with pytest.raises(DbtError, match="Source columns"):
            await stage(flow, {"kind": "source", "schema": schema, "table": table, "columns": [{"name": "invented"}]})
        await stage(flow, {"kind": "source", "schema": schema, "table": table, "columns": [{"name": "id"}]},
                    new("a", f"select id from {{{{ source('{schema}', '{table}') }}}}"), properties("a"))
        assert flow.proposal()
    asyncio.run(scenario())


def test_sampled_accepted_values_are_assertions_not_exhaustive_evidence(tmp_path):
    table = TableDef("raw.accounts", columns=(ColumnDef("id", "integer"), ColumnDef("tier", "text")))
    _, ctx, flow = workflow(tmp_path, tables=(table,))
    ctx.samples_allowed = True
    ctx.samples = [["free"], ["paid"]]
    source = {"path": "models/sources.yml", "schema": "raw", "table": "accounts", "catalog": table.name}
    async def scenario():
        await discover(flow, refresh=True)
        receipt = await flow.call("profile_dbt_table", {"table": table.name, "columns": ["tier"], "limit": 2})
        assert receipt["exhaustive_values"] is False
        await set_plan(flow, plan(model("a", ("id", "tier"), ["source:raw.accounts"],
            warnings=["Sampled accepted_values is non-exhaustive; review domain assumptions."]), sources=[source]))
        await stage(flow, {"kind": "source", "schema": "raw", "table": "accounts", "columns": [{"name": "id"}, {"name": "tier"}]},
            new("a", "select id, tier from {{ source('raw', 'accounts') }}"),
            properties("a", ("id", "tier"), {"tier": [{"accepted_values": {"arguments": {"values": ["free", "paid"]}}}]}))
        assert flow.proposal()
        merged = yaml.safe_load(flow.drafts["models/schema.yml"].text)
        assert merged["models"][0]["columns"][1]["tests"][0]["accepted_values"]["arguments"]["values"] == ["free", "paid"]
    asyncio.run(scenario())


def test_tampered_or_incomplete_properties_cannot_publish(tmp_path):
    _, _, flow = workflow(tmp_path)
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("a", ("id", "value"))))
        with pytest.raises(DbtError, match="every planned"):
            await stage(flow, new("a", "select 1 as id, 2 as value"), properties("a"))
        assert not flow.drafts
        await stage(flow, new("a", "select 1 as id, 2 as value"), properties("a", ("id", "value")))
        proposal = flow.proposal()
        changed = replace(proposal.dbt_drafts[-1], text="select 1 as invented")
        assert flow.validate_replacement(replace(proposal, dbt_drafts=(changed,)))
    asyncio.run(scenario())


def test_metadata_profile_reports_unknown_nullability_and_observed_watermarks(tmp_path):
    table = TableDef("raw.events", columns=(ColumnDef("id", "integer"), ColumnDef("status", "text"),
                    ColumnDef("created_at", "timestamp")),
                    foreign_keys=(ForeignKey(("id",), "raw.accounts", ("id",)),),
                    indexes=(IndexDef("events_pkey", "btree", ("id",), unique=True, primary=True),))
    _, ctx, flow = workflow(tmp_path, tables=(table,))
    ctx.samples_allowed = True
    ctx.samples = [[1, "new", "2026-01-01"], [2, None, "2026-01-02"]]
    async def scenario():
        await discover(flow, refresh=True)
        metadata = await flow.call("inspect_dbt_table", {"table": table.name})
        assert metadata["columns_complete"]
        assert metadata["items"][0]["nullable"] == "unknown"
        assert any(item["kind"] == "foreign_key" and item["target_table"] == "raw.accounts" for item in metadata["items"])
        assert any(item["kind"] == "index" and item["primary"] for item in metadata["items"])
        profile = await flow.call("profile_dbt_table", {"table": table.name, "columns": ["id", "status", "created_at"]})
        assert profile["items"][1]["null_count"] == 1
        assert profile["items"][1]["observed_values"] == ["new"]
        assert profile["items"][2]["timestamp_watermark"] == {"min": "2026-01-01", "max": "2026-01-02"}
        assert ["id"] in profile["candidate_keys"] and not profile["proof_of_uniqueness"]
    asyncio.run(scenario())


def test_omitted_downstream_models_are_rejected_before_staging(tmp_path):
    _, _, flow = workflow(tmp_path, {"models/a.sql": "select 1 as id\n",
                                   "models/b.sql": "select id from {{ ref('a') }}\n"})
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match="downstream"):
            await set_plan(flow, plan(model("a", action="modify")))
        assert flow.plan is None and not flow.drafts
    asyncio.run(scenario())


def test_dirty_candidate_buffer_cannot_be_overwritten(tmp_path):
    home, ctx, _ = workflow(tmp_path, {"models/a.sql": "select 1 as id\n"})
    def reader(project, path):
        before = project.read(path, missing=True)
        return replace(before, text="select 2 as id\n") if path == "models/a.sql" else before
    flow = DbtWorkflow(ctx, reader)
    async def scenario():
        await discover(flow)
        with pytest.raises(DbtError, match="unsaved"):
            await set_plan(flow, plan(model("a", action="modify")))
        assert (home / "models/a.sql").read_text() == "select 1 as id\n"
    asyncio.run(scenario())


def test_non_null_join_and_timestamp_contract_is_separate_from_grain(tmp_path):
    _, _, flow = workflow(tmp_path)
    columns = ("usage_id", "customer_id", "occurred_at")
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("customers"), model("usage", columns, ["customers"],
            non_null=["customer_id", "occurred_at"])))
        await stage(flow, new("customers", "select 1 as id"),
            new("usage", "select 1 as usage_id, id as customer_id, timestamp '2026-01-01' as occurred_at "
                         "from {{ ref('customers') }}"), properties("customers"),
            properties("usage", columns, {"customer_id": ["not_null", {"relationships": {"to": "ref('customers')", "field": "id"}}],
                                           "occurred_at": ["not_null"]}))
        assert flow.proposal()
        report = flow.summary({"parse": "passed"})
        assert "added not_null(occurred_at)" in report and "added relationships(customer_id)" in report
        assert "| 2 | models/usage.sql | Created |" in report
        assert "Parse: passed" in report and "not-run / not-run / not-run" in report
    asyncio.run(scenario())


def test_existing_custom_tests_and_non_key_nullability_are_preserved(tmp_path):
    original = ("version: 2\n# Keep custom assertions\nmodels:\n  - name: events\n"
                "    description: Authored by the owner\n    meta: {team: billing}\n    columns:\n"
                "      - name: id\n        tests:\n          - not_null\n"
                "          - custom_pkg.sensible:\n              threshold: 0\n"
                "      - name: occurred_at\n        tests: [not_null]\n")
    _, _, flow = workflow(tmp_path, {"models/events.sql": "select 1 as id, timestamp '2026-01-01' as occurred_at\n",
                                   "models/schema.yml": original})
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("events", ("id", "occurred_at"), action="modify"), existing_yaml=True))
        await stage(flow, edit("events", "select 1", "select 2"), properties("events", ("id", "occurred_at")))
        text = flow.drafts["models/schema.yml"].text
        for snippet in ("# Keep custom assertions", "description: Authored by the owner", "meta: {team: billing}",
                        "          - custom_pkg.sensible:\n              threshold: 0\n",
                        "      - name: occurred_at\n        tests: [not_null]"):
            assert snippet in text
        assert flow.proposal() and "added unique(id)" in flow.summary()
    asyncio.run(scenario())


def test_summary_does_not_claim_unchanged_files_were_published(tmp_path):
    schema = "version: 2\nmodels:\n  - name: a\n    columns:\n      - name: id\n        tests: [not_null, unique]\n"
    _, _, flow = workflow(tmp_path, {"models/a.sql": "select 1 as id\n", "models/schema.yml": schema})
    async def scenario():
        await discover(flow)
        await set_plan(flow, plan(model("a", action="modify"), existing_yaml=True))
        await stage(flow, edit("a", "select 1", "select 1"), properties("a"))
        assert flow.proposal() is None
        report = flow.summary()
        assert "Unchanged" in report and "Modified" not in report and "published" not in report
    asyncio.run(scenario())


def test_profile_pagination_uses_captured_sample_without_rereading(tmp_path):
    table = TableDef("raw.events", columns=(ColumnDef("id", "integer"),))
    _, ctx, flow = workflow(tmp_path, tables=(table,))
    ctx.samples_allowed = True
    ctx.samples = [[1], [2]]
    async def scenario():
        await discover(flow)
        first = await flow.call("profile_dbt_table", {"table": table.name, "columns": ["id"]})
        ctx.samples = [[999]]
        second = await flow.call("profile_dbt_table", {"table": table.name, "columns": ["id"], "offset": 0})
        assert second["cached"] and second["items"] == first["items"]
        assert second["sample_rows"] == 2
    asyncio.run(scenario())