"""A model and its companion files share one Apply decision and never replace the originating page."""
from __future__ import annotations

import asyncio
import json

import pytest
from textual.widgets import Button, TextArea, Tree

from d8r.ai.dbt import DbtAIContext
from d8r.ai.dbt_move import requested_file_move
from d8r.dbt import DbtError
from d8r.dbt_files import DbtFile
from d8r.tui.session import Session
from tests.test_ai_client import completed, delta, event, stream_response
from tests.test_dbt_ai_yaml import calls, invoke, project_app, provider, send
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import tree_node


@pytest.mark.parametrize("automatic", [False, True], ids=["one-click", "auto-apply"])
@pytest.mark.parametrize("tool", [True, False], ids=["staged-tools", "fenced-files"])
def test_create_applies_model_and_yaml_together(tmp_path, monkeypatch, tool, automatic):
    home = project(tmp_path, model_path="transform/core")
    relative = "transform/core/daily_staff.sql"
    target = home / relative
    query = "select * from people.staff where active\n"
    original = put(home, "transform/core/original.sql", query) if not tool else None
    yaml_path = "transform/core/" + ("sources.yml" if tool else "daily_staff.yml")
    properties = home / yaml_path
    before = "version: 2\nsources:\n  - name: people\n    tables:\n      - name: teams  # keep\n"
    companion = "version: 2\nmodels:\n  - name: daily_staff\n    description: Daily staff\n"
    if tool:
        put(home, yaml_path, before)
    model = "select * from {{ source('people', 'staff') }} where active\n" if tool else "select 7 as id\n"
    generated = "{{ config(materialized='view') }}\n\n" + model
    if tool:
        prompt = "Make me a new model from this query and add sources based on schema."
    else:
        prompt = "Please create a new dbt model named `daily_staff` from this query and document it in YAML."

    def respond(messages, tools):
        if messages[-1]["role"] == "user":
            assert "create_dbt_model" in tools
            if not tool:
                return stream_response(completed("Apply the YAML:\n```yaml\n" + companion +
                                                 "```\nApply the SQL:\n```sql\n" + generated + "```"))
            return calls(("stage_dbt_source", {"schema": "people", "table": "staff"}))
        receipt = json.loads(messages[-1]["content"])
        if "source_expression" in receipt:
            assert receipt["source_expression"] in generated
            return calls(("create_dbt_model", {"destination": "daily_staff", "sql": generated}))
        assert receipt["pending_apply"] and not receipt["saved"] and not receipt["executed"]
        assert receipt["path"] == relative
        assert not target.exists() and properties.read_text() == before
        return stream_response(completed("Staged the model and source."))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=automatic)
        async with app.run_test(size=(150, 58)) as pilot:
            if original is not None:
                app.open_dbt_file(str(home), "transform/core/original.sql")
            else:
                app.editor.load_text(query)
            await pilot.pause()
            tree = app.query_one("#dbt-tree", Tree)
            await app.workers.wait_for_complete()
            selected = ("file", yaml_path if tool else "transform/core/original.sql")
            node = tree_node(tree.root, selected)
            assert node is not None
            parent = node.parent
            while parent is not None:
                parent.expand()
                parent = parent.parent
            await pilot.pause()
            tree.move_cursor(node)
            page = app._document_identity
            await send(app, pilot, prompt)
            chat = app.ai_panel.chat
            assert chat is not None
            apply = app.query_one("#ai-apply", Button)
            if not automatic:
                assert not apply.disabled, chat.status_text
                diff = app.query_one("#ai-proposal", TextArea).text
                assert relative in diff and yaml_path in diff
                assert not target.exists()
                assert (properties.read_text() if properties.exists() else None) == (before if tool else None)
                assert await pilot.click(apply)
                await pilot.pause()
            assert target.is_file(), chat.status_text
            assert target.read_bytes() == model.encode()
            assert properties.read_text() == (before + "      - name: staff\n" if tool else companion)
            assert relative in chat.status_text and yaml_path in chat.status_text
            assert chat.proposal is None and apply.disabled
            assert app.session.ai_usage()["chat"]["accepts"] == 1
            assert app._document_identity == page and app.editor.text == query
            assert original is None or original.read_bytes() == query.encode()
            await app.workers.wait_for_complete()
            assert tree_node(tree.root, ("file", relative)) is not None
            assert tree.cursor_node is not None and tree.cursor_node.data == selected
            new_page, = [p for p in app.session.workspace["pages"] if p.get("dbt_file", {}).get("path") == relative]
            assert new_page["document"] == model
            assert not app.session.history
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
    return DbtAIContext(session, session.active_id, None, str(home), DbtFile("", ""), None, None,
                        ask_user=None, save_guard=guard, read_file=lambda p, path: p.read(path, missing=True),
                        user_request=prompt, move_request=requested_file_move(prompt, None))


def test_existing_model_or_stale_request_cannot_redirect_writes(tmp_path):
    home = project(tmp_path)
    old = put(home, "models/orders.sql", "-- user work\r\n")
    ctx = creation_context(tmp_path, home, "Create a new model called orders")
    async def scenario():
        for destination in ("orders", "orders_2"):
            result = await invoke(ctx, "create_dbt_model", destination=destination, sql="select 2")
            assert result["saved"] is False
        with pytest.raises(DbtError):
            ctx.read_proposal("```sql\nselect 2\n```")
        assert old.read_bytes() == b"-- user work\r\n" and not (home / "models/orders_2.sql").exists()
        stale = creation_context(tmp_path, home, "Create a new model called fresh", guard=lambda: "Target changed.")
        assert "error" in await invoke(stale, "create_dbt_model", destination="fresh", sql="select 1")
        assert not (home / "models/fresh.sql").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("metadata", [True, False], ids=["named-in-metadata", "named-in-properties"])
def test_unnamed_model_with_companion_fences_is_one_proposal(tmp_path, metadata):
    home = project(tmp_path)
    ctx = creation_context(tmp_path, home, "Make me a model and its properties YAML")
    answer = ("```json\n{\"kind\":\"dbt\",\"create_model\":\"orders\"}\n```\n" if metadata else "")
    answer += "```sql\nselect 1 as id\n```\n```yaml\nversion: 2\nmodels: [{name: orders}]\n```"
    proposal = ctx.read_proposal(answer)
    assert proposal is not None and proposal.dbt_document is None
    assert {draft.path for draft in proposal.dbt_drafts} == {"models/orders.sql", "models/orders.yml"}
    assert not list((home / "models").iterdir())


@pytest.mark.parametrize("automatic", [False, True], ids=["after-review", "before-auto-apply"])
def test_changed_companion_blocks_model_creation(tmp_path, monkeypatch, automatic):
    home = project(tmp_path)
    file = put(home, "models/sources.yml", "version: 2\nsources: []\n")
    newer = b"version: 2\n# edited elsewhere\nsources: []\n"

    def respond(messages, tools):
        if messages[-1]["role"] == "user":
            return calls(("stage_dbt_source", {"schema": "raw", "table": "orders"}),
                         ("create_dbt_model", {"destination": "orders", "sql": "select * from {{ source('raw', 'orders') }}"}))
        if automatic:
            file.write_bytes(newer)
        return stream_response(completed("Both files are staged."))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=automatic)
        async with app.run_test(size=(150, 58)) as pilot:
            await send(app, pilot, "Create a model named orders and add its source")
            if not automatic:
                file.write_bytes(newer)
                assert await pilot.click("#ai-apply")
            assert app.ai_panel.chat.status == "error"
            assert not (home / "models/orders.sql").exists() and file.read_bytes() == newer
            assert not any(page.get("dbt_file") for page in app.session.workspace["pages"])
            assert not app.session.history and app.session.ai_usage()["chat"]["accepts"] == 0

    asyncio.run(scenario())


def test_unnamed_sql_only_model_uses_an_unoccupied_default(tmp_path):
    home = project(tmp_path, model_path="transform")
    ctx = creation_context(tmp_path, home, "Make me a model")
    answer = "```sql\nselect 42 as amount\n```"
    proposal = ctx.read_proposal(answer)
    assert proposal is not None and proposal.dbt_document is None
    draft, = proposal.dbt_drafts
    assert draft.new_model and draft.path == "transform/new_model.sql" and draft.text == "select 42 as amount\n"
    existing = put(home, draft.path, "select 3\n")
    with pytest.raises(DbtError):
        creation_context(tmp_path, home, "Make me a model").read_proposal(answer)
    assert existing.read_bytes() == b"select 3\n"


@pytest.mark.parametrize("companion", ["existing", "incomplete", "invalid"])
def test_bad_companion_never_yields_a_sql_only_proposal(tmp_path, companion):
    home = project(tmp_path)
    existing = put(home, "models/orders.yml", "# authored properties\nversion: 2\n") if companion == "existing" else None
    ctx = creation_context(tmp_path, home, "Create a model named orders and its properties")
    yaml = "version: 2\nmodels: [{name: orders}]\n" if companion != "invalid" else "models: [\n"
    answer = "```sql\nselect 1 as id\n```\n```yaml\n" + yaml + ("" if companion == "incomplete" else "```")
    with pytest.raises(DbtError):
        ctx.read_proposal(answer)
    assert not (home / "models/orders.sql").exists()
    assert existing is None or existing.read_bytes() == b"# authored properties\nversion: 2\n"


def test_failed_yaml_stage_must_be_corrected_before_applying_model(tmp_path):
    home = project(tmp_path)
    ctx = creation_context(tmp_path, home, "Create a model named orders and document it")
    path = "models/orders.yml"

    async def scenario():
        assert (await invoke(ctx, "create_dbt_model", destination="orders", sql="select 1 as id"))["pending_apply"]
        assert not (await invoke(ctx, "read_dbt_yaml", path=path))["exists"]
        assert "error" in await invoke(ctx, "edit_dbt_yaml", path=path, old_text="", new_text="models: [")
        with pytest.raises(DbtError):
            ctx.read_proposal("Ready to apply.")
        assert (await invoke(ctx, "edit_dbt_yaml", path=path, old_text="", new_text="models: [{name: orders}]"))["pending_apply"]
        proposal = ctx.read_proposal("Ready to apply.")
        assert proposal is not None and {d.path for d in proposal.dbt_drafts} == {path, "models/orders.sql"}
        assert not list((home / "models").iterdir())

    asyncio.run(scenario())


def test_truncated_turn_discards_staged_files_with_auto_apply_on(tmp_path, monkeypatch):
    home = project(tmp_path)
    staged = set()

    def respond(messages, tools):
        if messages[-1]["role"] == "user":
            return calls(("stage_dbt_source", {"schema": "raw", "table": "orders"}),
                         ("create_dbt_model", {"destination": "orders", "sql": "select * from {{ source('raw', 'orders') }}"}))
        for message in messages:
            if message["role"] == "tool" and (receipt := json.loads(message["content"])).get("pending_apply"):
                staged.add(receipt["path"])
        return stream_response(event(delta("Ready to", finish="length")), b"data: [DONE]\n\n")

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        async with app.run_test(size=(150, 58)) as pilot:
            await send(app, pilot, "Create a model named orders and add its source")
            assert staged == {"models/orders.sql", "models/sources.yml"}
            assert app.ai_panel.chat.status == "error" and app.query_one("#ai-apply", Button).disabled
            assert not list((home / "models").iterdir())
            assert not any(page.get("dbt_file") for page in app.session.workspace["pages"])

    asyncio.run(scenario())


def test_competing_declaration_after_review_blocks_entire_apply(tmp_path, monkeypatch):
    home = project(tmp_path)
    path = put(home, 'models/sources.yml', 'version: 2\nsources: []\n')
    before = path.read_bytes()

    def respond(messages, tools):
        if messages[-1]['role'] == 'user':
            return calls(('stage_dbt_source', {'schema': 'raw', 'table': 'orders'}),
                         ('create_dbt_model', {'destination': 'orders', 'sql': "select * from {{ source('raw', 'orders') }}"}))
        return stream_response(completed('Both files are staged.'))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=False)
        async with app.run_test(size=(150, 58)) as pilot:
            await send(app, pilot, 'Create a model named orders and add its source')
            assert not app.query_one('#ai-apply', Button).disabled
            late = put(home, 'models/late.yml', 'sources: [{name: other, schema: raw, tables: [{name: orders}]}]\n')
            late_before = late.read_bytes()
            assert await pilot.click('#ai-apply')
            assert app.ai_panel.chat.status == 'error'
            assert late.read_bytes() == late_before and path.read_bytes() == before
            assert not (home / 'models/orders.sql').exists() and app.session.ai_usage()['chat']['accepts'] == 0

    asyncio.run(scenario())
