"""Exercise the SQLite example from the guide through publication, restore and download failure."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing, contextmanager
from hashlib import file_digest

import httpx
import pytest
from textual.widgets import Button, Input, Static

from datapug import pagila_sqlite
from datapug.ai import client
from datapug.storage import SettingsStore
from datapug.tui import dbt_setup
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen, YoloAccountScreen
from datapug.tui.setup_guide import ExampleProject, SetupGuide


async def open_example(app, pilot):
    guide = app.screen
    assert isinstance(guide, SetupGuide)
    if not guide.query_one("#guide-example").has_focus:
        await pilot.press("down", "down", "down")
    await pilot.press("enter")
    assert isinstance(app.screen, ExampleProject)
    await pilot.press("down", "enter")
    assert isinstance(app.screen, dbt_setup.DbtSetupScreen)
    assert app.screen.query_one("#dbt-setup-directory", Input).has_focus
    return app.screen


async def create_with_keyboard(app, screen, pilot, destination):
    screen.query_one("#dbt-setup-directory", Input).value = str(destination)
    create = screen.query_one("#dbt-setup-create", Button)
    for _ in range(len(screen.focus_chain)):
        if create.has_focus:
            break
        await pilot.press("tab")
    assert create.has_focus and app.get_widget_at(*create.content_region.center)[0] is create
    await pilot.press("enter")
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("provider_action", ["skip", "custom", "yolo"])
def test_keyboard_create_from_connected_workspace_and_restore(tmp_path, parquet_source, monkeypatch, credential_backend,
                                                           provider_action):
    state = tmp_path / "state"
    root = tmp_path / "Pagila SQLite"
    monkeypatch.setenv("DBT_PROFILES_DIR", str(tmp_path / "unrelated external profiles"))
    monkeypatch.setattr(client, "create_client", lambda *_: pytest.fail("Project creation contacted an AI provider"))
    session = Session({parquet_source.id: parquet_source}, data_dir=state)
    origin = session.source_key()
    session.save_workspace(source=origin, dialect="duckdb", document="select 'kept draft'")
    app = DataPugApp(session, start_setup=True)
    opened = []
    monkeypatch.setattr(app, "open_url", opened.append)

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            guide = app.screen
            screen = await open_example(app, pilot)
            assert not root.exists()
            assert session.source is parquet_source and not session.dbt_enabled
            await create_with_keyboard(app, screen, pilot, root)
            assert isinstance(app.screen, AIProviderScreen) and guide not in app.screen_stack
            assert session.source_key().startswith("dbt:")
            assert session.dbt_enabled and session.dbt_project_dir == str(root) and not session.source_connected()
            assert not session.workspace["source_workspaces"][origin].get("dbt_project_dir")
            assert any(page["source"] == origin and page["document"] == "select 'kept draft'"
                       for page in session.workspace["pages"])
            assert not session.history and not credential_backend.values and not (root / "target").exists()
            if provider_action == "custom":
                app.screen.query_one("#ai-provider-new", Button).focus()
                await pilot.press("enter")
                app.screen.query_one("#ai-provider-name", Input).value = "Local inference"
                app.screen.query_one("#ai-base-url", Input).value = "http://127.0.0.1:8080/v1"
                app.screen.query_one("#ai-model", Input).value = "project-model"
                app.screen.query_one("#ai-settings-save", Button).focus()
            elif provider_action == "yolo":
                await pilot.press("tab", "enter")
                assert isinstance(app.screen, YoloAccountScreen) and not opened
                await pilot.press("enter", "down", "down", "down", "enter")
                assert opened == ["https://yolo-auto.com/app"] and isinstance(app.screen, AIProviderScreen)
                key = app.screen.query_one("#ai-api-key", Input)
                assert key.has_focus and key.password
                key.value = "synthetic-yolo-project-key"
                app.screen.query_one("#ai-settings-save", Button).focus()
            else:
                assert app.screen.query_one("#ai-setup-skip", Button).has_focus
            await pilot.press("enter")
            assert app.screen is app.screen_stack[0] and app.editor.has_focus
            assert app._dbt_file and app._dbt_file["path"] == "README.md"
            assert "no native connection" in str(app.query_one("#source-version", Static).content)

    asyncio.run(scenario())
    assert SettingsStore(state).document["setup_guide"] == "completed"
    restored = Session(data_dir=state)
    assert restored.source_key() == session.source_key() and restored.dbt_project_dir == str(root)
    if provider_action == "custom":
        assert (restored.ai_config.base_url, restored.ai_config.model) == ("http://127.0.0.1:8080/v1", "project-model")
    elif provider_action == "yolo":
        assert (restored.ai_config.model, restored.ai_config.api_key) == ("yolo", "synthetic-yolo-project-key")
    else:
        assert not restored.active_ai_provider
    assert restored.dbt_runtime_path == pagila_sqlite.SQLITE_UV_RUNTIME and not restored.source_connected()
    target = restored.dbt_target_settings(str(root)).resolve(root, {"profile": "pagila_analytics"})
    assert target and target.adapter == "sqlite" and target.profiles_dir == root
    db = root / "pagila.sqlite3"
    with db.open("rb") as stream:
        assert file_digest(stream, "sha256").hexdigest() == pagila_sqlite.PAGILA_SQLITE_SHA256
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        assert con.execute("select count(*) from rental").fetchone() == (16044,)
        assert not con.execute("select 1 from sqlite_schema where name='stg_film'").fetchone()


def test_download_is_explicit_and_truncation_keeps_workspace(tmp_path, monkeypatch):
    root = tmp_path / "downloaded project"
    session = Session(data_dir=tmp_path / "state")
    origin = session.source
    app = DataPugApp(session, start_setup=True)
    monkeypatch.setattr(dbt_setup, "checkout_replica", lambda: None)
    requests = []

    def truncated(request):
        requests.append(request.url)
        return httpx.Response(200, stream=httpx.ByteStream(b"incomplete"))

    @contextmanager
    def stream(method, url, **kwargs):
        with httpx.Client(transport=httpx.MockTransport(truncated)) as client, client.stream(method, url, **kwargs) as r:
            yield r

    monkeypatch.setattr(httpx, "stream", stream)

    async def scenario():
        async with app.run_test(size=(72, 24)) as pilot:
            guide = app.screen
            screen = await open_example(app, pilot)
            screen.query_one("#dbt-setup-directory", Input).value = str(root)
            assert "GitHub" in str(screen.query_one("#dbt-setup-create-info", Static).content)
            await pilot.press("escape")
            assert not requests and not root.exists() and app.screen is guide
            screen = await open_example(app, pilot)
            await create_with_keyboard(app, screen, pilot, root)
            assert len(requests) == 1 and requests[0].host == "api.github.com"
            assert "Incomplete" in str(screen.query_one("#dbt-setup-message", Static).content)
            assert not root.exists() and session.source is origin and not session.dbt_enabled
            assert not session.history and not session.source_connected()
            await pilot.press("escape")
            assert app.screen is guide

    asyncio.run(scenario())
