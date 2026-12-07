"""Fresh example destinations and preservation of existing project workspaces."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from copy import deepcopy
from hashlib import file_digest
from pathlib import Path

import httpx
import pytest
from textual.widgets import Button, Input, Static

from datapug import pagila_sqlite
from datapug.ai import client
from datapug.tui.app import DataPugApp
from datapug.tui.dbt_setup import DbtSetupScreen, _example_directory
from datapug.tui.session import Session
from datapug.tui.setup_guide import ExampleProject, SetupGuide


@pytest.fixture
def example_workspace(tmp_path, parquet_source, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(client, "create_client", lambda *a, **kw: pytest.fail("Example setup contacted AI"))
    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: pytest.fail("Example setup contacted the network"))
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "state")
    session.save_ai_provider("Existing provider", client.AIConfig("https://example.invalid/v1", "offline"),
                             remember=False)
    session.update_settings(setup_guide="completed", ai_completion=False)
    return home, DataPugApp(session, start_setup=False)


async def open_sqlite_example(app, pilot):
    app.action_setup_guide()
    await pilot.pause()
    assert isinstance(app.screen, SetupGuide)
    assert await pilot.click("#guide-example")
    assert isinstance(app.screen, ExampleProject)
    assert await pilot.click("#example-sqlite")
    assert isinstance(app.screen, DbtSetupScreen)
    return app.screen


async def submit_example(app, pilot):
    app.screen.query_one("#dbt-setup-directory", Input).focus()
    await pilot.press("enter")
    await app.workers.wait_for_complete()
    await pilot.pause()


def snapshot_files(root):
    files = {}
    for path in root.rglob("*"):
        if path.is_file():
            with path.open("rb") as stream:
                files[path.relative_to(root)] = file_digest(stream, "sha256").hexdigest()
    return files


def test_repeated_sqlite_creation_preserves_projects_and_source_drafts(example_workspace):
    if pagila_sqlite.checkout_replica() is None:
        pytest.skip("Requires the existing Pagila SQLite checkout replica")
    home, app = example_workspace
    session = app.session
    origin = session.source_key()
    provider = session.active_ai_provider
    roots = [home / f"pagila_analytics_sqlite{suffix}" for suffix in ("", "_2", "_3")]
    keys = []
    source_ids = []
    first_snapshot = {}
    native_draft = "select 'native workspace draft'"
    project_draft = "select 'first example draft'"

    async def scenario():
        nonlocal first_snapshot
        async with app.run_test(size=(120, 40)) as pilot:
            app.editor.load_text(native_draft)
            await pilot.pause()
            native_page = app._document_identity
            first_page = None
            for index, root in enumerate(roots):
                screen = await open_sqlite_example(app, pilot)
                suggested = Path(screen.query_one("#dbt-setup-directory", Input).value).expanduser()
                assert suggested == root and not root.exists()
                await submit_example(app, pilot)
                assert app.screen is app.screen_stack[0], (index, str(screen.query_one("#dbt-setup-message", Static).content))
                assert session.active_ai_provider == provider
                assert session.dbt_project_dir == str(root) and session.dbt_enabled
                assert not session.source_connected() and session.source.con is None
                key = session.source_key()
                assert key.startswith("dbt:") and key not in keys
                assert session.active_id not in source_ids
                keys.append(key)
                source_ids.append(session.active_id)
                assert session.workspace["sources"][key]["id"] == session.active_id
                assert session.workspace["source_workspaces"][key]["dbt_project_dir"] == str(root)
                assert not session.history and not app.runs.records
                assert not (root / "target").exists()
                with closing(sqlite3.connect((root / "pagila.sqlite3").as_uri() + "?mode=ro", uri=True)) as con:
                    assert con.execute("select count(*) from rental").fetchone() == (16044,)
                    assert not con.execute("select 1 from sqlite_schema where name='stg_film'").fetchone()
                if index == 0:
                    model = root / "models" / "stg_film.sql"
                    model.write_text(model.read_text(encoding="utf-8") + "-- retained local model edit\n",
                                     encoding="utf-8")
                    with closing(sqlite3.connect(root / "pagila.sqlite3")) as con:
                        con.execute("update customer set first_name = 'RETAINED' where customer_id = 1")
                        con.commit()
                    first_snapshot = snapshot_files(root)
                    await pilot.press("ctrl+n")
                    assert app._dbt_file is None
                    app.editor.load_text(project_draft)
                    await pilot.pause()
                    first_page = app._document_identity
                else:
                    assert snapshot_files(roots[0]) == first_snapshot
                    with (root / "pagila.sqlite3").open("rb") as stream:
                        assert file_digest(stream, "sha256").hexdigest() == pagila_sqlite.PAGILA_SQLITE_SHA256
                    pages = {page["id"]: page for page in session.workspace["pages"]}
                    assert pages[first_page]["source"] == keys[0]
                    assert pages[first_page]["document"] == project_draft
                    assert pages[native_page]["source"] == origin
                    assert pages[native_page]["document"] == native_draft
            assert app.select_source(source_ids[0])
            app.open_page(first_page)
            await pilot.pause()
            assert session.source_key() == keys[0] and app.editor.text == project_draft
            assert snapshot_files(roots[0]) == first_snapshot
            assert app.select_source(next(source.id for source in session.sources.values()
                                          if session.source_key(source.id) == origin))
            app.open_page(native_page)
            await pilot.pause()
            assert app.editor.text == native_draft

    asyncio.run(scenario())
    restored = Session(data_dir=home.parent / "state")
    for key, root in zip(keys, roots):
        assert restored.workspace["sources"][key]["id"] in source_ids
        assert restored.workspace["source_workspaces"][key]["dbt_project_dir"] == str(root)
    assert snapshot_files(roots[0]) == first_snapshot


@pytest.mark.parametrize("example,folder", [("sqlite", "pagila_analytics_sqlite"),
                                            ("postgres", "pagila_analytics")])
def test_fresh_setup_skips_existing_empty_directories_files_and_projects(example_workspace, example, folder):
    home, app = example_workspace

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            app.push_screen(DbtSetupScreen(app, example=example))
            await pilot.pause()
            assert Path(app.screen.query_one("#dbt-setup-directory", Input).value).expanduser() == home / folder
            await pilot.press("escape")
            (home / folder).mkdir()
            (home / f"{folder}_2").write_bytes(b"unrelated file")
            project = home / f"{folder}_3"
            project.mkdir()
            (project / "dbt_project.yml").write_bytes(b"name: retained\n")
            before = snapshot_files(home)
            app.push_screen(DbtSetupScreen(app, example=example))
            await pilot.pause()
            destination = Path(app.screen.query_one("#dbt-setup-directory", Input).value).expanduser()
            assert destination == home / f"{folder}_4" and not destination.exists()
            assert snapshot_files(home) == before
            assert not tuple((home / folder).iterdir())
            await pilot.press("escape")

    asyncio.run(scenario())


@pytest.mark.parametrize("folder", ["pagila_analytics_sqlite", "pagila_analytics"])
def test_suggestion_skips_existing_and_dangling_symlinks(tmp_path, monkeypatch, folder):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    target = tmp_path / "retained"
    target.mkdir()
    try:
        (tmp_path / folder).symlink_to(target, target_is_directory=True)
        (tmp_path / f"{folder}_2").symlink_to(tmp_path / "missing", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable: {exc}")
    destination = Path(_example_directory(folder)).expanduser()
    assert destination == tmp_path / f"{folder}_3" and not destination.exists()
    assert (tmp_path / folder).is_symlink() and (tmp_path / f"{folder}_2").is_symlink()
    assert not tuple(target.iterdir())


@pytest.mark.parametrize("occupied", ["directory", "file", "late-collision"])
def test_explicit_or_newly_occupied_destination_refused_without_partial_overwrite(example_workspace, occupied):
    home, app = example_workspace
    session = app.session

    async def scenario():
        async with app.run_test(size=(120, 40)) as pilot:
            screen = await open_sqlite_example(app, pilot)
            directory = screen.query_one("#dbt-setup-directory", Input)
            if occupied == "late-collision":
                root = Path(directory.value).expanduser()
            else:
                root = home / "explicitly selected"
                directory.value = str(root)
            if occupied == "file":
                root.write_bytes(b"keep this existing file")
            else:
                root.mkdir()
                (root / "dbt_project.yml").write_bytes(b"name: retained_project\n")
                (root / "pagila.sqlite3").write_bytes(b"keep the existing database bytes")
                (root / "models").mkdir()
                (root / "models" / "customer.sql").write_bytes(b"select 'retained model'\n")
            before = snapshot_files(home)
            entries = set(home.iterdir())
            bookmarks = deepcopy(session.workspace["sources"])
            workspaces = deepcopy(session.workspace["source_workspaces"])
            source = session.source
            await submit_example(app, pilot)
            assert app.screen is screen
            assert screen.query_one("#dbt-setup-message", Static).content
            assert not screen.query_one("#dbt-setup-create", Button).disabled
            assert Path(directory.value).expanduser() == root
            assert snapshot_files(home) == before and set(home.iterdir()) == entries
            assert session.source is source
            assert session.workspace["sources"] == bookmarks
            assert session.workspace["source_workspaces"] == workspaces
            assert not app.runs.records and not session.history
            await pilot.press("escape")
            assert isinstance(app.screen, SetupGuide)

    asyncio.run(scenario())
