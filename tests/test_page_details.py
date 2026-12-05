"""Metadata generation commits only complete responses to unchanged pages."""
import asyncio
import json

import httpx
import pytest
from textual.widgets import Input, TextArea
from textual.worker import WorkerCancelled

from datapug.ai import client
from datapug.ai.page_details import generate_details
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_ai_client import CONFIG, completed, stream_response
from tests.toolbar_support import choose_action


def test_details_generation_saves_metadata_without_changing_or_running_query(tmp_path, monkeypatch):
    def respond(request):
        payload = json.loads(request.content)
        assert "tools" not in payload
        assert json.loads(payload["messages"][-1]["content"])["document"] == "SELECT * FROM events LIMIT 3"
        return stream_response(completed(json.dumps({"title": "Event preview", "description": "The first three events."})))

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    session = Session(data_dir=tmp_path)
    session.ai_config = CONFIG
    app = DataPugApp(session)

    async def scenario():
        async with app.run_test(size=(150, 48)) as pilot:
            await pilot.pause()
            app.editor.load_text("SELECT * FROM events LIMIT 3")
            await choose_action(app, pilot, "page-details-toggle")
            await pilot.click("#page-details-generate")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.query_one("#page-name", Input).value == "Event preview"
            assert app.query_one("#page-description", TextArea).text == "The first three events."
            assert app.editor.text == "SELECT * FROM events LIMIT 3"
            assert not session.history
            usage = session.ai_usage()["utility"]
            assert (usage["requests"], usage["total_tokens"], usage["accepts"]) == (1, 10, 1)
            assert (usage["manual_accepts"], usage["auto_accepts"]) == (0, 1)
            # A page switch before debounced messages dispatch must keep both fields.
            app.query_one("#page-description", TextArea).load_text("Edited description")
            first_id = app._document_identity
            app.action_new_query()
            app.open_page(first_id)
            assert app.query_one("#page-description", TextArea).text == "Edited description"
            app.exit()

    asyncio.run(scenario())
    restored = Session(data_dir=tmp_path)
    assert restored.ai_usage()["utility"]["accepts"] == 1
    page = next(page for page in restored.workspace["pages"] if page["title"] == "Event preview")
    assert page["description"] == "Edited description"


@pytest.mark.parametrize("interrupt", ["edit", "switch", "cancel", "provider-roundtrip"])
def test_inflight_metadata_never_overwrites_changed_or_cancelled_target(tmp_path, monkeypatch, interrupt):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def respond(request):
            started.set()
            await release.wait()
            return stream_response(completed(json.dumps({"title": "Late title", "description": "Late description"})))

        monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        session = Session(data_dir=tmp_path)
        session.ai_config = CONFIG
        app = DataPugApp(session)
        async with app.run_test(size=(150, 48)) as pilot:
            await pilot.pause()
            app.editor.load_text("SELECT * FROM events LIMIT 3")
            await choose_action(app, pilot, "page-details-toggle")
            app.query_one("#page-name", Input).value = "Keep this"
            await pilot.click("#page-details-generate")
            await asyncio.wait_for(started.wait(), 3)
            if interrupt == "edit":
                app.query_one("#page-name", Input).value = "My edit"
            elif interrupt == "switch":
                await choose_action(app, pilot, "query-new")
            elif interrupt == "provider-roundtrip":
                first = session.save_ai_provider("First", CONFIG, remember=False)
                session.save_ai_provider("Second", CONFIG, remember=False)
                session.select_ai_provider(first)
            else:
                await pilot.click("#page-details-cancel")
            release.set()
            try:
                await app.workers.wait_for_complete()
            except WorkerCancelled:
                assert interrupt in {"switch", "cancel"}
            await pilot.pause()
            app._flush_workspace()
            assert all(page["title"] != "Late title" for page in session.workspace["pages"])
            expected = {"edit": "My edit", "switch": "", "cancel": "Keep this", "provider-roundtrip": "Keep this"}[interrupt]
            assert app.query_one("#page-name", Input).value == expected
            assert not session.history
            assert session.ai_usage()["utility"]["requests"] == 1
            assert session.ai_usage()["utility"]["accepts"] == 0

    asyncio.run(scenario())


def test_invalid_metadata_response_is_rejected_atomically(monkeypatch):
    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: stream_response(completed(
            json.dumps({"title": "Valid title", "description": ["not a string"]}))))))
    with pytest.raises(client.AIError, match="invalid page details"):
        asyncio.run(generate_details(CONFIG, "SELECT * FROM events"))


def test_decoded_credential_in_metadata_does_not_change_fields_or_workspace(tmp_path, monkeypatch):
    escaped = "".join(f"\\u{ord(ch):04x}" for ch in CONFIG.api_key)
    answer = '{"title":"Replacement","description":"' + escaped + '"}'
    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: stream_response(completed(answer)))))
    session = Session(data_dir=tmp_path)
    session.save_ai_provider("Offline test", CONFIG, remember=False)
    app = DataPugApp(session)

    async def scenario():
        async with app.run_test(size=(150, 48)) as pilot:
            await pilot.pause()
            app.editor.load_text("SELECT 1")
            await choose_action(app, pilot, "page-details-toggle")
            app.query_one("#page-name", Input).value = "Keep this"
            app.query_one("#page-description", TextArea).load_text("Keep both fields")
            app.query_one("#page-details-generate").focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.query_one("#page-name", Input).value == "Keep this"
            assert app.query_one("#page-description", TextArea).text == "Keep both fields"
            assert session.ai_usage()["utility"]["requests"] == 1
            assert session.ai_usage()["utility"]["accepts"] == 0
            app._flush_workspace()

    asyncio.run(scenario())
    assert CONFIG.api_key not in json.dumps(Session(data_dir=tmp_path).workspace)
