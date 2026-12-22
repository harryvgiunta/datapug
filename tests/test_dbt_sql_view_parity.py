"""dbt view and SQL view report matching column diagnostics and completions when backed by catalog metadata."""
from __future__ import annotations

import asyncio

import pytest
from textual.widgets import OptionList

from datapug.completion.engine import complete
from datapug_dbt.dbt_analysis import analyze_file, analyze_native_sql, documentation_projection
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug.engine import refresh_source_schema
from datapug.sql import ColumnDef, PgVisibility, SchemaContext, TableDef
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_authoring import DbtProblems
from datapug_dbt.tui.dbt_completion import complete_dbt_sql
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import manifest, node, project, put
from tests.test_dbt_workspace import open_home, select


def _schema_for(dialect: str) -> tuple[SchemaContext, str, str]:
    cols = (
        ColumnDef("order_id", "integer"),
        ColumnDef("customer_id", "integer"),
        ColumnDef("amount", "numeric" if dialect == "postgres" else "double" if dialect == "duckdb" else "real"),
    )
    if dialect == "postgres":
        table = TableDef('"analytics"."stg_orders"', columns=cols)
        vis = PgVisibility(
            database="warehouse",
            search_path=("analytics", "public"),
            complete_tables=frozenset({table.name}),
        )
        return SchemaContext((table,), default_schema="analytics", pg_visibility=vis, dialect="postgres"), '"warehouse"."analytics"."stg_orders"', "warehouse"
    if dialect == "duckdb":
        table = TableDef('"main"."stg_orders"', columns=cols)
        return SchemaContext((table,), default_schema="main", dialect="duckdb"), '"memory"."main"."stg_orders"', ""
    table = TableDef('"stg_orders"', columns=cols)
    return SchemaContext((table,), default_schema="main", dialect="sqlite"), '"main"."stg_orders"', ""


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite"])
def test_dbt_view_matches_sql_view_for_incomplete_upstream_model(tmp_path, dialect):
    home = project(tmp_path)
    # Upstream model uses opaque Jinja so static SQL projection cannot prove its schema,
    # while YAML only documents one column. The materialized relation in manifest.json
    # matches the authored upstream model and exists in the live catalog.
    stg_sql = (
        "{% if is_incremental() %}\n"
        "SELECT * FROM {{ source('raw', 'orders') }}\n"
        "{% else %}\n"
        "SELECT {{ custom_macro() }} FROM {{ source('raw', 'orders') }}\n"
        "{% endif %}\n"
    )
    put(home, "models/stg_orders.sql", stg_sql)
    put(home, "models/schema.yml", (
        "version: 2\n"
        "models:\n"
        "  - name: stg_orders\n"
        "    columns:\n"
        "      - name: order_id\n"
        "        description: Primary order key\n"
    ))
    mart_dbt = (
        "{{ config(materialized='view') }}\n"
        "SELECT o.order_id, o.nonexistent_col\n"
        "FROM {{ ref('stg_orders') }} AS o\n"
    )
    put(home, "models/mart_orders.sql", mart_dbt)

    schema, rel_name, database = _schema_for(dialect)
    extra = {"raw_code": stg_sql}
    if database:
        extra["database"] = database
    manifest(home, {
        "model.demo.stg_orders": node("stg_orders", relation=rel_name, **extra),
        "model.demo.mart_orders": node("mart_orders", relation='"analytics"."mart_orders"'),
    })
    index = DbtIndex(DbtFiles(home), {}, dialect=dialect)

    dbt_res = analyze_file(index, "models/mart_orders.sql", mart_dbt, dialect, schema)
    mart_sql = f"SELECT o.order_id, o.nonexistent_col\nFROM {rel_name} AS o\n"
    sql_res = analyze_native_sql(mart_sql, dialect, schema, index=index, path="models/mart_orders.sql")

    dbt_errors = [d.message for d in dbt_res.diagnostics if d.severity == "error"]
    sql_errors = [d.message for d in sql_res.diagnostics if d.severity == "error"]
    assert dbt_errors == sql_errors == ["Column 'nonexistent_col' is not in the known input schema for 'o'."]

    # Completion in dbt view offers all physical warehouse columns, not just the 1 documented YAML field.
    marked = "SELECT o.| FROM {{ ref('stg_orders') }} AS o"
    before, after = marked.split("|")
    dbt_comp = complete_dbt_sql(index, before + after, len(before), schema, dialect=dialect, manual=True)
    assert dbt_comp is not None
    dbt_cols = {item.label for item in dbt_comp.items if item.kind == "column"}

    sql_marked = f"SELECT o.| FROM {rel_name} AS o"
    sb, sa = sql_marked.split("|")
    sql_comp = complete(sb + sa, len(sb), schema, dialect=dialect, manual=True)
    sql_cols = {item.label for item in sql_comp.items if item.kind == "column"}
    assert dbt_cols == sql_cols == {"o.order_id", "o.customer_id", "o.amount"}

    # Catalog fallback on an incomplete .sql model must NOT authorize replacing SELECT *.
    star_res = analyze_file(index, "models/mart_orders.sql", "SELECT * FROM {{ ref('stg_orders') }}", dialect, schema)
    assert star_res.stars and star_res.stars[0].replacement == ""

    # documentation_projection must stay authored-only (never invent catalog columns for .sql models).
    doc_fields, doc_complete = documentation_projection(index, index.for_path("models/stg_orders.sql")[0], dialect, schema)
    assert not doc_complete and not doc_fields


def test_authored_projection_wins_when_complete_and_edited_incomplete_avoids_false_errors(tmp_path):
    home = project(tmp_path)
    # 1. Complete static projection overrides a stale warehouse table.
    old_sql = "SELECT 1 AS order_id, 2 AS legacy_col\n"
    new_sql = "SELECT 1 AS order_id, 2 AS fresh_col\n"
    put(home, "models/stg_orders.sql", new_sql)
    put(home, "models/mart.sql", "SELECT o.fresh_col, o.legacy_col FROM {{ ref('stg_orders') }} AS o\n")
    schema, rel_name, database = _schema_for("postgres")
    manifest(home, {
        "model.demo.stg_orders": node("stg_orders", relation=rel_name, database=database, raw_code=old_sql),
    })
    index = DbtIndex(DbtFiles(home), {}, dialect="postgres")
    res = analyze_file(index, "models/mart.sql",
                       "SELECT o.fresh_col, o.legacy_col FROM {{ ref('stg_orders') }} AS o\n",
                       "postgres", schema)
    errors = [d.message for d in res.diagnostics if d.severity == "error"]
    assert errors == ["Column 'legacy_col' is not in the known input schema for 'o'."]

    marked = "SELECT o.| FROM {{ ref('stg_orders') }} AS o"
    before, after = marked.split("|")
    comp = complete_dbt_sql(index, before + after, len(before), schema, dialect="postgres", manual=True)
    assert comp is not None
    assert {item.label for item in comp.items if item.kind == "column"} == {"o.order_id", "o.fresh_col"}

    # 2. Incomplete upstream model modified since manifest avoids false missing-column errors.
    edited_opaque = "{% if is_incremental() %}SELECT {{ macro_v2() }} FROM raw.orders{% endif %}\n"
    put(home, "models/stg_orders.sql", edited_opaque)
    index2 = DbtIndex(DbtFiles(home), {}, dialect="postgres")
    res2 = analyze_file(index2, "models/mart.sql",
                        "SELECT o.brand_new_col FROM {{ ref('stg_orders') }} AS o\n",
                        "postgres", schema)
    assert not [d for d in res2.diagnostics if d.severity == "error"]


def test_dynamic_schema_source_uses_manifest_relation_for_diagnostics_and_completion(tmp_path):
    home = project(tmp_path)
    put(home, "models/sources.yml", (
        "version: 2\n"
        "sources:\n"
        "  - name: raw\n"
        "    schema: \"{{ target.schema }}\"\n"
        "    tables:\n"
        "      - name: orders\n"
    ))
    schema, rel_name, database = _schema_for("postgres")
    manifest(home, {
        "model.demo.anchor": node("anchor", relation='"warehouse"."analytics"."anchor"', database=database),
    }, sources={
        "source.demo.raw.orders": {
            "unique_id": "source.demo.raw.orders",
            "resource_type": "source",
            "package_name": "demo",
            "source_name": "raw",
            "name": "orders",
            "database": database,
            "schema": "analytics",
            "relation_name": rel_name,
            "config": {"enabled": True},
        },
    })
    put(home, "models/anchor.sql", "select 1 as id")
    index = DbtIndex(DbtFiles(home), {}, dialect="postgres")
    query = "SELECT s.order_id, s.missing_field FROM {{ source('raw', 'orders') }} AS s\n"
    res = analyze_file(index, "models/check.sql", query, "postgres", schema)
    assert [d.message for d in res.diagnostics if d.severity == "error"] == [
        "Column 'missing_field' is not in the known input schema for 's'."
    ]
    marked = "SELECT s.| FROM {{ source('raw', 'orders') }} AS s"
    before, after = marked.split("|")
    comp = complete_dbt_sql(index, before + after, len(before), schema, dialect="postgres", manual=True)
    assert comp is not None
    assert {item.label for item in comp.items if item.kind == "column"} == {"s.order_id", "s.customer_id", "s.amount"}


def test_templated_dbt_model_with_var_set_and_incremental_reports_missing_columns(tmp_path):
    home = project(tmp_path)
    stg_sql = "SELECT {{ custom_macro() }} FROM raw.orders\n"
    put(home, "models/stg_orders.sql", stg_sql)
    put(home, "models/extras.sql", "SELECT 1 AS order_id, 'vip' AS extra_flag\n")
    schema, rel_name, database = _schema_for("postgres")
    mart_table = TableDef(
        '"analytics"."mart_orders"',
        columns=(ColumnDef("order_id", "integer"), ColumnDef("updated_at", "timestamp")),
    )
    schema = SchemaContext(
        (*schema.tables, mart_table),
        default_schema="analytics",
        pg_visibility=PgVisibility(
            database="warehouse",
            search_path=("analytics", "public"),
            complete_tables=frozenset({*schema.pg_visibility.complete_tables, mart_table.name}),
        ),
        dialect="postgres",
    )
    mart_sql = (
        "{{ config(materialized='incremental') }}\n"
        "{% set min_amt = 10 %}\n"
        "SELECT o.order_id, o.bad_col\n"
        "FROM {{ ref('stg_orders') }} AS o\n"
        "WHERE o.amount > {{ var('min_amount', min_amt) }}\n"
        "  AND o.order_id != '{{ var(\"skip_id\") }}'\n"
        "{% if is_incremental() %}\n"
        "  AND o.bad_inc_col > (SELECT max(updated_at) FROM {{ this }})\n"
        "{% endif %}\n"
    )
    put(home, "models/mart_orders.sql", mart_sql)
    manifest(home, {
        "model.demo.stg_orders": node("stg_orders", relation=rel_name, database=database, raw_code=stg_sql),
        "model.demo.extras": node("extras", relation='"warehouse"."analytics"."extras"', database=database),
        "model.demo.mart_orders": node(
            "mart_orders",
            relation='"warehouse"."analytics"."mart_orders"',
            database=database,
            raw_code=mart_sql,
        ),
    })
    index = DbtIndex(DbtFiles(home), {}, dialect="postgres")
    res = analyze_file(index, "models/mart_orders.sql", mart_sql, "postgres", schema)
    errors = [(mart_sql[d.start:d.end], d.message) for d in res.diagnostics if d.severity == "error"]
    assert ("bad_col", "Column 'bad_col' is not in the known input schema for 'o'.") in errors
    assert ("bad_inc_col", "Column 'bad_inc_col' is not in the known input schema for 'o'.") in errors
    assert not any("updated_at" in msg for _, msg in errors)

    # A column supplied by a conditional JOIN arm must NOT be falsely flagged.
    conditional = (
        "SELECT extra_flag\n"
        "FROM {{ ref('stg_orders') }} AS o\n"
        "{% if include_extras %}\n"
        "JOIN {{ ref('extras') }} AS e ON e.order_id = o.order_id\n"
        "{% endif %}\n"
    )
    cond_res = analyze_file(index, "models/cond.sql", conditional, "postgres", schema)
    assert not [d for d in cond_res.diagnostics if d.severity == "error"]

    # Dynamic FROM macros must not produce false syntax or column errors.
    dynamic_from = "SELECT a.col FROM {{ pick_table() }} AS a\n"
    dyn_res = analyze_file(index, "models/dyn.sql", dynamic_from, "postgres", schema)
    assert not [d for d in dyn_res.diagnostics if d.severity == "error"]


def test_tui_dbt_view_and_sql_view_have_identical_column_diagnostics_and_completion(tmp_path, parquet_source):
    parquet_source.con.execute("CREATE TABLE main.stg_orders AS SELECT 1 AS order_id, 42 AS customer_id, 9.5 AS amount")
    refresh_source_schema(parquet_source)

    home = project(tmp_path)
    stg_sql = "{% if is_incremental() %}SELECT 1 AS order_id{% else %}SELECT {{ dynamic_cols() }} FROM data{% endif %}\n"
    mart_dbt = (
        "{{ config(materialized='view') }}\n"
        "SELECT o.order_id, o.missing_col\n"
        "FROM {{ ref('stg_orders') }} AS o\n"
    )
    put(home, "models/stg_orders.sql", stg_sql)
    put(home, "models/mart_orders.sql", mart_dbt)
    manifest(home, {
        "model.demo.stg_orders": node("stg_orders", relation='"memory"."main"."stg_orders"', raw_code=stg_sql),
        "model.demo.mart_orders": node("mart_orders", relation='"memory"."main"."mart_orders"', raw_code=mart_dbt),
    })

    async def exercise():
        session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
        app = DataPugApp(session)
        async with app.run_test(size=(150, 48)) as pilot:
            tree = await open_home(app, pilot, root=home)
            await select(tree, pilot, ("file", "models/mart_orders.sql"))
            await feedback_ready(app, pilot)
            assert app.editor.dbt_template

            # In dbt view, missing_col is ALREADY caught without switching to SQL view!
            dbt_diags = [d.message for d in app.query_one(DbtProblems).diagnostics if d.severity == "error"]
            assert dbt_diags == ["Column 'missing_col' is not in the known input schema for 'o'."]

            # Autocomplete in dbt view offers all warehouse columns of stg_orders.
            completion = app.dbt_authoring.complete(
                "SELECT o. FROM {{ ref('stg_orders') }} AS o", len("SELECT o."), manual=True,
            )
            assert completion is not None
            assert {item.label for item in completion.items if item.kind == "column"} == {
                "o.order_id", "o.customer_id", "o.amount",
            }

            # Switch to SQL view and confirm identical missing-column diagnostic.
            app.action_dbt(to_dbt=False)
            await feedback_ready(app, pilot)
            assert not app.editor.dbt_template
            sql_diags = [d.message for d in app.query_one(DbtProblems).diagnostics if d.severity == "error"]
            assert sql_diags == dbt_diags

            # Problems panel lists the diagnostic in both views.
            app.action_dbt_problems()
            await pilot.pause()
            listing = app.query_one("#dbt-problems-list", OptionList)
            prompts = [str(listing.get_option_at_index(i).prompt) for i in range(listing.option_count)]
            assert any("missing_col" in prompt for prompt in prompts)

    asyncio.run(exercise())
