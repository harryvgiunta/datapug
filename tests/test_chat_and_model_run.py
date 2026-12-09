"""Chat requests and materializing dbt commands stay bound to their reviewed targets."""
from __future__ import annotations

import asyncio
import json
import os
from threading import Event
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from textual.widgets import Input, OptionList, Select, Static, TextArea

from datapug.ai import client
from datapug.ai.dbt_yaml import DbtYamlTools
from datapug.dbt_run import DbtRun, DbtRunResult
from datapug.dbt_setup import _profile
from datapug.tui.dbt import DbtModelScreen, DbtRunOptionsForm
from tests.test_dbt_ai_yaml import project_app
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action, choose_run_mode


@async_test
async def test_chat_finishes_on_original_model_during_page_navigation(tmp_path, monkeypatch):
    home = project(tmp_path, model_path="transform")
    path = "transform/orders.sql"
    model = put(home, path, "select 10 as original_value\n")
    put(home, "transform/schema.yml", "version: 2\n")
    app = project_app(tmp_path, home)  # Auto-accept is enabled.
    started, release = Event(), Event()
    original_call = DbtYamlTools.call
    sent = []

    def delayed_read(self, name, args):
        started.set()
        assert release.wait(10)
        return original_call(self, name, args)

    async def provider(config, messages, tools, callback, **kwargs):
        sent.append(messages[0]["content"])
        if messages[-1]["content"] == "Revise this model":
            receipt = json.loads(await callback("read_dbt_yaml", {"path": "transform/schema.yml"}))
            assert "error" not in receipt
            answer = '```json\n{"kind":"dbt","edit_model":true}\n```\n```sql\nselect 11 as revised_value\n```'
        else:
            answer = "No further edits."
        messages.append({"role": "assistant", "content": answer})
        yield client.AIEvent("text", answer)

    monkeypatch.setattr(DbtYamlTools, "call", delayed_read)
    monkeypatch.setattr(client, "run_turn", provider)
    async with app.run_test(size=(156, 56)) as pilot:
        app.editor.load_text("select 'scratch only'")
        app.query_one("#page-name", Input).value = "Investigation"
        await pilot.pause()
        await choose_action(app, pilot, "open-ai")
        header = app.query_one("#ai-target", Static)
        assert "AI model: test" in str(header.content) and "Investigation" in str(header.content)
        assert "dbt model: none" in str(header.content)
        app.query_one("#ai-input", TextArea).load_text("Which page is this?")
        app.ai_panel.action_send()
        await app.workers.wait_for_complete()
        assert "Investigation" in sent[-1] and "scratch only" in sent[-1] and "original_value" not in sent[-1]
        await pilot.pause()  # Let the newly opened assistant finish laying out its controls.
        await pilot.click("#ai-open-model")
        assert isinstance(app.screen, DbtModelScreen)
        app.screen.query_one(OptionList).focus()
        await pilot.press("enter")
        await pilot.pause()
        origin = app._document_identity
        assert app.editor.text == model.read_text() and f"dbt model: {path}" in str(header.content)
        app.query_one("#ai-input", TextArea).load_text("Revise this model")
        app.ai_panel.action_send()
        chat = app.ai_panel.chat
        try:
            assert await asyncio.to_thread(started.wait, 5)
            assert app.session.busy and chat.worker
            app.action_new_query()
            assert app._document_identity != origin
            app.editor.load_text("select 'another page'")
        finally:
            release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        # Workspace chat stays open across page navigation; auto-accept does not clobber another page or disk.
        assert chat.status == "idle" and app.ai_panel.chat is chat and chat.proposal is not None, chat.status_text
        assert "original_value" in sent[-1] and path in sent[-1] and "scratch only" not in sent[-1]
        assert app.editor.text == "select 'another page'" and "original_value" in model.read_text()
        # Manual Apply writes the targeted dbt model without clobbering the unrelated active query page.
        assert await pilot.click("#ai-apply")
        await pilot.pause()
        assert model.read_text() == "select 11 as revised_value\n"
        assert app.editor.text == "select 'another page'"
        app.open_page(origin)
        await pilot.pause()
        assert app._document_identity == origin and app.editor.text == "select 11 as revised_value\n"
        app.query_one("#ai-input", TextArea).load_text("Summarize this revision")
        app.ai_panel.action_send()
        await app.workers.wait_for_complete()
        assert "revised_value" in sent[-1] and "original_value" not in sent[-1]
        assert not app.session.history


async def choose_run(app, pilot, scope):
    await pilot.pause()
    picker = app.query_one("#dbt-model-run", Select)
    picker.focus()
    await pilot.press("enter")
    assert picker.expanded
    menu = picker.query_one(OptionList)
    menu.highlighted = next(i for i, (_, value) in enumerate(picker._options) if value == scope)
    await pilot.press("enter")
    await pilot.pause()


@pytest.mark.parametrize(("before", "after"), [
    ("target: dev", "target: stage"), ("warehouse_dev", "warehouse_ops"),
    ("schema: scratch", "schema: public_"), ("project", "staging"),
])
@async_test
async def test_reviewed_selection_refuses_changed_target_or_project(tmp_path, monkeypatch, before, after):
    home = project(tmp_path, extra={"profile": "demo"})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(home))
    profile = ("demo:\n  target: dev\n  outputs:\n"
               "    dev: {type: postgres, host: warehouse_dev, dbname: analytics, schema: scratch}\n"
               "    stage: {type: postgres}\n")
    put(home, "profiles.yml", profile)
    path = "models/orders.sql"
    put(home, path, "select 1 as x\n")
    app = project_app(tmp_path, home)
    execute = AsyncMock(return_value=DbtRunResult(0))
    monkeypatch.setattr(DbtRun, "execute", execute)
    monkeypatch.setattr(DbtRun, "list_nodes", AsyncMock(return_value=(("model.demo.orders",), 1)))
    async with app.run_test(size=(134, 48)) as pilot:
        await app.workers.wait_for_complete()
        await choose_run(app, pilot, "run")
        assert app.runs_panel.query_one("#dbt-run-models", OptionList).get_option(path)
        await pilot.press("escape")
        assert not app.session.history and not (home / "target").exists()
        app.open_dbt_file(str(home), path)
        await app.workers.wait_for_complete()
        await pilot.pause()
        destination = app.query_one("#dbt-destination", Static)
        assert destination.is_on_screen and "demo / dev · database analytics · schema scratch" in str(destination.content)
        await choose_run(app, pilot, "selection")
        form = app.runs_panel.query_one(DbtRunOptionsForm)
        selector = form.query_one("#dbt-run-options-select", Input)
        selector.value = "path:" + path
        selector.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        summary = str(form.query_one("#dbt-run-options-summary", Static).content)
        assert "demo / dev · database analytics · schema scratch" in summary and path in summary
        if before == "project":
            config = home / "dbt_project.yml"
            config.write_text(config.read_text(encoding="utf-8") + f"models: {{demo: {{+schema: {after}}}}}\n", encoding="utf-8")
        else:
            put(home, "profiles.yml", profile.replace(before, after))
        assert await pilot.click("#dbt-run-options-run")
        await app.workers.wait_for_complete()
        execute.assert_not_awaited()
        assert not (home / "target").exists() and not (home / "logs").exists()


@async_test
async def test_model_picker_runs_selected_scope_and_repeats_after_cancellation(tmp_path, monkeypatch):
    home = project(tmp_path, extra={"profile": "demo"})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(home))
    put(home, "profiles.yml", "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, schema: scratch}\n")
    path = "models/nested/orders.sql"
    put(home, path, "select 1\n")
    put(home, "models/unrelated.sql", "select 2\n")
    app = project_app(tmp_path, home)
    started = asyncio.Event()
    plans = []

    async def execute(run, *args, **kwargs):
        plans.append(run)
        if len(plans) == 1:
            started.set()
            await asyncio.Event().wait()
        return DbtRunResult(0)

    monkeypatch.setattr(DbtRun, "execute", execute)
    async with app.run_test(size=(148, 44)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        await choose_run(app, pilot, "run-with-descendants")
        menu = app.runs_panel.query_one("#dbt-run-models", OptionList)
        menu.highlighted = menu.get_option_index(path)
        assert not plans and app.screen is app.screen_stack[0]
        menu.focus()
        await pilot.press("enter")
        await asyncio.wait_for(started.wait(), 5)
        assert plans[0].model_scope == "run-with-descendants" and plans[0].model_path == path
        first = app.runs.records[0]
        assert first.status == "running" and app.runs_panel.is_on_screen
        assert await pilot.click("#runs-cancel")
        await app.workers.wait_for_complete()
        assert app.runs.records[0].status == "cancelled"
        assert await pilot.click("#runs-rerun")
        await app.workers.wait_for_complete()
        assert len(plans) == 2 and plans[0] == plans[1]
        assert app.runs.records[0].id != first.id and app.runs.records[0].exit_code == 0
        await choose_run_mode(app, pilot, "dbt-run")
        assert len(plans) == 2
        assert await pilot.click("#run-query")
        await app.workers.wait_for_complete()
        assert len(plans) == 3 and (plans[-1].model_path, plans[-1].model_scope) == (path, "run")
        assert app.screen is app.screen_stack[0]
        assert not app.session.history and app._main_outcome is None


@pytest.mark.postgres
@async_test
async def test_dbt_run_menu_materializes_exact_requested_scope(tmp_path, monkeypatch):
    dsn = os.environ.get("DATAPUG_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set DATAPUG_TEST_POSTGRES_DSN for an isolated materialization target")
    import psycopg
    from psycopg import sql

    home = project(tmp_path, extra={"config-version": 2, "profile": "demo", "models": {"+materialized": "table"}})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(home))
    put(home, "profiles.yml", _profile("postgres", "demo"))
    put(home, "models/upstream.sql", "select 22 as n\n")
    path = "models/report.sql"
    put(home, path, "select n + 1 as answer from {{ ref('upstream') }}\n")
    put(home, "models/unrelated.sql", "select 100\n")
    schema = "datapug_scope_" + uuid4().hex
    ident = sql.Identifier(schema)
    app = project_app(tmp_path, home)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as db:
        params = psycopg.conninfo.conninfo_to_dict(dsn)
        for key, value in {"DBT_PG_HOST": db.info.host, "DBT_PG_PORT": str(db.info.port), "DBT_PG_USER": db.info.user,
                           "DBT_PG_DATABASE": db.info.dbname, "DBT_PG_SCHEMA": schema,
                           "DBT_PG_SSLMODE": params.get("sslmode", "prefer"),
                           "DBT_ENV_SECRET_PG_PASSWORD": params.get("password", os.environ.get("PGPASSWORD", ""))}.items():
            monkeypatch.setenv(key, value)
        db.execute(sql.SQL("CREATE SCHEMA {}").format(ident))
        try:
            db.execute(sql.SQL("CREATE TABLE {}.upstream AS SELECT 11 AS n").format(ident))
            async with app.run_test(size=(155, 55)) as pilot:
                app.open_dbt_file(str(home), path)
                await app.workers.wait_for_complete()
                await pilot.pause()
                for parents, expected in ((False, 12), (True, 23)):
                    await choose_run(app, pilot, "run-with-deps" if parents else "run")
                    async with asyncio.timeout(60):
                        await app.workers.wait_for_complete()
                    assert app.runs.records[0].exit_code == 0, app.runs.records[0].messages
                    assert db.execute(sql.SQL("SELECT answer FROM {}.report").format(ident)).fetchone() == (expected,)
                    assert db.execute("SELECT to_regclass(%s)", (f"{schema}.unrelated",)).fetchone() == (None,)
                assert not app.session.history and app._main_outcome is None
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(ident))
