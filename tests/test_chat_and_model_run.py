"""Chat requests and materializing dbt commands stay bound to their reviewed targets."""
from __future__ import annotations

import asyncio
import json
import os
from threading import Event
from uuid import uuid4

import pytest
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea

from datapug.ai import client
from datapug.ai.dbt_yaml import DbtYamlTools
from datapug.dbt_run import DbtRun
from datapug.dbt_setup import _profile
from datapug.tui.dbt import DbtModelScopeScreen, DbtModelScreen, DbtRunScreen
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
        assert chat.status == "idle" and chat.unread and chat.proposal is not None, chat.status_text
        assert "original_value" in sent[-1] and path in sent[-1] and "scratch only" not in sent[-1]
        assert app.editor.text == "select 'another page'" and "original_value" in model.read_text()
        assert await pilot.click(f"#conversation-{chat.id} .conversation-select")
        await pilot.pause()
        assert app._document_identity == origin and app.ai_panel.chat is chat
        assert await pilot.click("#ai-apply")
        assert app.editor.text == model.read_text() == "select 11 as revised_value\n"
        app.query_one("#ai-input", TextArea).load_text("Summarize this revision")
        app.ai_panel.action_send()
        await app.workers.wait_for_complete()
        assert "revised_value" in sent[-1] and "original_value" not in sent[-1]
        assert not app.session.history


async def choose_run(app, pilot, scope):
    workspace, previous, history = app.screen, app._main_outcome, list(app.session.history)
    await choose_run_mode(app, pilot, "dbt-run")
    assert app.screen is workspace and app._main_outcome is previous and app.session.history == history
    run = app.query_one("#run-query", Button)
    assert str(run.label) == "Run" and await pilot.click(run)
    assert isinstance(app.screen, DbtModelScopeScreen)
    assert await pilot.click(f"#dbt-scope-{scope}")
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, DbtRunScreen)
    return app.screen


@pytest.mark.parametrize(("before", "after", "scope", "label"), [
    ("target: dev", "target: stage", "run", "This model only"),
    ("warehouse_dev", "warehouse_ops", "run-with-descendants", "descendants"),
    ("schema: scratch", "schema: public_", "run-with-both", "ancestors and descendants"),
    ("project", "staging", "run-with-deps", "ancestors"),
])
@async_test
async def test_model_run_reviews_target_and_refuses_changed_config(tmp_path, monkeypatch, before, after, scope, label):
    home = project(tmp_path, extra={"profile": "demo"})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(home))
    profile = ("demo:\n  target: dev\n  outputs:\n"
               "    dev: {type: postgres, host: warehouse_dev, dbname: analytics, schema: scratch}\n"
               "    stage: {type: postgres}\n")
    put(home, "profiles.yml", profile)
    path = "models/orders.sql"
    put(home, path, "select 1 as x\n")
    app = project_app(tmp_path, home)
    async with app.run_test(size=(80, 36)) as pilot:
        await pilot.pause()
        modes = app.query_one("#run-mode", Select)
        if modes.is_on_screen and not modes.disabled:
            await pilot.click(modes)
            assert modes.expanded
            choices = modes.query_one(OptionList)
            assert all(value != "dbt-run" or choices.get_option_at_index(i).disabled
                       for i, (_, value) in enumerate(modes._options))
            await pilot.press("escape")
        app.open_dbt_file(str(home), path)
        await app.workers.wait_for_complete()
        await pilot.pause()
        destination = app.query_one("#dbt-destination", Static)
        assert destination.is_on_screen and "demo / dev · database analytics · schema scratch" in str(destination.content)
        screen = await choose_run(app, pilot, scope)
        summary = str(screen.query_one("#dbt-run-target", Static).content)
        assert "demo / dev · database analytics · schema scratch" in summary and path in summary and label in summary
        assert not (home / "target").exists() and not (home / "logs").exists()
        if before == "project":
            config = home / "dbt_project.yml"
            config.write_text(config.read_text(encoding="utf-8") + f"models: {{demo: {{+schema: {after}}}}}\n", encoding="utf-8")
        else:
            put(home, "profiles.yml", profile.replace(before, after))
        assert await pilot.click("#dbt-run-start")
        async with asyncio.timeout(5):
            while str(screen.query_one("#dbt-run-dismiss", Button).label) != "Close":
                await pilot.pause(0.02)
        assert "nothing was executed" in str(screen.query_one("#dbt-message", Static).content)
        assert not (home / "target").exists() and not (home / "logs").exists()


@async_test
async def test_model_run_keeps_scope_and_vars_after_cancellation(tmp_path, monkeypatch):
    home = project(tmp_path, extra={"profile": "demo"})
    monkeypatch.setenv("DBT_PROFILES_DIR", str(home))
    put(home, "profiles.yml", "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, schema: scratch}\n")
    path = "models/nested/orders.sql"
    put(home, path, "select 1\n")
    app = project_app(tmp_path, home)
    started = asyncio.Event()
    plans = []

    async def execute(run, progress):
        plans.append(run)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(DbtRun, "execute", execute)
    async with app.run_test(size=(96, 40)) as pilot:
        app.open_dbt_file(str(home), path)
        await app.workers.wait_for_complete()
        await pilot.pause()
        screen = await choose_run(app, pilot, "run-with-descendants")
        variables = "{lookback_days: 7}"
        screen.query_one("#dbt-run-vars", TextArea).load_text(variables)
        assert await pilot.click("#dbt-run-start")
        await asyncio.wait_for(started.wait(), 5)
        assert plans[0].model_scope == "run-with-descendants" and plans[0].model_path == path
        assert plans[0].args[plans[0].args.index("--vars") + 1] == variables
        await pilot.press("f8")
        async with asyncio.timeout(5):
            while not screen.query_one("#dbt-run-rerun", Button).display:
                await pilot.pause(0.02)
        assert "cancelled" in str(screen.query_one("#dbt-message", Static).content)
        assert await pilot.click("#dbt-run-rerun")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, DbtRunScreen) and app.screen is not screen
        assert "descendants" in str(app.screen.query_one("#dbt-run-target", Static).content)
        assert app.screen.query_one("#dbt-run-vars", TextArea).text == variables
        assert len(plans) == 1 and not app.session.history and app._main_outcome is None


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
                    screen = await choose_run(app, pilot, "run-with-deps" if parents else "run")
                    assert ("ancestors" in str(screen.query_one("#dbt-run-target", Static).content)) == parents
                    assert await pilot.click("#dbt-run-start")
                    async with asyncio.timeout(60):
                        while str(screen.query_one("#dbt-run-dismiss", Button).label) != "Close":
                            await pilot.pause(0.1)
                    assert "Exit 0" in str(screen.query_one("#dbt-message", Static).content)
                    assert db.execute(sql.SQL("SELECT answer FROM {}.report").format(ident)).fetchone() == (expected,)
                    assert db.execute("SELECT to_regclass(%s)", (f"{schema}.unrelated",)).fetchone() == (None,)
                    await pilot.press("escape")
                assert not app.session.history and app._main_outcome is None
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(ident))
