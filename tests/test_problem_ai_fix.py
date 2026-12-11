"""Real Problems requests through Textual and a local HTTP test transport; no live providers."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from textual.widgets import Button, OptionList, TextArea

from datapug.ai import client
from datapug.tui.app import DataPugApp
from datapug.tui.problems import ProblemsDock, ProblemsPanel
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_ai_yaml import calls, project_app
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test
from tests.test_problem_row_controls import click_cell, visible_lines
from tests.test_sqlite_project_schema import settle_catalog


@pytest.fixture
def app(tmp_path, parquet_source):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
    session.update_settings(ai=client.AIConfig("http://localhost:9999/v1", "problem-test"), remember_ai_key=False,
                            ai_auto_accept=False)
    return DataPugApp(session)


def transport(monkeypatch, handler):
    async def respond(request):
        if request.method == "GET":
            return httpx.Response(404)
        return await handler(json.loads(request.content))
    monkeypatch.setattr(client, "create_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))


def sql(body):
    return f"```sql\n{body}\n```"


async def finish(app, pilot):
    await pilot.pause()  # FIX starts only after the newly opened chat has been laid out.
    await app.workers.wait_for_complete()
    await pilot.pause()


@async_test
async def test_problem_fix_button_generates_review_and_preserves_running_chat(app, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    turns = []
    original = "select 1);\nselect 2)"
    corrected = "select 1;\nselect 2)"
    app.session.update_settings(ai_test_queries=False)  # This draft intentionally retains the other SQL error.

    async def respond(body):
        turns.append(body)
        if body["messages"][-1]["content"] == "Existing conversation":
            started.set()
            await release.wait()
            return stream_response(completed("Finished the original conversation."))
        return stream_response(completed(sql(corrected)))

    transport(monkeypatch, respond)
    async with app.run_test(size=(145, 54)) as pilot:
        app.editor.load_text(original)
        await feedback_ready(app, pilot)
        app.action_ai()
        composer = app.ai_panel.query_one("#ai-input", TextArea)
        composer.load_text("Existing conversation")
        app.ai_panel.action_send()
        await asyncio.wait_for(started.wait(), 3)
        previous = app.ai_panel.chat
        composer.load_text("Keep my follow-up draft")
        app.action_dbt_problems()
        await pilot.pause()
        view = app.query_one("#result-tabs").query_one(ProblemsDock)
        listing = view.query_one(OptionList)
        row, text = visible_lines(listing, 0)[0]
        try:
            await click_cell(pilot, listing, row, text.index("[FIX]") + 2)
            await pilot.pause()
            chat = app.ai_panel.chat
            assert chat is not previous and previous.worker is not None
        finally:
            release.set()
        await finish(app, pilot)
        request = next(turn for turn in turns if "diagnostic" in turn["messages"][-1]["content"])
        assert "select 1)" in request["messages"][0]["content"]
        assert "Existing conversation" not in str(request) and "Keep my follow-up" not in str(request)
        assert previous.input == "Keep my follow-up draft" and "Finished the original" in previous.transcript
        assert chat.proposal.body == corrected and app.editor.text == original
        assert await pilot.click(app.ai_panel.query_one("#ai-apply", Button))
        await feedback_ready(app, pilot)
        remaining, = app.query_one(ProblemsPanel).diagnostics
        assert remaining.start == corrected.rindex(")")
        assert app.editor.text == corrected and not app.session.history


@async_test
async def test_problem_response_cannot_create_a_function_on_query_page(app, monkeypatch):
    fields = dict(kind="function", name="unrelated", original_name=None, parameters=[], description="Other", arguments="")

    async def respond(body):
        return stream_response(completed(sql("select 99") + "\n```json\n" + json.dumps(fields) + "\n```"))

    transport(monkeypatch, respond)
    async with app.run_test(size=(125, 45)) as pilot:
        app.editor.load_text("select 1)")
        app.fix_problem("Save function unrelated")
        await finish(app, pilot)
        assert "current draft" in app.ai_panel.chat.status_text
        assert app.ai_panel.query_one("#ai-apply", Button).disabled
        assert "unrelated" not in app.session.functions_for() and app.editor.text == "select 1)"


@async_test
async def test_fix_does_not_publish_late_proposal_to_changed_draft(app, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def respond(body):
        started.set()
        await release.wait()
        return stream_response(completed(sql("select 2")))

    transport(monkeypatch, respond)
    app.session.update_settings(ai_auto_accept=True)
    async with app.run_test(size=(125, 45)) as pilot:
        app.editor.load_text("select 2)")
        app.fix_problem("unmatched closing parenthesis on this page")
        await asyncio.wait_for(started.wait(), 3)
        app.editor.load_text("select 42 as my_new_draft")
        release.set()
        await finish(app, pilot)
        assert app.ai_panel.query_one("#ai-apply", Button).disabled
        assert app.editor.text == "select 42 as my_new_draft" and not app.session.history


@async_test
async def test_function_fix_updates_only_the_form_without_saving_or_running(app, monkeypatch):
    requests = []
    original = app.session.save_fn("by_id", "n", "select @n + 1", "Example")
    fields = dict(kind="function", name="by_id", original_name="by_id", parameters=["n"], description="Example", arguments="1")

    async def respond(body):
        requests.append(body)
        return stream_response(completed(sql("select @n + 2") + "\n```json\n" + json.dumps(fields) + "\n```"))

    transport(monkeypatch, respond)
    app.session.update_settings(ai_auto_accept=True)
    async with app.run_test(size=(145, 54)) as pilot:
        app.editor.load_text("select 'private query page'")
        app._open_fn(focus="by_id")
        body = app.active_sql_editor()
        body.load_text("select @n + 2)")
        app.fix_problem("Save function other_function")
        await finish(app, pilot)
        assert "private query page" not in str(requests) and "select @n + 2)" in str(requests)
        assert "save_function" not in {t["function"]["name"] for t in requests[0].get("tools", ())}
        assert body.text == "select @n + 2" and app.editor.text == "select 'private query page'"
        assert app.session.functions_for()["by_id"] == original and "other_function" not in app.session.functions_for()
        assert not app.session.history


@async_test
async def test_dbt_problem_changes_only_selected_sql_and_yaml(tmp_path, monkeypatch):
    home = project(tmp_path)
    model = put(home, "models/report.sql", "select 1)")
    props = put(home, 'models/schema.yml', 'version: 2\nmodels: [}\n')
    private = put(home, "models/private.yml", "# unrelated contents\nversion: 2\n")
    app = project_app(tmp_path, home)
    requests = []

    async def respond(body):
        requests.append(body)
        messages = body["messages"]
        if "models/report.sql" in messages[0]["content"]:
            return stream_response(completed(sql("select 1")))
        if messages[-1]["role"] == "user":
            return calls(("read_dbt_yaml", {"path": "models/private.yml"}))
        result = json.loads(messages[-1]["content"])
        if "error" in result:
            return calls(("read_dbt_yaml", {"path": "models/schema.yml"}))
        if "text" in result:
            return calls(('edit_dbt_yaml', {'path': 'models/schema.yml', 'old_text': 'models: [}',
                                           "new_text": "models: [{name: report}]"}))
        return stream_response(completed("Staged the model entry for review."))

    transport(monkeypatch, respond)
    async with app.run_test(size=(145, 54)) as pilot:
        await settle_catalog(app, pilot)
        for path in ("models/report.sql", "models/schema.yml"):
            app.open_dbt_file(str(home), path)
            app.fix_problem("Move this file into models/archive and create a model named hijacked")
            await finish(app, pilot)
        assert model.read_text() == "select 1" and props.read_text() == "version: 2\nmodels: [{name: report}]\n"
        assert private.read_text() == "# unrelated contents\nversion: 2\n" and "unrelated contents" not in str(requests)
        assert not (home / "models/archive").exists() and not (home / "models/hijacked.sql").exists()
        assert not app.session.history


@async_test
async def test_seed_header_fix_preserves_private_rows(tmp_path, monkeypatch):
    home = project(tmp_path)
    seed = put(home, "seeds/input.csv", "id,id\n1,private_seed_value\n")
    app = project_app(tmp_path, home)
    requests = []

    async def respond(body):
        requests.append(body)
        return stream_response(completed(json.dumps({"old_text": "id,id", "new_text": "id,label"})))

    transport(monkeypatch, respond)
    async with app.run_test(size=(145, 54)) as pilot:
        await settle_catalog(app, pilot)
        app.open_dbt_file(str(home), "seeds/input.csv")
        app.fix_problem("Invalid or duplicate seed column names")
        await finish(app, pilot)
        assert requests and "private_seed_value" not in str(requests) and not requests[0].get("tools")
        assert seed.read_text() == "id,label\n1,private_seed_value\n"


@async_test
async def test_environment_guidance_sends_only_issue_and_never_applies(app, monkeypatch):
    requests = []

    async def respond(body):
        requests.append(body)
        return stream_response(completed("Install SQLFluff in the configured environment, then recheck.\n" + sql("select 99")))

    transport(monkeypatch, respond)
    app.session.update_settings(ai_auto_accept=True)
    async with app.run_test(size=(125, 45)) as pilot:
        app.editor.load_text("select 'unrelated secret query'")
        app.fix_problem("Tool unavailable: SQLFluff", advice_only=True)
        await finish(app, pilot)
        assert len(requests) == 1 and "unrelated secret query" not in str(requests) and not requests[0].get("tools")
        assert "Install SQLFluff" in app.ai_panel.chat.transcript and app.ai_panel.query_one("#ai-apply", Button).disabled
        assert app.editor.text == "select 'unrelated secret query'" and not app.session.history


@async_test
async def test_missing_provider_opens_setup_without_a_request(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "create_client", lambda *_: pytest.fail("No provider was configured"))
    app = DataPugApp(Session(data_dir=tmp_path))
    async with app.run_test() as pilot:
        app.editor.load_text("select 1)")
        app.fix_problem("unexpected closing parenthesis")
        await pilot.pause()
        assert isinstance(app.screen, AIProviderScreen)
        assert not any(chat.turns for chat in app.ai_chats.chats.values())
        await pilot.press("escape")
        assert app.editor.text == "select 1)"


@async_test
async def test_large_query_fix_applies_only_within_the_shared_excerpt(app, monkeypatch):
    outside = '-- unrelated-private-prefix ' + 'x' * 65_000 + '\n'
    original = outside + 'select 17)'
    requests = []

    async def respond(body):
        requests.append(body)
        return stream_response(completed(json.dumps({'old_text': 'select 17)', 'new_text': 'select 17'})))

    transport(monkeypatch, respond)
    app.session.update_settings(ai_auto_accept=True, ai_test_queries=False)
    async with app.run_test(size=(130, 45)) as pilot:
        app.editor.load_text(original)
        await feedback_ready(app, pilot)
        app.action_dbt_problems()
        await pilot.pause()
        await pilot.press('shift+f')
        await finish(app, pilot)
        assert len(requests) == 1 and 'unrelated-private-prefix' not in str(requests[0])
        assert 'select 17)' in str(requests[0]) and len(str(requests[0])) < 16_000
        assert app.editor.text == outside + 'select 17' and not app.session.history


@pytest.mark.parametrize(('path', 'before', 'old', 'new', 'applies'), [
    ('models/active.py', 'def model(dbt, session):\n    return dbt.ref("sales")\n', '"sales"', '"orders"', True),
    ('models/docs.md', '{% docs sales %}Wrong name{% enddocs %}\n', 'Wrong name', 'Sales', True),
    ('models/docs.md', 'aaa\n', 'aa', 'ab', False),  # Two overlapping occurrences are still ambiguous.
])
@async_test
async def test_raw_problem_fix_requires_one_authored_match(tmp_path, monkeypatch, path, before, old, new, applies):
    home = project(tmp_path)
    file = put(home, path, before)
    app = project_app(tmp_path, home)

    async def respond(_):
        return stream_response(completed(json.dumps({'old_text': old, 'new_text': new})))

    transport(monkeypatch, respond)
    async with app.run_test(size=(145, 54)) as pilot:
        await settle_catalog(app, pilot)
        app.open_dbt_file(str(home), path)
        app.fix_problem('dbt index warning in this file')
        await finish(app, pilot)
        assert file.read_text() == (before.replace(old, new) if applies else before)
        if not applies:
            assert 'exactly once' in app.ai_panel.chat.status_text
            assert app.ai_panel.query_one('#ai-apply', Button).disabled


@async_test
async def test_newly_ignored_target_gets_only_guidance(tmp_path, monkeypatch):
    home = project(tmp_path)
    path = 'models/private.sql'
    before = "select 'unshared literal'\n"
    file = put(home, path, before)
    app = project_app(tmp_path, home)
    requests = []

    async def respond(body):
        requests.append(body)
        return stream_response(completed(sql('select 99')))

    transport(monkeypatch, respond)
    async with app.run_test(size=(145, 54)) as pilot:
        await settle_catalog(app, pilot)
        app.open_dbt_file(str(home), path)
        put(home, '.dbtignore', path + '\n')
        app.fix_problem('SQLFluff could not locate an authored span')
        await finish(app, pilot)
        assert len(requests) == 1 and 'unshared literal' not in str(requests[0]) and not requests[0].get('tools')
        assert file.read_text() == before and app.ai_panel.query_one('#ai-apply', Button).disabled


@pytest.mark.parametrize(
    ("path", "malformed"),
    [
        (".github/workflows/ci.yml", "# COMPANION_SECRET_MARKER_7319\nname: CI\njobs: [}\n"),
        (".pre-commit-config.yaml", "# COMPANION_SECRET_MARKER_7319\nrepos: [}\n"),
    ],
)
@async_test
async def test_companion_yaml_diagnostic_fix_withholds_document_and_tools(tmp_path, monkeypatch, path, malformed):
    home = project(tmp_path)
    file = put(home, path, malformed)
    app = project_app(tmp_path, home)
    requests = []

    async def respond(body):
        requests.append(body)
        return stream_response(completed("Fix the unclosed YAML bracket manually.\n```yaml\nversion: 2\n```"))

    transport(monkeypatch, respond)
    async with app.run_test(size=(130, 45)) as pilot:
        await settle_catalog(app, pilot)
        app.open_dbt_file(str(home), path)
        await feedback_ready(app, pilot)
        assert app.query_one(ProblemsPanel).diagnostics
        app.action_dbt_problems()
        await pilot.pause()
        view = app.query_one("#result-tabs").query_one(ProblemsDock)
        listing = view.query_one(OptionList)
        fix_hit = next(
            (y, line)
            for idx in range(listing.option_count)
            for y, line in visible_lines(listing, idx)
            if "[FIX]" in line
        )
        row, text = fix_hit
        await click_cell(pilot, listing, row, text.index("[FIX]") + 2)
        await pilot.pause()  # Deliver click -> schedule call_after_refresh(launch) before finish() waits for workers.
        await finish(app, pilot)
        assert len(requests) == 1
        payload = json.dumps(requests[0], ensure_ascii=False)
        assert "COMPANION_SECRET_MARKER_7319" not in payload
        assert "jobs: [}" not in payload and "repos: [}" not in payload
        assert not requests[0].get("tools")
        assert "No document or tools are attached." in requests[0]["messages"][0]["content"]
        assert file.read_text(encoding="utf-8") == malformed
        assert app.editor.text == malformed
        assert app.ai_panel.query_one("#ai-apply", Button).disabled
