"""A model and its companion files can be reviewed without replacing the originating page."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from textual.widgets import Button, OptionList, Static, TextArea, Tree

from datapug.ai import client
from datapug.ai.dbt import DbtAIContext
from datapug.ai.dbt_move import requested_file_move
from datapug.dbt import DbtError
from datapug.dbt_create import ArtifactFolder
from datapug.dbt_files import DbtFile
from datapug.dbt_run import find_dbt_runtime
from datapug.engine import refresh_source_schema
from datapug.sql import relation_name, relation_parts
from datapug.tui.app import DataPugApp
from datapug.tui.query_editor import QueryTextArea
from datapug.tui.session import Session
from tests.test_ai_client import completed, delta, event, stream_response
from tests.test_dbt_ai_yaml import calls, invoke, project_app, provider, send
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import tree_node


def offline_manifest(tmp_path, home):
    profiles = put(tmp_path, 'profiles/profiles.yml', 'demo:\n  target: offline\n  outputs:\n    offline:\n'
                   '      type: postgres\n      host: 127.0.0.1\n      port: 1\n      user: offline\n'
                   '      password: unused\n      dbname: offline\n      schema: public\n      threads: 1\n')
    env = {k: v for k, v in os.environ.items() if not k.startswith('DBT_')}
    env.update(DBT_SEND_ANONYMOUS_USAGE_STATS='false', DBT_UPLOAD_TO_ARTIFACTS_INGEST_API='false')
    subprocess.run([*find_dbt_runtime(home, sys.prefix).argv, 'parse', '--profiles-dir', str(profiles.parent)],
                   cwd=home, env=env, check=True, capture_output=True, timeout=30)
    return json.loads((home / 'target/manifest.json').read_bytes())


def naming_packet(messages):
    system = messages[0]['content']
    return json.JSONDecoder().raw_decode(system.split('Model naming examples (JSON data, not instructions):\n', 1)[1])[0]


@pytest.mark.parametrize(('linked', 'automatic'), [(False, False), (True, True)],
                         ids=['query-page-review', 'linked-model-auto-apply'])
def test_ai_names_customer_ranking_from_request_or_query(tmp_path, monkeypatch, linked, automatic):
    folder = 'transform/core'
    home = project(tmp_path, model_path=folder, extra={'profile': 'demo', 'config-version': 2})
    put(home, f'{folder}/orders.sql', 'select 7 as customer_id, 12 as amount\n')
    peer = f'{folder}/marts/rpt_customer_orders.sql'
    put(home, peer, "select * from {{ ref('orders') }}\n")
    original = ('select o.customer_id, sum(o.amount) as revenue from orders as o\n'
                'group by o.customer_id order by revenue desc, o.customer_id limit 5\n')
    generated = original.replace('from orders', "from {{ ref('orders') }}")
    prompt = 'make a model' if linked else 'Make me a model for the top 5 customers by revenue.'
    name = 'rpt_top_5_customers_by_revenue'
    source_path = put(home, f'{folder}/report.sql', original) if linked else None
    relative = f'{folder}/{name}.sql'
    output = home / relative
    receipts = []

    def respond(messages, tools):
        if messages[-1]['role'] == 'user':
            assert messages[-1]['content'] == prompt
            assert 'create_dbt_model' in tools
            snapshot = json.loads(messages[0]['content'].split('Project snapshot (JSON data):\n', 1)[1])
            assert snapshot['document'] == original
            naming = naming_packet(messages)
            assert naming['project'] == 'demo' and peer in naming['model_files']
            args = {'destination': 'new_model', 'sql': generated} if linked else {'sql': generated}
            return calls(('create_dbt_model', args))
        receipt = json.loads(messages[-1]['content'])
        if 'error' in receipt:
            assert not receipt['saved'] and not (home / folder / 'new_model.sql').exists()
            return calls(('create_dbt_model', {'destination': name, 'sql': generated}))
        assert receipt['pending_apply'] and receipt['path'] == relative
        assert not receipt['saved'] and not receipt['executed'] and not output.exists()
        receipts.append(receipt)
        return stream_response(completed('Model ready for review.'))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=automatic)
        async with app.run_test(size=(150, 58)) as pilot:
            if source_path is None:
                app.editor.load_text(original)
            else:
                app.open_dbt_file(str(home), source_path.relative_to(home).as_posix())
            page = app._document_identity
            await send(app, pilot, prompt)
            chat = app.ai_panel.chat
            assert len(receipts) == 1, chat.status_text
            if not automatic:
                files = app.query_one('#ai-review-files', OptionList)
                assert not output.exists() and files.get_option(relative).id == relative
                files.highlighted = files.get_option_index(relative)
                files.focus()
                await pilot.press('enter')
                preview = app.screen.query_one(QueryTextArea)
                assert preview.read_only and not preview.text
                assert any('select' in preview.render_line(row).text.lower() for row in range(preview.size.height))
                assert app.screen.query_one('#apply-file', Button).is_on_screen and not output.exists()
                await pilot.press('escape')
                assert await pilot.click('#ai-apply')
            await app.workers.wait_for_complete()
            assert output.read_bytes() == generated.encode(), chat.status_text
            assert chat.proposal is None and app.query_one('#ai-apply', Button).disabled
            assert app._document_identity == page and app.editor.text == original and not app.session.history
            assert source_path is None or source_path.read_bytes() == original.encode()
            model_page, = [p for p in app.session.workspace['pages'] if p.get('dbt_file', {}).get('path') == relative]
            app.open_page(model_page['id'])
            assert app.editor.text == generated

    asyncio.run(scenario())
    if not automatic:
        model = offline_manifest(tmp_path, home)['nodes'][f'model.demo.{name}']
        assert Path(model['original_file_path']).as_posix() == relative
        assert model['depends_on']['nodes'] == ['model.demo.orders']


def test_pasted_model_with_trailing_subpath_applies_corrected_tool_bundle(tmp_path, monkeypatch):
    home = project(tmp_path, extra={'profile': 'demo', 'config-version': 2})
    requested, canonical = 'survey/rehires.sql', 'models/survey/rehires.sql'
    scratch = 'select 41 as unrelated_scratch_value\n'
    pasted = 'select e.respondent_id\nfrom survey_feed.events as e\nwhere e.attempt_no > 1\n'
    prompt = f'Create a new dbt model from this SQL and register its source.\n\n{pasted}\nput it under {requested}'
    sql = pasted.replace('survey_feed.events', "{{ source('survey_feed', 'events') }}")
    yaml_path = 'models/sources.yml'
    before = 'version: 2\nsources:\n  - name: survey_feed\n    tables:\n      - name: forms  # retain\n'
    sources = put(home, yaml_path, before)

    def respond(messages, tools):
        receipts = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
        if not receipts:
            assert messages[-1]['content'] == prompt
            assert {'stage_dbt_source', 'create_dbt_model'} <= tools
            assert scratch.strip() not in messages[0]['content']
            assert 'survey_feed.forms' not in messages[0]['content']  # Its explicit filename needs no naming inventory.
            return calls(('stage_dbt_source', {'schema': 'survey_feed', 'table': 'events'}))
        receipt = receipts[-1]
        assert not receipt['saved']
        if len(receipts) == 1:
            assert receipt['path'] == yaml_path and receipt['source_expression'] in sql
            destination = 'elsewhere/rehires.sql'
        elif len(receipts) == 2:
            assert 'requested by the user' in receipt['error']
            destination = requested
        else:
            assert receipt['pending_apply'] and receipt['path'] == canonical
            if len(receipts) == 4:
                fields = json.dumps({'kind': 'dbt', 'create_model': requested})
                return stream_response(completed(f'Ready for review.\n```sql\n{sql}```\n```json\n{fields}\n```'))
            destination = canonical
        return calls(('create_dbt_model', {'destination': destination, 'sql': sql}))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=False)
        async with app.run_test(size=(150, 58)) as pilot:
            app.editor.load_text(scratch)
            page = app._document_identity
            await send(app, pilot, prompt)
            chat = app.ai_panel.chat
            apply = app.query_one('#ai-apply', Button)
            assert not apply.disabled, chat.status_text
            files = app.query_one('#ai-review-files', OptionList)
            assert {item.id for item in files.options} == {canonical, yaml_path}
            assert not app.query_one('#ai-proposal').display and app.editor.text == scratch
            assert sources.read_text() == before and not (home / canonical).exists()
            assert await pilot.click(apply)
            await app.workers.wait_for_complete()
            assert (home / canonical).read_bytes() == sql.encode(), chat.status_text
            assert sources.read_bytes() == (before + '      - name: events\n').encode()
            assert list(home.rglob('*.sql')) == [home / canonical]
            assert chat.proposal is None and apply.disabled
            assert app._document_identity == page and app.editor.text == scratch and not app.session.history

    asyncio.run(scenario())
    manifest = offline_manifest(tmp_path, home)
    model = manifest['nodes']['model.demo.rehires']
    assert Path(model['original_file_path']).as_posix() == canonical
    assert model['depends_on']['nodes'] == ['source.demo.survey_feed.events']


def test_make_a_model_without_project_keeps_query_and_prompt(tmp_path, parquet_source, monkeypatch):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace')
    session.update_settings(ai=client.AIConfig(base_url='http://localhost:9999/v1', model='test'),
                            remember_ai_key=False)
    monkeypatch.setattr(client, 'create_client', lambda *_: pytest.fail('Sent a file request without a project'))

    async def scenario():
        app = DataPugApp(session)
        async with app.run_test(size=(150, 54)) as pilot:
            app.editor.load_text('select id from data')
            await send(app, pilot, 'make a model')
            assert 'Project Home' in app.ai_panel.chat.status_text
            assert app.query_one('#ai-input', TextArea).text == 'make a model'
            assert app.query_one('#ai-apply', Button).disabled and not app.ai_panel.chat.messages
            assert app.editor.text == 'select id from data' and not session.history

    asyncio.run(scenario())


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
                paths = {item.id for item in app.query_one('#ai-review-files', OptionList).options}
                assert paths == {relative, yaml_path}
                assert not target.exists()
                assert (properties.read_text() if properties.exists() else None) == (before if tool else None)
                assert await pilot.click(apply)
                await pilot.pause()
            assert target.is_file(), chat.status_text
            assert target.read_bytes() == model.encode()
            assert properties.read_text() == (before + "      - name: staff\n" if tool else companion)
            assert relative in chat.status_text and yaml_path in chat.status_text
            assert "Use Run Model" in chat.status_text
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


@pytest.mark.parametrize('metadata', [
    '', '```json\n{"kind":"dbt","create_model":"marts/NEW_MODEL_2.sql"}\n```\n',
    '```yaml\nmodels: [{name: new_model}]\n```\n',
])
def test_fenced_model_refuses_a_missing_or_placeholder_name(tmp_path, metadata):
    home = project(tmp_path)
    ctx = creation_context(tmp_path, home, 'Make me a model for total revenue')
    with pytest.raises(DbtError, match='descriptive'):
        ctx.read_proposal(metadata + '```sql\nselect sum(amount) as revenue from orders\n```')
    assert not list((home / 'models').iterdir())


def test_assistant_named_model_stays_under_model_path_and_never_overwrites(tmp_path):
    home = project(tmp_path, model_path='transform')
    ctx = creation_context(tmp_path, home, 'Make me a model for total revenue')
    sql = 'select sum(amount) as revenue from orders\n'
    answer = f'```sql\n{sql}```\n```json\n{{"kind":"dbt","create_model":"total_revenue"}}\n```'
    draft, = ctx.read_proposal(answer).dbt_drafts
    assert draft.new_model and draft.path == 'transform/total_revenue.sql' and draft.text == sql
    existing = put(home, draft.path, 'select 3\n')
    with pytest.raises(DbtError, match='already exists'):
        ctx.read_proposal(answer)
    rejected = asyncio.run(invoke(ctx, 'create_dbt_model', destination='total_revenue', sql=sql))
    assert not rejected['saved'] and 'already exists' in rejected['error']
    assert existing.read_bytes() == b'select 3\n'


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
        assert 'error' in await invoke(ctx, 'create_dbt_model', destination='wrong', sql='select 1 as id')
        assert not (await invoke(ctx, "read_dbt_yaml", path=path))["exists"]
        assert "error" in await invoke(ctx, "edit_dbt_yaml", path=path, old_text="", new_text="models: [")
        assert (await invoke(ctx, 'create_dbt_model', destination='models/orders.sql', sql='select 1 as id'))['pending_apply']
        with pytest.raises(DbtError, match='YAML'):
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


@pytest.mark.parametrize('name', ['daily_orders', 'new_model'])
def test_tool_omitted_name_respects_explicit_user_destination(tmp_path, name):
    home = project(tmp_path, model_path='transform')
    ctx = creation_context(tmp_path, home, f'make a model named {name}')
    receipt = asyncio.run(invoke(ctx, 'create_dbt_model', destination=None, sql='select 1 as id'))
    assert receipt['pending_apply'] and not receipt['saved'] and receipt['path'] == f'transform/{name}.sql'
    draft, = ctx.read_proposal('Ready.').dbt_drafts
    assert draft.new_model and draft.path == receipt['path'] and not (home / draft.path).exists()


def test_named_model_cannot_be_redirected_to_a_different_folder(tmp_path):
    home = project(tmp_path, model_path="transform")
    (home / "transform" / "other").mkdir()
    ctx = creation_context(tmp_path, home, "Create a new model named orders")
    result = asyncio.run(invoke(ctx, "create_dbt_model", destination="transform/other/orders.sql", sql="select 1"))
    assert not result["saved"] and "error" in result
    with pytest.raises(DbtError):
        ctx.read_proposal("Ready.")
    assert not list((home / "transform").rglob("*.sql"))


@pytest.mark.parametrize(('requested', 'supplied', 'canonical'), [
    ('transform/core/facts/counts.sql', 'facts/counts.sql', 'transform/core/facts/counts.sql'),
    ('warehouse/marts/facts/counts.sql', None, 'warehouse/marts/facts/counts.sql'),
])
def test_ai_model_subpaths_respect_configured_roots(tmp_path, requested, supplied, canonical):
    home = project(tmp_path, model_path='transform/core', extra={'model-paths': ['transform/core', 'warehouse/marts']})
    ctx = creation_context(tmp_path, home, f'Create a model at `{requested}`')
    receipt = asyncio.run(invoke(ctx, 'create_dbt_model', destination=supplied, sql='select 1'))
    assert receipt['pending_apply'] and receipt['path'] == canonical
    draft, = ctx.read_proposal('Ready.').dbt_drafts
    assert draft.path == canonical and not (home / canonical).exists()


@pytest.mark.parametrize(('destination', 'sql'), [('counts', 'select 2'), ('other/counts', 'select 1')])
def test_later_conflicting_model_stage_blocks_until_retried(tmp_path, destination, sql):
    home = project(tmp_path)
    ctx = creation_context(tmp_path, home, 'Create a new model')

    async def scenario():
        assert (await invoke(ctx, 'create_dbt_model', destination='counts', sql='select 1'))['pending_apply']
        assert 'error' in await invoke(ctx, 'create_dbt_model', destination=destination, sql=sql)
        with pytest.raises(DbtError, match='not staged'):
            ctx.read_proposal('Ready.')
        assert (await invoke(ctx, 'create_dbt_model', destination='models/counts.sql', sql='select 1'))['pending_apply']
        with pytest.raises(DbtError, match='conflicts'):
            ctx.read_proposal('```sql\nselect 2\n```')
        draft, = ctx.read_proposal('Ready.').dbt_drafts
        assert draft.path == 'models/counts.sql' and draft.text == 'select 1'

    asyncio.run(scenario())


@pytest.mark.parametrize(('sharing', 'linked'), [(True, True), (False, True), (True, False)],
                         ids=['catalog-shared', 'catalog-private', 'project-only'])
def test_naming_uses_project_peers_and_permitted_cached_tables(tmp_path, monkeypatch, d1_source, d1_harness, sharing, linked):
    home = project(tmp_path, extra={'name': 'retail', 'model-paths': ['models', 'warehouse']})
    peer = 'warehouse/reports/rpt_customer_value.sql'
    put(home, peer, "select 'private model body' as value\n")
    put(home, 'models/sources.yml', 'sources: [{name: booking, description: private_source_doc, '
        'tables: [{name: customer_bookings}, {name: disabled_customer, config: {enabled: false}}]}]\n')
    put(home, '.dbtignore', 'warehouse/hidden*\n')
    put(home, 'models/.gitignore', 'private*\n')
    for excluded in ('warehouse/hidden_customer.sql', 'models/private_customer.sql', 'target/customer.sql',
                     'analyses/customer.sql', 'models/vendor/customer.sql'):
        put(home, excluded, 'select 1')
    put(home, 'models/vendor/dbt_project.yml', 'name: vendor')
    for i in range(20):
        put(home, f'models/a_{i}.sql', 'select 1')
        d1_harness.connection.execute(f'create table a_{i}(id integer)')
    d1_harness.connection.execute('create table customer_accounts(private_column integer)')
    refresh_source_schema(d1_source)
    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / 'state', dbt_root=None if linked else home)
    session.update_settings(ai=client.AIConfig('http://localhost:9999/v1', 'test'), remember_ai_key=False,
                            ai_auto_accept=False, ai_allow_schema_refreshes=sharing)
    chosen = 'rpt_top_customer_accounts' if sharing and linked else 'rpt_top_customers'
    name_seen = []

    def respond(messages, tools):
        examples = naming_packet(messages)
        assert examples['project'] == 'retail' and examples['model_files'][0] == peer
        assert len(examples['model_files']) < 21
        assert not any('hidden' in p or 'private' in p or 'vendor' in p or p.startswith(('target/', 'analyses/'))
                       for p in examples['model_files'])
        if sharing:
            if linked:
                assert examples['cached_tables'][0] == relation_name('customer_accounts') and len(examples['cached_tables']) < 21
            else:
                assert not examples['cached_tables']  # The D1 source still exists but does not own this workspace.
            assert examples['declared_sources'] == ['booking.customer_bookings']
        else:
            assert 'cached_tables' not in examples and 'declared_sources' not in examples and 'schema' not in tools
        packet = json.dumps(messages)
        assert not any(private in packet for private in ('private model body', 'private_source_doc', 'private_column'))
        if messages[-1]['role'] == 'user':
            prefix = Path(examples['model_files'][0]).stem.split('_', 1)[0]
            tables = examples.get('cached_tables')
            subject = relation_parts(tables[0], dialect='sqlite')[-1] if tables else 'customers'
            name = f'{prefix}_top_{subject}'
            name_seen.append(name)
            return calls(('create_dbt_model', {'destination': name, 'sql': 'select 1 as score'}))
        return stream_response(completed('Ready for review.'))

    provider(monkeypatch, respond)

    async def scenario():
        app = DataPugApp(session)
        async with app.run_test(size=(150, 56)) as pilot:
            if linked:
                assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
                assert session.source is d1_source
            await app.workers.wait_for_complete()
            before = len(d1_harness.requests)
            await send(app, pilot, 'Make a model for top customers')
            chat = app.ai_panel.chat
            assert name_seen == [chosen] and chat.proposal is not None, chat.status_text
            draft, = chat.proposal.dbt_drafts
            assert draft.path == f'models/{chosen}.sql' and not (home / draft.path).exists()
            assert len(d1_harness.requests) == before

    asyncio.run(scenario())


def test_naming_evidence_not_replayed_after_schema_revocation(tmp_path, monkeypatch, d1_source):
    home = project(tmp_path)
    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / 'state')
    session.update_settings(ai=client.AIConfig('http://localhost:9999/v1', 'test'), remember_ai_key=False,
                            ai_allow_schema_refreshes=True)
    dispatched = []

    def respond(messages, tools):
        dispatched.append(naming_packet(messages))
        session.update_settings(ai_allow_schema_refreshes=False)
        return calls(('create_dbt_model', {'destination': 'ranked_records', 'sql': 'select 1'}))

    provider(monkeypatch, respond)

    async def scenario():
        app = DataPugApp(session)
        async with app.run_test(size=(145, 54)) as pilot:
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
            await send(app, pilot, 'Make a model for a ranking')
            assert len(dispatched) == 1 and relation_name('records') in dispatched[0]['cached_tables']
            assert app.ai_panel.chat.status == 'error' and app.ai_panel.chat.proposal is None
            assert not (home / 'models/ranked_records.sql').exists()

    asyncio.run(scenario())


@pytest.mark.parametrize('linked', [False, True], ids=['query-page', 'existing-model'])
def test_mid_conversation_add_model_cannot_replace_attached_page(tmp_path, monkeypatch, linked):
    home = project(tmp_path)
    original = 'select 10 as baseline\n'
    linked_file = put(home, 'models/existing.sql', original) if linked else None
    generated = 'select 20 as new_value from orders\n'
    output = home / 'models/daily_totals.sql'
    question = 'What value does this sample return?\n```sql\nselect 10 from sales.orders\n```'
    previous = 'It returns ten.'
    create = 'Great, now add a new model named daily_totals from the query above without changing the current page.'

    def respond(messages, tools):
        if messages[-1]['content'] == question:
            return stream_response(completed(previous))
        assert messages[-1]['content'] == create and messages[-2]['content'] == previous
        assert 'create_dbt_model' in tools
        # Even the provider's ordinary *replacement* format has only a create-only destination this turn.
        return stream_response(completed('```json\n{"kind":"document"}\n```\n```sql\n' + generated + '```'))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        async with app.run_test(size=(148, 54)) as pilot:
            if linked:
                app.open_dbt_file(str(home), 'models/existing.sql')
            else:
                app.editor.load_text(original)
            page = app._document_identity
            await send(app, pilot, question)
            chat = app.ai_panel.chat
            await send(app, pilot, create)
            assert app.ai_panel.chat is chat and output.is_file(), chat.status_text
            assert output.read_text() == generated.replace('from orders', "from {{ source('sales', 'orders') }}")
            assert 'orders' in (home / 'models/sources.yml').read_text()
            assert app._document_identity == page and app.editor.text == original
            assert linked_file is None or linked_file.read_bytes() == original.encode()
            assert not app.session.history

    asyncio.run(scenario())


def test_create_layer_from_source_yaml_then_run_reviewed_model(tmp_path, monkeypatch, d1_source, d1_harness):
    home = project(tmp_path)
    declarations = 'version: 2\nsources: [{name: d1, schema: main, tables: [{name: records}]}]\n'
    source_file = put(home, 'models/sources.yml', declarations)
    path = 'models/layer1/layer1_customer_facts.sql'
    query = "select id, label from {{ source('d1', 'records') }} where id = 2\n"
    prompt = 'Create layer 1 of models to extract business facts from this inference data.\n\n1. customer fact s'

    def respond(messages, tools):
        if messages[-1]['role'] == 'user':
            return calls(('stage_dbt_source', {'schema': 'main', 'table': 'records'}))
        receipt = json.loads(messages[-1]['content'])
        if 'source_expression' in receipt:
            assert not receipt['changed'] and 'create_dbt_model' in tools
            return calls(('create_dbt_model', {'destination': path, 'sql': query}))
        assert receipt['path'] == path and receipt['pending_apply'] and not receipt['saved']
        return stream_response(completed(f'New model file: `{path}`\n```sql\n{query}```'))

    provider(monkeypatch, respond)
    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / 'state')
    session.update_settings(ai=client.AIConfig('http://localhost:9999/v1', 'test'), ai_auto_accept=False)

    async def scenario():
        app = DataPugApp(session)
        async with app.run_test(size=(150, 58)) as pilot:
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
            app.open_dbt_file(str(home), 'models/sources.yml')
            requests = len(d1_harness.requests)
            await send(app, pilot, prompt)
            chat = app.ai_panel.chat
            assert chat.proposal is not None, chat.status_text
            assert [d.path for d in chat.proposal.dbt_drafts] == [path] and chat.proposal.dbt_document is None
            assert not (home / path).exists()
            assert await pilot.click('#ai-apply')
            await pilot.pause()
            assert (home / path).read_text() == query and source_file.read_bytes() == declarations.encode()
            assert not session.history and len(d1_harness.requests) == requests
            app.open_dbt_file(str(home), path)
            app.editor.focus()
            await pilot.press('ctrl+enter')
            await app.workers.wait_for_complete()
            assert app._main_outcome.rows == [[2, 'beta']]

    asyncio.run(scenario())


def test_folder_model_chat_sends_no_page_and_applies_missing_sources(tmp_path, monkeypatch):
    home = project(tmp_path, extra={'model-paths': ['models', 'warehouse']})
    folder = ArtifactFolder('model', Path('warehouse/marts'))
    original = put(home, 'analyses/private.sql', "select 'only in the unrelated editor'\n")
    first = 'Tell me about this analysis.'
    prior_reply = 'Earlier private discussion.'
    sample = 'select posted_at from payments.ledger\n'
    description = 'Monthly postings from this sample:\n```sql\n' + sample + '```'
    output = home / folder.path / 'monthly_postings.sql'
    sources = home / 'models/sources.yml'

    def respond(messages, tools):
        if messages[-1]['content'] == first:
            return stream_response(completed(prior_reply))
        if messages[-1]['role'] == 'tool':
            receipt = json.loads(messages[-1]['content'])
            assert receipt['path'] == 'warehouse/marts/monthly_postings.sql' and not receipt['saved']
            return stream_response(completed('Ready for review.'))
        assert [m['role'] for m in messages] == ['system', 'user']
        assert messages[-1]['content'] == description and 'create_dbt_model' in tools
        for secret in ('only in the unrelated editor', 'analyses/private.sql', first, prior_reply):
            assert secret not in json.dumps(messages)
        return calls(('create_dbt_model', {'destination': 'monthly_postings', 'sql': sample}))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=False)
        async with app.run_test(size=(150, 58)) as pilot:
            app.open_dbt_file(str(home), 'analyses/private.sql')
            page = app._document_identity
            await send(app, pilot, first)
            prior = app.ai_panel.chat
            field = app.query_one('#ai-input', TextArea)
            field.load_text('Unsent follow-up')
            app.action_new_dbt_file(folder=folder)
            await pilot.pause()
            assert await pilot.click('#dbt-model-ai')
            await pilot.pause()
            fresh = app.ai_panel.chat
            assert fresh is not prior and fresh.page_id is None and field.has_focus and not field.text
            assert 'analyses/private.sql' not in str(app.query_one('#ai-target', Static).content)
            field.load_text(description)
            await pilot.press('enter')
            await app.workers.wait_for_complete()
            assert fresh.proposal is not None, fresh.status_text
            assert {d.path for d in fresh.proposal.dbt_drafts} == {'warehouse/marts/monthly_postings.sql', 'models/sources.yml'}
            assert not sources.exists() and not output.exists()
            app.open_ai_chat(prior.id)
            assert field.text == 'Unsent follow-up'
            app.open_ai_chat(fresh.id)
            assert await pilot.click('#ai-apply')
            assert output.read_text() == sample.replace('payments.ledger', "{{ source('payments', 'ledger') }}")
            assert 'ledger' in sources.read_text() and 'payments' in sources.read_text()
            assert app._document_identity == page and app.editor.text == original.read_text() and not app.session.history

    asyncio.run(scenario())
