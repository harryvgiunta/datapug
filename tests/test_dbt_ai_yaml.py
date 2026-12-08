"""Real chat tool exchanges and reviewed project writes; no live AI or warehouse."""
from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest
from textual.widgets import Button, OptionList, Static, TabbedContent, TextArea, Tree

from datapug.ai import client
from datapug.ai.dbt import DbtAIContext
from datapug.ai.dbt_move import requested_file_move
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFile
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_ai_client import completed, delta, event, stream_response, tool_call
from tests.test_dbt_exchange import project, put
from tests.toolbar_support import choose_action


def calls(*requests):
    batch = [tool_call(name, json.dumps(args), index=i, id=f"call_{i}") for i, (name, args) in enumerate(requests)]
    return stream_response(event(delta(tools=batch)), event(delta(finish="tool_calls")), b"data: [DONE]\n\n")


def provider(monkeypatch, respond):
    def handler(request):
        if request.method == "GET":
            return httpx.Response(404)
        body = json.loads(request.content)
        return respond(body["messages"], {tool["function"]["name"] for tool in body.get("tools", ())})
    monkeypatch.setattr(client, "create_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def project_app(tmp_path, home):
    session = Session(data_dir=tmp_path / "workspace", dbt_root=home)
    session.update_settings(ai=client.AIConfig(base_url="http://localhost:9999/v1", model="test"),
                            remember_ai_key=False, ai_auto_accept=True)
    return DataPugApp(session)


async def send(app, pilot, prompt):
    await pilot.pause()  # Let the project toolbar finish its initial layout before clicking.
    await choose_action(app, pilot, "open-ai")
    field = app.query_one("#ai-input", TextArea)
    assert field.has_focus
    field.load_text(prompt)
    assert await pilot.click("#ai-send")
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize(('model', 'automatic', 'file_first'), [(False, False, False), (False, False, True), (True, True, False)],
                         ids=['pasted-one-click', 'apply-query-before-source', 'open-model-auto'])
def test_chat_converts_query_and_registers_source_on_apply(tmp_path, monkeypatch, model, automatic, file_first):
    home = project(tmp_path, model_path="transform")
    original = "version: 2\nsources:\n  - name: people\n    tables:\n      - name: teams  # keep this\n"
    declarations = put(home, "transform/sources.yml", original)
    query = "select * from people.staff as s where s.team = 'people.staff'\n"
    file = put(home, "transform/active_staff.sql", query) if model else None
    expected = query.replace("from people.staff", "from {{ source('people', 'staff') }}")

    def respond(messages, tools):
        if messages[-1]["role"] == "user":
            assert "stage_dbt_source" in tools
            if model:
                assert "test_query" not in tools and "save_function" not in tools
            return calls(("stage_dbt_source", {"schema": "people", "table": "staff"}))
        receipt = json.loads(messages[-1]["content"])
        assert receipt["pending_apply"] and not receipt["saved"]
        assert receipt["path"] == "transform/sources.yml"
        sql = query.replace("from people.staff", "from " + receipt["source_expression"])
        return stream_response(completed(f"```sql\n{{{{ config(materialized='view') }}}}\n\n{sql}```"))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=automatic, panes={"schema": not automatic})
        async with app.run_test(size=(155, 60)) as pilot:
            if model:
                app.open_dbt_file(str(home), "transform/active_staff.sql")
                app.editor.move_cursor((0, 9))
            await pilot.pause()
            page, before = app._document_identity, app.editor.text
            cursor = app.editor.cursor_location
            explorer = app.query_one("#explorer-tabs", TabbedContent)
            assert explorer.active == "tab-dbt"
            await send(app, pilot, ("" if model else query) + "Convert this to dbt and add sources based on schema")
            button = app.query_one("#ai-apply", Button)
            assert app.ai_panel.chat is not None
            if not automatic:
                assert not button.disabled, app.ai_panel.chat.status_text
                assert {o.id for o in app.query_one('#ai-review-files', OptionList).options} == {None, 'transform/sources.yml'}
                assert any("{{ source('people', 'staff') }}" in app.editor.render_line(y).text
                           for y in range(app.editor.wrapped_document.height))
                assert not app.query_one('#ai-proposal').display
                assert declarations.read_text() == original and app.editor.text == before
                if file_first:
                    assert await pilot.click('#apply-file')
                    await pilot.pause()
                    assert app.editor.text == expected and declarations.read_text() == original
                    assert not app.query_one('#apply-file').parent.display
                    assert {o.id for o in app.query_one('#ai-review-files', OptionList).options} == {'transform/sources.yml'}
                assert await pilot.click(button)
                await pilot.pause()
            assert button.disabled and app.ai_panel.chat.proposal is None
            assert app.editor.text == expected and app._document_identity == page
            assert app.editor.cursor_location == cursor
            assert explorer.active == "tab-dbt" and app.pane_visible("schema") == (not automatic)
            assert declarations.read_text() == original + "      - name: staff\n"
            if model:
                assert file is not None and file.read_text() == expected
            else:
                assert not list(home.rglob("*.sql"))
                assert next(p for p in app.session.workspace["pages"] if p["id"] == page)["document"] == expected
            assert not app.session.history

    asyncio.run(scenario())


def test_yaml_file_tool_applies_without_model_or_sql_fence(tmp_path, monkeypatch):
    home = project(tmp_path)
    path = "selectors.yaml"
    original = "# keep comment\nselectors:\n  - name: staffing\n    description: Old\n"
    file = put(home, path, original)

    def respond(messages, tools):
        if messages[-1]["role"] == "user":
            # Only the structured call authorizes the read, even if the provider echoes another path.
            return stream_response(event(delta("Checking the selector.\n<fun")),
                                   event(delta('ction_calls><invoke name="read_dbt_yaml">wrong.yml</invoke></function_calls>')),
                                   event(delta(tools=[tool_call("read_dbt_yaml", json.dumps({"path": path}))], finish="tool_calls")),
                                   b"data: [DONE]\n\n")
        result = json.loads(messages[-1]["content"])
        if "text" in result:
            assert messages[-2]["content"] == "Checking the selector.\n"
            assert result["text"] == original
            return calls(("edit_dbt_yaml", {"path": path, "old_text": "description: Old", "new_text": "description: Reviewed"}))
        assert result["pending_apply"] and not result["saved"]
        return stream_response(completed("The selector description is ready for review."))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        async with app.run_test(size=(155, 60)) as pilot:
            app.open_dbt_file(str(home), path)
            await pilot.pause()
            await pilot.press("alt+y")
            tree = app.query_one("#yaml-tree", Tree)
            tree.move_cursor_to_line(tree.last_line)
            field = tree.cursor_node.data
            await send(app, pilot, "Change the staffing selector description to Reviewed")
            assert app.query_one("#ai-apply", Button).disabled
            assert file.read_text() == app.editor.text == original.replace("Old", "Reviewed")
            assert app.query_one("#yaml-form").display and tree.cursor_node.data == field
            transcript = str(app.query_one("#ai-transcript", Static).content)
            assert "The selector description is ready for review." in transcript and "<invoke" not in transcript
            assert "wrong.yml" not in json.dumps(app.session.load_chats()[app.ai_panel.chat.id])
            assert not app.session.history

    asyncio.run(scenario())


def test_printed_yaml_read_is_hidden_in_live_and_saved_chat(tmp_path, monkeypatch):
    home = project(tmp_path)
    path = "selectors.yaml"
    original = "selectors: []\n"
    file = put(home, path, original)

    async def scenario():
        paused, release = asyncio.Event(), asyncio.Event()

        class PrintedCall(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield event(delta("Checking the selector.\n<to"))
                yield event(delta('ol_call><function_calls><invoke name="read_dbt_yaml">selectors.yaml</invoke>'))
                paused.set()
                await release.wait()
                yield completed("</function_calls></tool_call>")

        provider(monkeypatch, lambda *_: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=PrintedCall()))
        app = project_app(tmp_path, home)
        async with app.run_test(size=(155, 60)) as pilot:
            app.open_dbt_file(str(home), path)
            sending = asyncio.create_task(send(app, pilot, "Inspect my selector"))
            try:
                await asyncio.wait_for(paused.wait(), 5)
                visible = app.query_one("#ai-transcript", Static)
                assert str(visible.content).endswith("Assistant: Checking the selector.\n")
            finally:
                release.set()
                await sending
            chat = app.ai_panel.chat
            assert chat.status == "error" and "structured tool call" in chat.status_text
            assert "<tool_call" not in str(visible.content) and "read_dbt_yaml" not in str(visible.content)
            saved = app.session.load_chats()[chat.id]
            assert "read_dbt_yaml" not in saved["transcript"] and not saved["messages"]
            assert app.query_one("#ai-input", TextArea).text == "Inspect my selector"
            assert app.query_one("#ai-apply", Button).disabled and file.read_text() == original

    asyncio.run(scenario())


@pytest.mark.parametrize("origin", ["editor", "pasted"])
def test_project_defaults_preserve_authored_config_and_ignore_sql_literals(tmp_path, origin):
    home = project(tmp_path)
    header = "{{- config(\r\n    meta={'marker': '}}'}, materialized='table'\r\n) -}}\r\n"
    comment = "-- Example: {{ config(materialized='view') }}\r\n{# model description #}\r\n"
    query = "select '{{ config() }}' as example, 1 as id\r\n"
    authored = comment + header + query
    ctx = scratch(tmp_path, home, document=authored if origin == "editor" else "",
                  user_request="Convert this model:\n```sql\n" + authored + "```" if origin == "pasted" else "")
    extra = "  {{ config(materialized='view') }}\r\n\r\n"
    edited = query.replace("1 as id", "2 as id")
    proposal = ctx.read_proposal("```sql\r\n" + comment + extra + header + edited + "```")
    assert proposal is not None and proposal.dbt_document == comment + header + edited
    if origin == "editor":
        with pytest.raises(DbtError, match="authored config"):
            ctx.read_proposal("```sql\n" + extra + edited + "```")
    else:
        native = ctx.read_proposal("```sql\n" + query + "```")
        assert native is not None and native.kind == "document" and native.body == query.rstrip("\r\n")


def test_explicit_model_config_uses_pinned_workspace_preference(tmp_path):
    home = project(tmp_path)
    session = Session(data_dir=tmp_path / "workspace", dbt_root=home)
    state = session.workspace["source_workspaces"][session.source_key()]
    state["dbt_preferences"] = {"config_header": True, "source_ctes": True, "final_cte": True}
    ctx = DbtAIContext(session, session.active_id, None, str(home), DbtFile("", ""), None, None,
                       move_request=None, ask_user=None, save_guard=lambda: None, read_file=lambda project, path: project.read(path))
    model = "{{ config(materialized='table') }}\nwith final as (select 1) select * from final\n"
    proposal = ctx.read_proposal("```sql\n" + model + "```")
    assert proposal is not None and proposal.dbt_document == model
    assert ctx.validate_replacement(proposal) is None
    state["dbt_preferences"]["config_header"] = False
    assert ctx.validate_replacement(proposal) is not None


def scratch(tmp_path, home, *, reader=None, document="select 1", user_request="", review_files=None):
    session = Session(data_dir=tmp_path / "workspace", dbt_root=home)
    return DbtAIContext(session, session.active_id, None, str(home), DbtFile(document, ""), None, None,
                        move_request=requested_file_move(user_request, None), ask_user=None,
                        save_guard=lambda: None, review_files=review_files,
                        read_file=reader or (lambda project, path: project.read(path, missing=True)), user_request=user_request)


async def invoke(ctx, name, **kwargs):
    return json.loads(await ctx.call_tool(name, kwargs))


def test_yaml_tool_rejects_unsafe_paths_invalid_edits_and_stale_files(tmp_path):
    home = project(tmp_path)
    path = "models/custom.yaml"
    original = "version: 2\r\nnotes: [keep, keep]\r\n"
    file = put(home, path, original)
    put(home, ".dbtignore", "secrets/**\n")
    forbidden = ["secrets/private.yml", "models/profiles.yaml", "target/generated.yml"]
    for name in forbidden:
        put(home, name, "key: do-not-share\n")
    ctx = scratch(tmp_path, home)

    async def scenario():
        listed = (await invoke(ctx, "list_dbt_yaml"))["paths"]
        assert path in listed and not set(forbidden).intersection(listed)
        for name in [*forbidden, "../elsewhere.yml", "models/report.sql"]:
            result = await invoke(ctx, "read_dbt_yaml", path=name)
            assert "error" in result and "do-not-share" not in str(result)
        async def edit(old, new):
            return await invoke(ctx, "edit_dbt_yaml", path=path, old_text=old, new_text=new)
        assert "error" in await edit("version: 2", "version: 3")  # No baseline read.
        assert (await invoke(ctx, "read_dbt_yaml", path=path))["text"] == original
        assert "error" in await edit("keep", "revise")  # Multiple identical occurrences.
        assert "error" in await edit("version: 2", "version: [")
        assert "error" in await edit("version: 2", "version: 2\nversion: 3")
        assert (await edit("version: 2\n", "version: 2\n# requested\n"))["pending_apply"]
        assert (await edit("[keep, keep]", "[first, second]"))["pending_apply"]
        proposal = ctx.read_proposal("Staged both edits.")
        assert proposal is not None
        assert len(proposal.dbt_drafts) == 1
        draft = proposal.dbt_drafts[0]
        assert draft.before.text == original
        assert draft.text == "version: 2\r\n# requested\r\nnotes: [first, second]\r\n"
        assert ctx.validate_replacement(proposal) is None
        file.write_bytes(b"version: 2\n# concurrent edit\n")
        assert ctx.validate_replacement(proposal) is not None
        assert file.read_bytes() == b"version: 2\n# concurrent edit\n"

    asyncio.run(scenario())


def test_already_declared_source_pins_yaml_for_sql_only_review(tmp_path):
    home = project(tmp_path)
    file = put(home, "models/properties.yaml", "sources: [{name: hr, schema: people, tables: [{name: employee, identifier: staff}]}]\n")
    ctx = scratch(tmp_path, home)

    async def scenario():
        receipt = await invoke(ctx, "stage_dbt_source", schema="people", table="staff")
        assert not receipt["changed"] and not receipt["pending_apply"]
        assert receipt["source_expression"] == "{{ source('hr', 'employee') }}"
        sql = "select * from " + receipt["source_expression"] + "\n"
        proposal = ctx.read_proposal("```sql\n" + sql + "```")
        assert proposal is not None
        assert proposal.kind == "dbt" and not proposal.dbt_drafts and proposal.dbt_document == sql
        assert ctx.validate_replacement(proposal) is None
        file.write_text("sources: []\n", encoding="utf-8")
        assert ctx.validate_replacement(proposal) is not None

    asyncio.run(scenario())


def test_project_disable_during_read_withholds_yaml_and_revokes_turn(tmp_path):
    home = project(tmp_path)
    file = put(home, "models/notes.yaml", "notes: private-content\n")
    entered, resume = threading.Event(), threading.Event()

    def reader(project, path):
        contents = project.read(path)
        entered.set()
        assert resume.wait(5)
        return contents

    ctx = scratch(tmp_path, home, reader=reader)

    async def scenario():
        state = ctx.session.workspace["source_workspaces"][ctx.session.source_key()]
        task = asyncio.create_task(invoke(ctx, "read_dbt_yaml", path="models/notes.yaml"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            state["dbt_enabled"] = False
        finally:
            resume.set()
        result = await task
        assert "error" in result and "private-content" not in str(result)
        state["dbt_enabled"] = True
        assert "error" in await invoke(ctx, "read_dbt_yaml", path="models/notes.yaml")
        with pytest.raises(DbtError):
            ctx.read_proposal("```sql\nselect 2\n```")
        assert file.read_text() == "notes: private-content\n"

    asyncio.run(scenario())


def test_binding_review_sees_late_unpublished_drafts(tmp_path):
    home = project(tmp_path)
    original = 'sources: [{name: hr, schema: raw, tables: [{name: staff}]}]\n'
    properties = put(home, 'models/team.yaml', original)
    live = {}

    def reader(project, path):
        return live[path] if path in live else project.read(path, missing=True)

    ctx = scratch(tmp_path, home, review_files=lambda: (reader, live.keys()))
    receipt = asyncio.run(invoke(ctx, 'stage_dbt_source', schema='raw', table='staff'))
    proposal = ctx.read_proposal('```sql\nselect * from ' + receipt['source_expression'] + '\n```')
    assert proposal is not None and not proposal.dbt_drafts and ctx.validate_replacement(proposal) is None
    path = 'models/new.yml'
    live[path] = DbtFile('models: [{name: independent}]', '')
    assert ctx.validate_replacement(proposal) is None
    live[path] = DbtFile('sources: [{name: other, schema: raw, tables: [{name: staff}]}]', '')
    assert ctx.validate_replacement(proposal) is not None
    assert properties.read_bytes() == original.encode() and not (home / path).exists()


@pytest.mark.parametrize('changed', ['disabled', 'other_project'])
def test_previously_read_yaml_is_withheld_on_revoked_dispatch(tmp_path, changed):
    home = project(tmp_path)
    put(home, 'models/private.yml', 'note: original-project-text\n')
    ctx = scratch(tmp_path, home)
    result = asyncio.run(ctx.call_tool('read_dbt_yaml', {'path': 'models/private.yml'}))
    assert 'original-project-text' in result
    state = ctx.session.workspace['source_workspaces'][ctx.session.source_key()]
    if changed == 'disabled':
        state['dbt_enabled'] = False
    else:
        state['dbt_project_dir'] = str(tmp_path / 'another')
    withheld = ctx.guard_result('read_dbt_yaml', result)
    assert 'error' in json.loads(withheld) and 'original-project-text' not in withheld
    state['dbt_enabled'] = True
    state['dbt_project_dir'] = str(home)
    assert ctx.guard_result('read_dbt_yaml', result) == withheld


def test_project_change_after_review_blocks_existing_bundle(tmp_path):
    home = project(tmp_path)
    ctx = scratch(tmp_path, home)
    staged = asyncio.run(invoke(ctx, 'stage_dbt_source', schema='raw', table='orders'))
    proposal = ctx.read_proposal(f"```sql\nselect * from {staged['source_expression']}\n```")
    assert proposal is not None and ctx.validate_replacement(proposal) is None
    state = ctx.session.workspace['source_workspaces'][ctx.session.source_key()]
    state['dbt_project_dir'] = str(tmp_path / 'other')
    assert 'workspace changed' in ctx.validate_replacement(proposal)
    assert not list((home / 'models').iterdir())
