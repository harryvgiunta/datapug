"""Preview must select the authored CTE, not a different compiled query."""
import asyncio
import os
from uuid import uuid4

import pytest

from datapug.dbt import DbtError
from datapug.dbt_preview import dbt_preview_query


def test_preview_keeps_compiled_dependencies_and_quoted_cte_identity():
    source = ('{{ config(materialized="view") }}\n'
              'WITH "Recent Orders" (id) AS (SELECT * FROM {{ ref("orders") }}),\n'
              'filtered AS (SELECT id FROM "Recent Orders" WHERE id > 3)\n'
              'SELECT * FROM filtered;')
    compiled = ('WITH __dbt__cte__orders AS (SELECT 4),\n'
                '"Recent Orders" (id) AS (SELECT * FROM __dbt__cte__orders),\n'
                'filtered AS (SELECT id FROM "Recent Orders" WHERE id > 3)\n'
                'SELECT * FROM filtered;')
    query, label = dbt_preview_query(compiled, "postgres", source=source, caret=source.index('ref('))
    assert query == compiled[:compiled.rindex("SELECT")] + 'SELECT * FROM "Recent Orders"'
    assert label == 'CTE "Recent Orders"'


def test_preview_refuses_nested_or_missing_cte_binding():
    source = "WITH outer_cte AS (WITH inner_cte AS (SELECT 1) SELECT * FROM inner_cte) SELECT * FROM outer_cte"
    with pytest.raises(DbtError, match="top-level CTE"):
        dbt_preview_query(source, "postgres", source=source, caret=source.index("inner_cte"))
    with pytest.raises(DbtError, match="cannot be matched"):
        dbt_preview_query("SELECT 1", "postgres", source=source, caret=source.index("outer_cte"))


@pytest.mark.parametrize("compiled", [
    "WITH changed AS (DELETE FROM t RETURNING id) SELECT * FROM changed",
    "SELECT 1; DROP TABLE t",
])
def test_preview_refuses_mutating_ctes_and_extra_statements(compiled):
    with pytest.raises(DbtError, match="requires"):
        dbt_preview_query(compiled, "postgres", source=compiled, caret=None)


@pytest.mark.postgres
def test_postgres_dbt_build_and_preview_exact_model(tmp_path, monkeypatch):
    dsn = os.environ.get("DATAPUG_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DATAPUG_TEST_POSTGRES_DSN to exercise the PostgreSQL dbt adapter")
    import psycopg
    from psycopg import sql

    from datapug.dbt_files import file_revision
    from datapug.dbt_profiles import DbtTargetSettings
    from datapug.dbt_run import prepare_dbt_run
    from datapug.dbt_setup import _profile

    root = tmp_path / "project"
    (root / "models").mkdir(parents=True)
    (root / "dbt_project.yml").write_text(
        "name: demo\nversion: '1.0.0'\nconfig-version: 2\nprofile: demo\n", encoding="utf-8")
    model = "models/demo.sql"
    source = "select 42 as answer\n"
    (root / model).write_bytes(source.encode())
    (root / "models/unrelated.sql").write_text("select 99 as answer\n", encoding="utf-8")
    (tmp_path / "profiles.yml").write_text(_profile("postgres", "demo"), encoding="utf-8")
    settings = DbtTargetSettings(str(tmp_path))
    schema = "datapug_dbt_" + uuid4().hex
    params = psycopg.conninfo.conninfo_to_dict(dsn)

    async def build_and_preview():
        def run(command, **options):
            return prepare_dbt_run(str(root), model, file_revision(source), settings, command, **options)

        built = await run("build").execute()
        assert built.exit_code == 0, built.message
        assert [(node.unique_id, node.status) for node in built.nodes] == [("model.demo.demo", "success")]
        query, _ = dbt_preview_query(f'SELECT answer FROM "{schema}".demo', "postgres", source=source, caret=None)
        result = await run("show", preview_sql=query, limit=1).execute()
        assert result.exit_code == 0 and result.preview_available, result.message
        assert result.preview == ({"answer": 42},)

    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as control:
        for name, value in {"DBT_PG_HOST": control.info.host, "DBT_PG_PORT": str(control.info.port),
                            "DBT_PG_USER": control.info.user, "DBT_PG_DATABASE": control.info.dbname,
                            "DBT_ENV_SECRET_PG_PASSWORD": params.get("password", os.environ.get("PGPASSWORD", "")),
                            "DBT_PG_SSLMODE": params.get("sslmode", "prefer"), "DBT_PG_SCHEMA": schema}.items():
            monkeypatch.setenv(name, value)
        control.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            asyncio.run(asyncio.wait_for(build_and_preview(), timeout=60))
        finally:
            control.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
