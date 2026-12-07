"""SQLite dbt catalog visibility, explicit model builds, and removable project bookmarks."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from textual.widgets import Input, OptionList, Select, TabbedContent, Tree

from datapug.ai.context import AIContext
from datapug.dbt_edits import DbtDraft
from datapug.dbt_files import DbtFile, DbtFiles
from datapug.sql import relation_name
from datapug.tui import app as app_module
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtRemoveProjectScreen
from datapug.tui.dbt_setup import DbtSetupScreen
from datapug.tui.session import Session
from datapug.tui.setup_guide import ExampleProject
from tests.toolbar_support import choose_run_mode


def sqlite_project(parent: Path, name: str = "shop") -> Path:
    home = parent / name
    (home / "models").mkdir(parents=True)
    (home / "dbt_project.yml").write_text(yaml.safe_dump({
        "name": name, "version": "1.0", "config-version": 2, "profile": name,
        "model-paths": ["models"], "models": {name: {"+materialized": "table"}},
    }), encoding="utf-8")
    (home / "profiles.yml").write_text(yaml.safe_dump({name: {"target": "dev", "outputs": {"dev": {
        "type": "sqlite", "database": name, "schema": "main", "threads": 1,
        "schemas_and_paths": {"main": "shop.sqlite3"}, "schema_directory": ".",
    }}}}), encoding="utf-8")
    with closing(sqlite3.connect(home / "shop.sqlite3")) as con:
        con.execute("create table customer (customer_id integer primary key, name text)")
        con.execute("insert into customer values (1, 'private fixture value')")
        con.commit()
    return home


async def source_action(app, pilot, action):
    picker = app.query_one("#source-select", Select)
    await pilot.pause()
    picker.focus()
    await pilot.press("enter")
    assert picker.expanded
    options = picker.query_one(OptionList)
    options.highlighted = next(i for i, (_, value) in enumerate(picker._options)
                               if getattr(value, "value", None) == action)
    await pilot.press("enter")
    await pilot.pause()


def tree_relations(app):
    return {node.data["name"] for node in app.query_one("#schema-tree", Tree).root.children
            if node.data and node.data.get("kind") == "dataset"}


async def settle_catalog(app, pilot):
    async with asyncio.timeout(5):
        while not app._destination_resolved:
            await pilot.pause(.01)
    await pilot.pause()


def test_existing_project_schema_refresh_and_ai_metadata(tmp_path):
    home = sqlite_project(tmp_path)
    database = home / "shop.sqlite3"
    before = database.read_bytes()
    session = Session(dbt_root=home, data_dir=tmp_path / "state")
    app = DataPugApp(session)
    customer = relation_name("main", "customer")
    added = relation_name("main", "new_customer")

    async def scenario():
        async with app.run_test(size=(110, 36)) as pilot:
            await app.workers.wait_for_complete()
            app.query_one("#explorer-tabs", TabbedContent).active = "tab-schema"
            await pilot.pause()
            tree = app.query_one("#schema-tree", Tree)
            assert tree.is_on_screen and tree_relations(app) == {customer}
            tree.root.children[0].expand()
            await pilot.pause()
            assert {node.data["name"] for node in tree.root.children[0].children
                    if node.data and node.data.get("kind") == "column"} == {"customer_id", "name"}
            assert session.dialect == app.editor.dialect == "sqlite"
            assert not session.source_connected() and session.source.con is None
            assert database.read_bytes() == before and not (home / "target").exists()
            context = AIContext(session, session.active_id, "select customer_id from main.customer")
            metadata = context._schema({"table": customer})
            assert metadata["dialect"] == "sqlite" and not metadata["connected"]
            assert [column["name"] for column in metadata["tables"][0]["columns"]] == ["customer_id", "name"]
            assert "private fixture value" not in str(metadata)
            assert "may be stale" in metadata["metadata_cache_info"]

            with closing(sqlite3.connect(database)) as con:
                con.execute("create table new_customer (id integer, email text)")
            assert await pilot.click("#refresh-schema")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert tree_relations(app) == {customer, added}
            assert session.schema.table_by_name(added, dialect="sqlite") is not None
            with closing(sqlite3.connect(database)) as con:
                con.execute("drop table new_customer")
            assert await pilot.click("#refresh-schema")
            await app.workers.wait_for_complete()
            assert tree_relations(app) == {customer}
            assert not session.history and not app.runs.records

    asyncio.run(scenario())


def test_schema_read_cannot_publish_into_another_project_or_disabled_workspace(tmp_path, monkeypatch):
    first = sqlite_project(tmp_path, "first")
    second = sqlite_project(tmp_path, "second")
    with closing(sqlite3.connect(second / "shop.sqlite3")) as con:
        con.execute("create table second_only (id integer)")
    session = Session(dbt_root=first, data_dir=tmp_path / "state")
    app = DataPugApp(session)
    entered, release = threading.Event(), threading.Event()
    original = app_module.read_sqlite_catalog

    def delayed(root, target):
        catalog = original(root, target)
        if root == first and not release.is_set():
            entered.set()
            assert release.wait(5), "The test did not release the catalog reader"
        return catalog

    monkeypatch.setattr(app_module, "read_sqlite_catalog", delayed)

    async def scenario():
        async with app.run_test(size=(110, 36)) as pilot:
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                key = app.link_new_dbt_project(None, str(second))
                assert key and app.select_source(key)
            finally:
                release.set()
            await settle_catalog(app, pilot)
            assert relation_name("main", "second_only") in tree_relations(app)
            assert session.dbt_project_dir == str(second)
            assert app.set_dbt_enabled(False)
            await pilot.pause()
            assert not session.source.datasets and not session.schema.tables
            assert app.set_dbt_enabled(True)
            await settle_catalog(app, pilot)
            assert relation_name("main", "second_only") in tree_relations(app)

    asyncio.run(scenario())


def test_source_menu_load_and_remove_keep_files_and_reopen_drafts(tmp_path):
    home = sqlite_project(tmp_path)
    state = tmp_path / "state"
    session = Session(dbt_root=home, data_dir=state)
    key = session.source_key()
    app = DataPugApp(session)
    originals = {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}
    draft = "select customer_id from main.customer"

    async def scenario():
        async with app.run_test(size=(110, 36)) as pilot:
            await app.workers.wait_for_complete()
            app.editor.load_text(draft)
            await pilot.pause()
            await source_action(app, pilot, "example-project")
            assert isinstance(app.screen, ExampleProject)
            assert await pilot.click("#example-sqlite")
            assert isinstance(app.screen, DbtSetupScreen)
            assert app.screen.query_one("#dbt-setup-directory", Input).has_focus
            await pilot.press("escape")
            assert app.screen is app.screen_stack[0] and app.editor.text == draft
            await source_action(app, pilot, "remove-project")
            assert isinstance(app.screen, DbtRemoveProjectScreen)
            await pilot.press("escape")
            assert session.source_key() == key and key in session.workspace["sources"]
            await source_action(app, pilot, "remove-project")
            assert await pilot.click("#dbt-remove-project")
            await app.workers.wait_for_complete()
            assert session.source_key() != key and key not in {value for _, value in session.source_options()}
            assert key not in session.workspace["sources"]
            assert any(page["source"] == key and page["document"] == draft for page in session.workspace["pages"])
            assert {path: path.read_bytes() for path in originals} == originals

        restored = Session(data_dir=state)
        assert key not in {value for _, value in restored.source_options()}
        reopened = DataPugApp(Session(dbt_root=home, data_dir=state))
        async with reopened.run_test(size=(110, 36)) as pilot:
            await reopened.workers.wait_for_complete()
            assert reopened.editor.text == draft and reopened.session.source_key() == key
            assert relation_name("main", "customer") in tree_relations(reopened)
            assert not reopened.session.history

    asyncio.run(scenario())


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
def test_applied_customer_model_appears_only_after_explicit_build(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.delenv("DBT_PROFILES_DIR", raising=False)
    home = sqlite_project(tmp_path)
    session = Session(dbt_root=home, data_dir=tmp_path / "state")
    app = DataPugApp(session)
    relative = "models/new_customers.sql"
    sql = "select customer_id, name from main.customer\n"
    relation = relation_name("main", "new_customers")

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            await app.workers.wait_for_complete()
            status = app._publish_dbt_edits(DbtFiles(home), [DbtDraft(relative, DbtFile("", ""), sql, new_model=True)])
            assert "Use Run Model" in status and (home / relative).read_text("utf-8") == sql
            assert relation not in tree_relations(app) and not app.runs.records
            with closing(sqlite3.connect(home / "shop.sqlite3")) as con:
                assert not con.execute("select name from sqlite_schema where name='new_customers'").fetchone()
            app.open_dbt_file(str(home), relative)
            await app.workers.wait_for_complete()
            await choose_run_mode(app, pilot, "dbt-run")
            assert await pilot.click("#run-query")
            await app.workers.wait_for_complete()
            assert app.runs.records and app.runs.records[0].status == "success", [r.messages for r in app.runs.records]
            await settle_catalog(app, pilot)
            assert relation in tree_relations(app)
            assert session.schema.table_by_name(relation, dialect="sqlite") is not None
            with closing(sqlite3.connect(home / "shop.sqlite3")) as con:
                assert con.execute("select type from sqlite_schema where name='new_customers'").fetchone() == ("table",)
                assert con.execute("select customer_id from new_customers").fetchall() == [(1,)]
            assert not session.source_connected() and not session.history

    asyncio.run(scenario())
