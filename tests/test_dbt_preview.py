"""Preview must select the authored CTE, not a different compiled query."""
import asyncio
import os
from uuid import uuid4

import pytest

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_preview import dbt_preview_query


def test_preview_keeps_compiled_dependencies_and_quoted_cte_identity():
    source = ('{{ config(materialized="view") }}\n'
              'WITH "Recent Orders" (id) AS (SELECT * FROM {{ ref("orders") }}),\n'
              'filtered AS (SELECT id FROM "Recent Orders" WHERE id > 3)\n'
              'SELECT * FROM filtered;')
    compiled = ('WITH __dbt__cte__orders AS (SELECT 4),\n'
                '"Recent Orders" (id) AS (SELECT * FROM __dbt__cte__orders),\n'
                'filtered AS (SELECT id FROM "Recent Orders" WHERE id > 3)\n'
                'SELECT * FROM filtered;')
    caret = source.index('ref(')
    query, label = dbt_preview_query(compiled, "postgres", source=source, selection=(caret, caret))
    assert 'filtered' not in query and label == 'CTE "Recent Orders"'
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(':memory:')) as con:
        assert con.execute(query).fetchall() == [(4,)]


def test_preview_refuses_nested_or_missing_cte_binding():
    source = "WITH outer_cte AS (WITH inner_cte AS (SELECT 1) SELECT * FROM inner_cte) SELECT * FROM outer_cte"
    with pytest.raises(DbtError, match="top-level CTE"):
        pos = source.index("inner_cte")
        dbt_preview_query(source, "postgres", source=source, selection=(pos, pos))
    with pytest.raises(DbtError, match="cannot be matched"):
        pos = source.index("outer_cte")
        dbt_preview_query("SELECT 1", "postgres", source=source, selection=(pos, pos))


@pytest.mark.parametrize("compiled", [
    "WITH changed AS (DELETE FROM t RETURNING id) SELECT * FROM changed",
    "SELECT 1; DROP TABLE t",
])
def test_preview_refuses_mutating_ctes_and_extra_statements(compiled):
    with pytest.raises(DbtError, match="requires"):
        dbt_preview_query(compiled, "postgres")


@pytest.mark.postgres
def test_postgres_dbt_build_and_preview_exact_model(tmp_path, monkeypatch):
    dsn = os.environ.get("DATAPUG_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DATAPUG_TEST_POSTGRES_DSN to exercise the PostgreSQL dbt adapter")
    import psycopg
    from psycopg import sql

    from datapug_dbt.dbt_files import file_revision
    from datapug_dbt.dbt_profiles import DbtTargetSettings
    from datapug_dbt.dbt_run import prepare_dbt_run
    from datapug_dbt.dbt_setup import _profile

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
        query, _ = dbt_preview_query(f'SELECT answer FROM "{schema}".demo', "postgres")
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


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
def test_sqlite_authored_model_scratch_and_test_preview_without_materialization(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    import yaml

    from datapug_dbt.dbt_profiles import DbtTargetSettings
    from datapug_dbt.dbt_run import prepare_dbt_query_preview
    from datapug_dbt.pagila_sqlite import SQLITE_UV_RUNTIME

    monkeypatch.setenv('UV_OFFLINE', '1')
    root = tmp_path / 'preview project'
    (root / 'models').mkdir(parents=True)
    (root / 'tests').mkdir()
    (root / 'dbt_project.yml').write_text(
        "name: preview_demo\nversion: '1.0.0'\nconfig-version: 2\nprofile: preview_demo\nvars: {minimum: 0}\n")
    (root / 'models/upstream.sql').write_text("select id from {{ source('raw', 'items') }}")
    (root / 'models/report.sql').write_text("{{ config(materialized='table') }} select -999 as id")
    (root / 'tests/check.sql').write_text("select id from {{ ref('upstream') }} where id < 0")
    (root / 'models/sources.yml').write_text(
        'version: 2\nsources:\n  - name: raw\n    schema: main\n    tables:\n      - name: items\n')
    outputs = {}
    for name, values in [('default', [(99,)]), ('selected', [(1,), (2,), (3,)])]:
        database = root / f'{name}.sqlite'
        with closing(sqlite3.connect(database)) as db:
            db.execute('create table items (id integer)')
            db.executemany('insert into items values (?)', values)
            db.execute('create table upstream as select * from items')
            db.commit()
        outputs[name] = {'type': 'sqlite', 'threads': 1, 'database': 'preview', 'schema': 'main',
                         'schemas_and_paths': {'main': database.as_posix()}, 'schema_directory': root.as_posix()}
    (root / 'profiles.yml').write_text(yaml.safe_dump({'preview_demo': {'target': 'default', 'outputs': outputs}}))
    settings = DbtTargetSettings(str(root), 'selected')

    async def preview():
        cases = [
            ('models/report.sql',
             "{{ config(materialized='table', pre_hook='delete from items') }} "
             "select a.id from {{ ref('upstream') }} a join {{ source('raw', 'items') }} b on a.id=b.id "
             "where a.id > {{ var('minimum') }} group by a.id having count(*) > 0 "
             "order by a.id limit 10; -- trailing comment", '{minimum: 1}', ({'id': 2}, {'id': 3})),
            ('', "with selected as (select id from main.items) "
             "select {{ 40 + 2 }} as answer, '{{ run_query(\"delete from items\") }}' as note, id "
             "from selected order by id limit 1 offset 1; -- trailing comment", '',
             ({'answer': 42, 'note': '{{ run_query("delete from items") }}', 'id': 2},)),
            ('tests/check.sql', "select id from {{ ref('upstream') }} where id > {{ var('minimum') }} order by id limit 0",
             '{minimum: 2}', ()),
        ]
        for path, query, overrides, expected in cases:
            run = prepare_dbt_query_preview(str(root), path, query, settings, runtime_path=SQLITE_UV_RUNTIME,
                                            vars_override=overrides, limit=2)
            result = await run.execute()
            assert result.exit_code == 0 and result.preview_available, result.message
            assert result.preview == expected

    asyncio.run(asyncio.wait_for(preview(), timeout=60))
    assert not (root / 'target').exists() and not (root / 'logs').exists()
    for name, expected in [('default', [(99,)]), ('selected', [(1,), (2,), (3,)])]:
        with closing(sqlite3.connect(root / f'{name}.sqlite')) as db:
            assert db.execute('select id from items order by id').fetchall() == expected
            assert db.execute('select id from upstream order by id').fetchall() == expected
            assert not db.execute("select name from sqlite_schema where name = 'report'").fetchall()
