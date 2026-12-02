"""Explicit chat creation writes a new file, not the current page or unrelated project drafts."""
from __future__ import annotations

import asyncio
import json

import pytest
from textual.widgets import Button, Tree

from d8r.ai.dbt import DbtAIContext
from d8r.dbt_create import create_project_file
from d8r.dbt_files import DbtFile, DbtFiles
from d8r.tui.session import Session
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_ai_yaml import calls, invoke, project_app, provider, send
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import tree_node


@pytest.mark.parametrize("tool", [True, False], ids=["tool-with-pending-source", "named-fenced-answer"])
def test_chat_creates_new_model_without_apply_or_overwriting_open_page(tmp_path, monkeypatch, tool):
    home = project(tmp_path, model_path="transform/core")
    relative = "transform/core/daily_staff.sql"
    target = home / relative
    query = "select * from people.staff where active\n"
    original = put(home, "transform/core/original.sql", query) if not tool else None
    properties = home / "transform/core/sources.yml"
    model = "select * from {{ source('people', 'staff') }} where active\n" if tool else "select 7 as id\n"
    generated = "{{ config(materialized='view') }}\n\n" + model
    if tool:
        prompt = "Make me a new model from this query and add sources based on schema."
    else:
        prompt = "Please create a new dbt model named `daily_staff` from this query."

    def respond(messages, tools):
        if messages[-1]["role"] == "user":
            assert "create_dbt_model" in tools
            if not tool:
                return stream_response(completed("```sql\n" + generated + "```"))
            return calls(("stage_dbt_source", {"schema": "people", "table": "staff"}))
        receipt = json.loads(messages[-1]["content"])
        if "source_expression" in receipt:
            assert receipt["source_expression"] in generated
            return calls(("create_dbt_model", {"destination": "daily_staff", "sql": generated}))
        assert receipt["saved"] and receipt["path"] == relative and not receipt["executed"]
        assert target.read_text() == model  # The tool receipt was sent only after actual publication.
        return stream_response(completed("Model created.\n```sql\n" + generated + "```"))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=False)
        async with app.run_test(size=(150, 58)) as pilot:
            if original is not None:
                app.open_dbt_file(str(home), "transform/core/original.sql")
            else:
                app.editor.load_text(query)
            await pilot.pause()
            page = app._document_identity
            await send(app, pilot, prompt)
            chat = app.ai_panel.chat
            assert chat is not None and target.is_file(), chat.status_text if chat else "No chat"
            assert target.read_bytes() == model.encode()
            assert relative in chat.transcript
            assert app._document_identity == page and app.editor.text == query
            assert original is None or original.read_bytes() == query.encode()
            assert tree_node(app.query_one("#dbt-tree", Tree).root, ("file", relative)) is not None
            new_page, = [p for p in app.session.workspace["pages"] if p.get("dbt_file", {}).get("path") == relative]
            assert new_page["document"] == model
            apply = app.query_one("#ai-apply", Button)
            if tool:
                assert not properties.exists() and not apply.disabled
                assert await pilot.click(apply)
                assert properties.exists() and "staff" in properties.read_text()
            else:
                assert apply.disabled
            assert app._document_identity == page and app.editor.text == query and not app.session.history
            app.open_page(new_page["id"])
            assert app.editor.text == model

    asyncio.run(scenario())


@pytest.mark.parametrize("prompt", [
    "Convert this query to dbt and add sources based on schema.",
    "How can I create a new model named orders?", "Please create a new model named orders, but don't save it.",
    "Create a model named orders, preview only.", "Discuss the example `create a new model named orders`.",
    "Review this SQL:\n```sql\n-- create a new model named orders\nselect 1\n```",
    "SELECT $msg$\nCreate a new model named orders\n$msg$ AS label",
])
def test_non_creation_request_cannot_write_even_if_provider_requests_it(tmp_path, prompt):
    home = project(tmp_path)
    ctx = creation_context(tmp_path, home, prompt)
    assert "create_dbt_model" not in {item["function"]["name"] for item in ctx.tools}
    result = asyncio.run(invoke(ctx, "create_dbt_model", destination="orders", sql="select 1"))
    assert result["saved"] is False and not list(home.rglob("*.sql"))


def creation_context(tmp_path, home, prompt, guard=lambda: None):
    session = Session(data_dir=tmp_path / "workspace", dbt_root=home)
    def create(dest, text):
        path, _ = create_project_file(DbtFiles(home), dest, text, model=True)
        return path, True
    return DbtAIContext(session, session.active_id, None, str(home), DbtFile("", ""), None, None,
                        ask_user=None, save_guard=guard, read_file=lambda p, path: p.read(path),
                        user_request=prompt, create_model=create)


def test_existing_model_or_stale_request_cannot_redirect_writes(tmp_path):
    home = project(tmp_path)
    old = put(home, "models/orders.sql", "-- user work\r\n")
    ctx = creation_context(tmp_path, home, "Create a new model called orders")
    async def scenario():
        for destination in ("orders", "orders_2"):
            result = await invoke(ctx, "create_dbt_model", destination=destination, sql="select 2")
            assert result["saved"] is False
        assert ctx.model_from_final_answer("```sql\nselect 2\n```") is None
        assert old.read_bytes() == b"-- user work\r\n" and not (home / "models/orders_2.sql").exists()
        stale = creation_context(tmp_path, home, "Create a new model called fresh", guard=lambda: "Target changed.")
        assert "error" in await invoke(stale, "create_dbt_model", destination="fresh", sql="select 1")
        assert not (home / "models/fresh.sql").exists()

    asyncio.run(scenario())
