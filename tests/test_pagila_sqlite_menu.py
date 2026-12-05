"""Exercise the SQLite example from the guide through publication, restore and download failure."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing, contextmanager
from hashlib import file_digest

import httpx
from textual.widgets import Button, Input, Static

from datapug import pagila_sqlite
from datapug.tui import dbt_setup
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.setup_guide import ExampleProject, SetupGuide


async def open_example(app, pilot):
    guide = app.screen
    assert isinstance(guide, SetupGuide)
    if not guide.query_one("#guide-example").has_focus:
        await pilot.press("down", "down", "down")
    await pilot.press("enter")
    assert isinstance(app.screen, ExampleProject)
    await pilot.press("down", "down", "enter")
    assert isinstance(app.screen, dbt_setup.DbtSetupScreen)
    assert app.screen.query_one("#dbt-setup-directory", Input).has_focus
    return app.screen


async def review(screen, pilot, destination):
    screen.query_one("#dbt-setup-directory", Input).value = str(destination)
    await pilot.press("enter")
    assert screen.stage == 4 and not destination.exists()


async def approve(app, screen, pilot):
    create = screen.query_one("#dbt-setup-create", Button)
    for _ in range(len(screen.focus_chain)):
        if create.has_focus:
            break
        await pilot.press("tab")
    assert create.has_focus and app.get_widget_at(*create.content_region.center)[0] is create
    await pilot.press("enter")
    await app.workers.wait_for_complete()
    await pilot.pause()


def test_keyboard_create_from_connected_workspace_and_restore(tmp_path, parquet_source, monkeypatch, credential_backend):
    state = tmp_path / "state"
    root = tmp_path / "Pagila SQLite"
    monkeypatch.setenv("DBT_PROFILES_DIR", str(tmp_path / "unrelated external profiles"))
    session = Session({parquet_source.id: parquet_source}, data_dir=state)
    origin = session.source_key()
    session.save_workspace(source=origin, dialect="duckdb", document="select 'kept draft'")
    app = DataPugApp(session, start_setup=True)

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            guide = app.screen
            screen = await open_example(app, pilot)
            await review(screen, pilot, root)
            assert session.source is parquet_source and not session.dbt_enabled
            await approve(app, screen, pilot)
            assert app.screen is guide and session.source_key().startswith("dbt:")
            assert session.dbt_enabled and session.dbt_project_dir == str(root) and not session.source_connected()
            assert not session.workspace["source_workspaces"][origin].get("dbt_project_dir")
            assert any(page["source"] == origin and page["document"] == "select 'kept draft'"
                       for page in session.workspace["pages"])
            assert not session.history and not credential_backend.values and not (root / "target").exists()
            await pilot.press("escape")
            assert app.screen is not guide and app._dbt_file and app._dbt_file["path"] == "README.md"
            assert "no native connection" in str(app.query_one("#source-version", Static).content)

    asyncio.run(scenario())
    restored = Session(data_dir=state)
    assert restored.source_key() == session.source_key() and restored.dbt_project_dir == str(root)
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
            await review(screen, pilot, root)
            assert "GitHub" in str(screen.query_one("#dbt-setup-review-summary", Static).content)
            await pilot.press("escape")
            assert not requests and not root.exists() and app.screen is guide
            screen = await open_example(app, pilot)
            await review(screen, pilot, root)
            await approve(app, screen, pilot)
            assert len(requests) == 1 and requests[0].host == "api.github.com"
            assert "Incomplete" in str(screen.query_one("#dbt-setup-message", Static).content)
            assert not root.exists() and session.source is origin and not session.dbt_enabled
            assert not session.history and not session.source_connected()
            await pilot.press("escape")
            assert app.screen is guide

    asyncio.run(scenario())
