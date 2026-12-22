"""Author, build, investigate, and fix a new project against native PostgreSQL."""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import sys
from importlib.metadata import version
from uuid import uuid4

import psycopg
import pytest
import yaml
from psycopg import sql
from textual.widgets import Button, DataTable, Input, OptionList, Static, Tree
from textual.widgets.text_area import Selection

from datapug.engine import add_postgres_source, close_source
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtRunOptionsForm
from datapug_dbt.tui.dbt_investigation import InvestigationScreen
from datapug_dbt.tui.dbt_setup import DbtSetupScreen
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_investigation import click_run_node, completed_run
from tests.test_dbt_workspace import select, tree_node
from tests.test_intellisense_typing import Trace
from tests.test_native_tui import async_test


MODEL = "models/workflow_row_count.sql"
MODEL_ID = "model.workflow.workflow_row_count"
STAGING_ID = "model.workflow.stg_records"
TEST_ID = "test.workflow.valid_row_count"


@pytest.fixture
def developer_database(tmp_path, monkeypatch):
    dsn = os.environ.get("DATAPUG_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DATAPUG_TEST_POSTGRES_DSN to an isolated PostgreSQL bootstrap database")
    tag = uuid4().hex
    role, upstream, dev = (prefix + tag for prefix in ("wf_role_", "wf_raw_", "wf_dev_"))
    user, raw, output = map(sql.Identifier, (role, upstream, dev))
    table = sql.Identifier(upstream, "events")
    password = secrets.token_urlsafe(32)

    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as control:
        with control.transaction():
            control.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEROLE NOCREATEDB "
                                    "NOREPLICATION NOBYPASSRLS NOINHERIT").format(user, sql.Literal(password)))
            control.execute(sql.SQL("CREATE SCHEMA {}").format(raw))
            control.execute(sql.SQL("CREATE SCHEMA {}").format(output))
            control.execute(sql.SQL("CREATE TABLE {} (id integer PRIMARY KEY)").format(table))
            control.execute(sql.SQL("INSERT INTO {} SELECT generate_series(1, 37)").format(table))
            control.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(raw, user))
            control.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, user))
            control.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(output, user))
        try:
            # Do not let external dbt configuration, selectors or libpq session options
            # change which project, roles or relations are built in the subprocess.
            for key in tuple(os.environ):
                if key.startswith(("DBT_", "PG")) or key == "DATAPUG_TEST_POSTGRES_DSN":
                    monkeypatch.delenv(key)
            profiles = tmp_path / "private-profiles"
            profiles.mkdir()
            info = control.info
            sslmode = info.get_parameters().get("sslmode", "prefer")
            for key, value in {"DBT_PG_HOST": info.host, "DBT_PG_PORT": str(info.port),
                               "DBT_PG_DATABASE": info.dbname, "DBT_PG_SSLMODE": sslmode,
                               "DBT_PG_SCHEMA": dev, "DBT_PG_USER": role,
                               "DBT_ENV_SECRET_PG_PASSWORD": password, "DBT_PROFILES_DIR": str(profiles),
                               "VIRTUAL_ENV": sys.prefix}.items():
                monkeypatch.setenv(key, value)
            source = add_postgres_source("workflow-dev", host=info.host, port=info.port, database=info.dbname,
                                         sslmode=sslmode, user=role, password=password, schema=dev)
            try:
                assert source.con.execute("""
                    SELECT current_user, current_schema(), rolsuper, rolcreaterole, rolcreatedb, rolreplication,
                           rolbypassrls, has_database_privilege(current_database(), 'CREATE'),
                           has_schema_privilege(%s, 'CREATE'), has_schema_privilege(%s, 'CREATE'),
                           has_table_privilege(%s, 'SELECT'), has_table_privilege(%s, 'INSERT')
                    FROM pg_catalog.pg_roles WHERE rolname = current_user
                """, (upstream, dev, table.as_string(control), table.as_string(control))).fetchone() == (
                    role, dev, False, False, False, False, False, False, False, True, True, False)
                yield source, upstream, profiles
            finally:
                close_source(source)
        finally:
            # Provision and retire each set atomically, only after its CREATE succeeded.
            with control.transaction():
                control.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(output))
                control.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(raw))
                control.execute(sql.SQL("DROP ROLE {}").format(user))


async def create_project(app, pilot, root, upstream):
    app.action_new_dbt_project()
    await pilot.pause()
    wizard = app.screen
    assert isinstance(wizard, DbtSetupScreen)
    wizard.query_one("#dbt-setup-directory", Input).value = str(root)
    wizard.query_one("#dbt-setup-name", Input).value = "workflow"
    assert not root.exists()
    assert await pilot.click("#dbt-setup-create")
    await pilot.pause()
    assert isinstance(app.screen, AIProviderScreen)
    await pilot.press("escape")
    assert app.screen is app.screen_stack[0] and app.editor.has_focus and not app.editor.text
    assert app.session.dbt_enabled and app.session.dbt_project_dir == str(root)
    assert app._dbt_file is None and not list(root.rglob("*.sql"))
    # Author the workflow's fixtures explicitly: new projects contain no models or tests.
    for path, text in (
        ("models/sources.yml", yaml.safe_dump({"version": 2, "sources": [
            {"name": "raw_input", "schema": upstream, "tables": [{"name": "events"}]},
        ]})),
        ("models/stg_records.sql", "select * from {{ source('raw_input', 'events') }}\n"),
        (MODEL, "select count(*) as row_count from {{ ref('stg_records') }}\n"),
        ("tests/valid_row_count.sql", "select count(*) as failing_count from {{ ref('workflow_row_count') }} "
         "having count(*) <> 1 or count(row_count) <> 1 or min(row_count) < 0\n"),
    ):
        app.create_dbt_file(str(root), path, text, model=path.startswith("models/") and path.endswith(".sql"),
                            folder=None, reviewed_path=None)


async def build_project(app, pilot, root, expected_status):
    previous = app.runs.records[0].id if app.runs.records else None
    app.action_dbt_selection()
    await pilot.pause()
    assert app.screen is app.screen_stack[0]
    options = app.runs_panel.query_one(DbtRunOptionsForm)
    options.query_one("#dbt-run-options-select", Input).value = "package:workflow"
    assert await pilot.click("#dbt-run-options-preview")
    async with asyncio.timeout(60):
        await app.workers.wait_for_complete()
    assert options.reviewed is not None, options.query_one("#dbt-message", Static).content
    directory = options.reviewed.artifact_dir
    assert directory.is_relative_to(root)
    assert await pilot.click("#dbt-run-options-run")
    record = await completed_run(app, pilot, previous=previous, timeout=60)
    expected_exit = 0 if expected_status == "pass" else 1
    assert record.exit_code == expected_exit and record.status == ("success" if not expected_exit else "failed")
    assert record.status in str(app.runs_panel.query_one("#runs-summary", Static).content).lower()
    manifest, results = (json.loads((directory / file).read_text(encoding="utf-8"))
                         for file in ("manifest.json", "run_results.json"))
    meta = manifest["metadata"]
    assert meta["adapter_type"] == "postgres" and meta["dbt_version"] == version("dbt-core")
    invocation = meta["invocation_id"]
    assert invocation and results["metadata"]["invocation_id"] == invocation
    assert [results["args"][key] for key in ("which", "profile", "target")] == ["build", "workflow", "dev"]
    rows = {row["unique_id"]: row for row in results["results"]}
    assert {key: row["status"] for key, row in rows.items()} == {
        MODEL_ID: "success", STAGING_ID: "success", TEST_ID: expected_status}
    assert {key: node.status for key, node in record.nodes.items()} == {key: row["status"] for key, row in rows.items()}
    assert rows[TEST_ID]["failures"] == (expected_status == "fail")
    assert manifest["nodes"][MODEL_ID]["raw_code"].rstrip() == (root / MODEL).read_text("utf-8").rstrip()
    assert manifest["nodes"][TEST_ID]["depends_on"]["nodes"] == [MODEL_ID]
    return record, invocation


@pytest.mark.postgres
@async_test
async def test_postgres_wizard_ref_failure_investigation_and_rebuild(tmp_path, developer_database):
    source, upstream, profiles = developer_database
    root = tmp_path / "warehouse"
    session = Session({source.id: source}, data_dir=tmp_path / "workspace")
    app = DataPugApp(session)
    async with app.run_test(size=(138, 48)) as pilot:
        await create_project(app, pilot, root, upstream)
        template = root / "profiles.yml.example"
        output = yaml.safe_load(template.read_bytes())["workflow"]["outputs"]["dev"]
        assert "env_var('DBT_PG_HOST')" in output["host"]
        shutil.copyfile(template, profiles / "profiles.yml")
        assert not (root / "profiles.yml").exists()
        tree = app.query_one("#dbt-tree", Tree)
        # Each file creation supersedes the preceding exclusive explorer refresh.
        async with asyncio.timeout(5):
            while tree_node(tree.root, ("file", MODEL)) is None:
                await pilot.pause(.01)
        await select(tree, pilot, ("file", MODEL))
        await feedback_ready(app, pilot)
        editor = app.editor
        editor.focus()
        editor.selection = Selection((0, 0), editor.document.end)
        trace = Trace(app, pilot)
        await trace.type("select id as row_count from {{ ref('stg_rec")
        await trace.choose("stg_records")
        broken = editor.text
        assert broken.startswith("select id as row_count from {{ ref('stg_records') }}")
        async with asyncio.timeout(5):
            while (root / MODEL).read_text("utf-8") != broken:
                await pilot.pause(.05)

        report, first = await build_project(app, pilot, root, "fail")
        await click_run_node(app, pilot, TEST_ID)
        nodes = app.runs_panel.query_one("#runs-nodes", OptionList)
        assert nodes.get_option_at_index(nodes.highlighted).id == TEST_ID
        assert await pilot.click("#runs-investigate")
        await pilot.pause()
        investigation = app.screen
        assert isinstance(investigation, InvestigationScreen)
        assert investigation.evidence.invocation == first and investigation.evidence.failures == 1
        assert not investigation.query_one("#invest-fresh", Button).disabled, investigation.query_one("#invest-status", Static).content
        assert await pilot.click("#invest-fresh")
        async with asyncio.timeout(10):
            while investigation._busy:
                await pilot.pause(.03)
        sample = investigation.sample
        assert sample is not None, investigation.query_one("#invest-status", Static).content
        assert sample.columns == ("failing_count",) and sample.rows == ((37,),)
        await pilot.resize_terminal(80, 24)
        grid = investigation.query_one("#invest-rows", DataTable)
        grid.scroll_visible(animate=False)
        await pilot.pause()
        # A populated, clipped or covered table isn't evidence the terminal user can see the row.
        x = grid.region.x + grid.render_line(1).text.index("37")
        y = grid.region.y + 1
        assert 0 <= x < 79 and 0 <= y < 24 and investigation.get_widget_at(x, y)[0] is grid
        await pilot.resize_terminal(138, 48)
        await pilot.press("escape")
        assert app.screen is app.screen_stack[0] and app.runs_panel.is_on_screen
        await click_run_node(app, pilot, TEST_ID, control=True)
        await pilot.pause()
        assert app._dbt_file is None and "workflow_row_count" in editor.text
        await click_run_node(app, pilot, TEST_ID)
        app.runs_panel.query_one("#runs-nodes").focus()
        await pilot.press("enter")
        assert editor.text == (root / "tests/valid_row_count.sql").read_text("utf-8")

        await select(tree, pilot, ("file", MODEL))
        assert editor.text == broken
        editor.focus()
        start = len("select ")
        editor.selection = Selection((0, start), (0, start + len("id")))
        await pilot.press(*"count(*)")
        fixed = broken.replace("select id", "select count(*)", 1)
        assert editor.text == fixed
        async with asyncio.timeout(5):
            while (root / MODEL).read_text("utf-8") != fixed:
                await pilot.pause(.05)
        rebuilt, second = await build_project(app, pilot, root, "pass")
        assert second != first and not session.history
        assert [item.id for item in app.runs.records] == [rebuilt.id, report.id]
        summary = sql.Identifier(source.default_schema, "workflow_row_count")
        assert source.con.execute(sql.SQL("SELECT row_count FROM {}").format(summary)).fetchall() == [(37,)]
