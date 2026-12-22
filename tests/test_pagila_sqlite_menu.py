"""Exercise the SQLite example from the guide through publication, restore and download failure."""
from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from hashlib import file_digest

import httpx
import pytest
from textual.widgets import Button, Input, OptionList, Select, Static, TabbedContent, TextArea, Tree

from datapug_dbt import pagila_sqlite
from datapug.ai import client
from datapug.git import git_status
from datapug_dbt.dbt_setup import setup_directory
from datapug_dbt.pagila_project import load_pagila
from datapug.storage import SettingsStore
from datapug_dbt.tui import dbt_setup
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtRunOptionsForm, DbtRunScreen
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen, YoloAccountScreen
from datapug.tui.setup_guide import ExampleProject, SetupGuide
from tests.toolbar_support import assert_empty_editor, choose_action, choose_run_mode


async def open_example(app, pilot):
    guide = app.screen
    assert isinstance(guide, SetupGuide)
    example = guide.query_one("#guide-example", Button)
    for _ in guide.focus_chain:
        if example.has_focus:
            break
        await pilot.press("down")
    assert example.has_focus
    await pilot.press("enter")
    assert isinstance(app.screen, ExampleProject)
    await pilot.press("down", "down")
    assert app.screen.query_one("#example-sqlite", Button).has_focus
    await pilot.press("enter")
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


async def completed_run(app, pilot, count):
    async with asyncio.timeout(60):
        while len(app.runs.records) < count or app.runs.busy or app.runs.records[0].status == "running":
            await pilot.pause(.05)
    assert app.screen is app.screen_stack[0] and app.runs_panel.is_on_screen
    assert len(app.runs.records) == count
    return app.runs.records[0]


def test_trial_opens_blank_query_and_keeps_it_on_missing_runtime(tmp_path, monkeypatch, pagila_starter):
    state = tmp_path / "state"
    root = tmp_path / "Film count"
    session = Session(data_dir=state)
    app = DataPugApp(session, show_opening=True)
    sql = "select count(*) as films from main.film"
    monkeypatch.setattr(client, "create_client", lambda *_: pytest.fail("Trial contacted an AI provider"))

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            await pilot.press("escape", "enter")
            screen = app.screen
            assert isinstance(screen, dbt_setup.DbtSetupScreen) and screen.example == "sqlite"
            assert not root.exists() and not session.dbt_enabled
            for selector in ("#dbt-setup-create-info", "#dbt-setup-directory", "#dbt-setup-git",
                             "#dbt-setup-exercise", "#dbt-setup-create"):
                control = screen.query_one(selector)
                assert control.is_on_screen and app.get_widget_at(*control.region.center)[0] is control
            await create_with_keyboard(app, screen, pilot, root)
            assert app.screen is app.screen_stack[0] and app.editor.has_focus and app.editor.is_on_screen
            assert not app.editor.text and app._document_identity and app._dbt_file is None
            hint = app.query_one("#first-query-hint", Static)
            assert hint.is_on_screen and sql in str(hint.content) and "Ctrl+Enter" in str(hint.content)
            assert app.query_one("#run-query", Button).render_line(0).text.strip() == "RUN SQL"
            assert not session.history and not app.runs.records and not app._main_outcome
            assert session.dbt_project_dir == str(root) and not session.source_connected()
            assert not (root / "target").exists() and not session.ai_providers
            scratch = app._document_identity
            readme = next(p for p in session.workspace["pages"] if p.get("dbt_file", {}).get("path") == "README.md")
            assert readme["id"] in app._open_pages
            app.open_page(readme["id"])
            await pilot.pause()
            assert not hint.display and app.editor.text == (root / "README.md").read_text("utf-8")
            app.open_page(scratch)
            await pilot.pause()
            assert hint.display and app.editor.has_focus and not app.editor.text
            monkeypatch.setenv("PATH", "")
            app.editor.insert(sql)
            await pilot.press("ctrl+enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app._main_outcome and "uv" in app._main_outcome.error
            assert app.editor.text == sql and app.screen is app.screen_stack[0]
            assert not session.history and not app.runs.records and not session.source_connected()
        restored = Session(data_dir=state)
        assert restored.setup_guide == "completed" and restored.workspace["document"] == sql

    asyncio.run(scenario())


@pytest.mark.skipif(shutil.which("git") is None, reason="Requires local Git")
@pytest.mark.parametrize(("with_provider", "trial"), [(False, False), (True, False), (False, True)])
def test_exercise_drafts_without_sending_and_branches_from_clean_starter(tmp_path, monkeypatch, with_provider,
                                                                        trial, pagila_starter):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    root = tmp_path / "Pagila exercise"
    session = Session(data_dir=tmp_path / "state")
    if with_provider:
        session.save_ai_provider("Existing provider", client.AIConfig("https://example.invalid/v1", "offline"),
                                 remember=False)
    app = DataPugApp(session, start_setup=True)

    async def scenario():
        async with app.run_test(size=(132, 48)) as pilot:
            if trial:
                assert await pilot.click("#guide-try")
                screen = app.screen
            else:
                screen = await open_example(app, pilot)
            assert await pilot.click("#dbt-setup-git")
            assert await pilot.click("#dbt-setup-exercise")
            await create_with_keyboard(app, screen, pilot, root)
            if not with_provider:
                assert await pilot.click("#ai-setup-skip")
                await pilot.pause()
            assert not (root / ".git").exists()
            # A real initial commit must not capture local state or build output.
            (root / ".env").write_text("LOCAL_ONLY=1\n", encoding="utf-8")
            (root / "target").mkdir()
            (root / "target/manifest.json").write_text("{}", encoding="utf-8")
            assert await pilot.click("#init-git-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.git_badge.wait_for_refresh()
            baseline = git_status(root)
            assert baseline and baseline.head and baseline.branch == "main" and not baseline.changes
            assert not baseline.remotes
            tracked = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=root,
                                              text=True).splitlines()
            assert {"README.md", "models/stg_staff.sql", "models/stg_rental.sql"} <= set(tracked)
            assert {"pagila.sqlite3", "profiles.yml", ".env", "target/manifest.json"}.isdisjoint(tracked)

            await pilot.press("alt+g")
            await app.workers.wait_for_complete()
            app.screen.query_one("#git-branch-name", Input).value = "feature/staff-rentals"
            assert await pilot.click("#git-create-branch")
            await app.workers.wait_for_complete()
            await pilot.press("escape")
            branch = git_status(root)
            assert branch and branch.branch == "feature/staff-rentals" and branch.head == baseline.head
            assert not branch.changes and not app.runs.records and not app.session.history
            chat = app.ai_panel.chat
            assert chat and chat.model_folder == "models/marts" and chat.input
            composer = app.ai_panel.query_one("#ai-input", TextArea)
            assert composer.is_on_screen and composer.text == chat.input
            composer.focus()
            await pilot.press("end", "!")
            assert "!" in composer.text
            assert not (root / "models/marts/dim_staff.sql").exists()
            assert not (root / "models/marts/fct_rentals.sql").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("provider_action", ["skip", "custom", "yolo"])
def test_keyboard_create_from_connected_workspace_and_restore(tmp_path, parquet_source, monkeypatch, credential_backend,
                                                           provider_action, pagila_starter):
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
                app.screen.query_one("#ai-setup-yolo", Button).focus()
                await pilot.press("enter")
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
            assert not (root / ".git").exists()
            assert "no native connection" in str(app.query_one("#source-version", Static).content)
            await app.workers.wait_for_complete()
            assert session.dialect == app.editor.dialect == "sqlite"
            assert any(table.name == '"main"."customer"' for table in session.schema.tables)
            if not app.query_one("#explorer-slot").display:
                await pilot.press("alt+1")
            app.query_one("#explorer-tabs", TabbedContent).active = "tab-schema"
            await pilot.pause()
            tree = app.query_one("#schema-tree", Tree)
            assert tree.is_on_screen
            customer = next(node for node in tree.root.children
                            if node.data and node.data.get("name") == '"main"."customer"')
            customer.expand()
            await pilot.pause()
            assert any(node.data and node.data.get("name") == "customer_id" for node in customer.children)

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


def test_close_pagila_readme_and_open_selection(tmp_path, pagila_starter):
    root = tmp_path / "pagila_analytics"
    session = Session(data_dir=tmp_path / "state")
    app = DataPugApp(session, start_setup=True)

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            setup = await open_example(app, pilot)
            await create_with_keyboard(app, setup, pilot, root)
            await pilot.press("enter")  # Skip optional AI setup.
            readme = root / "README.md"
            original = readme.read_bytes()
            readme_page = app._document_identity
            assert app.editor.has_focus and app.editor.text == readme.read_text("utf-8")

            await pilot.press("alt+w")
            assert_empty_editor(app)
            await pilot.press("ctrl+n")
            assert app.editor.has_focus and not app.editor.text
            await pilot.press("backslash", *"dbt-selection", session.completion_keys["completion_accept"])
            assert app.screen is app.screen_stack[0] and app.runs_panel.query_one(DbtRunOptionsForm).is_on_screen
            await pilot.press("escape")
            assert await pilot.click("#assistant-close")
            assert await pilot.click("#dbt-close-file")
            assert_empty_editor(app)

            app.open_dbt_file(str(root), "models/stg_film.sql")
            model_page = app._document_identity
            app.open_page(readme_page)
            await pilot.pause()
            assert app.editor.text == readme.read_text("utf-8")
            assert await pilot.click("#dbt-close-file")
            assert app.editor.has_focus and app._document_identity == model_page

            await choose_action(app, pilot, "dbt-close-file")
            assert_empty_editor(app)
            assert readme.read_bytes() == original and not session.history and not (root / "target").exists()

    asyncio.run(scenario())


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
def test_opened_sqlite_project_runs_query_and_test_file(tmp_path, monkeypatch, pagila_starter):
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.delenv("DBT_PROFILES_DIR", raising=False)
    home = tmp_path / "SQLite Pagila with spaces"
    load_pagila(setup_directory(home), "sqlite").write()
    state = tmp_path / "empty state"
    session = Session(dbt_root=home, data_dir=state)  # Like datapug . outside the setup wizard.
    app = DataPugApp(session)
    path = "tests/valid_row_count.sql"
    test_id = "test.pagila_analytics.valid_row_count"
    failing_sql = "select 1 as unexpected_row"

    async def visit_failed_test(ide, pilot, passed, failed):
        assert ide._dbt_file is None
        page = ide._document_identity
        ide.show_runs()
        await pilot.pause()
        history = ide.runs_panel.query_one("#runs-history", Select)
        history.value = passed.id
        await pilot.pause()
        nodes = ide.runs_panel.query_one("#runs-nodes", OptionList)
        assert nodes.get_option("model.pagila_analytics.stg_film") is not None
        history.value = failed.id
        await pilot.pause()
        index = nodes.get_option_index(test_id)
        x = nodes.content_region.x
        y = next(y for y in range(nodes.content_region.y, nodes.content_region.bottom)
                 if ide.screen.get_style_at(x, y).meta.get("option") == index)
        offset = (x - nodes.region.x, y - nodes.region.y)
        assert await pilot.click(nodes, offset=offset)
        assert ide._document_identity == page and ide._dbt_file is None
        assert await pilot.click(nodes, offset=offset, control=True)
        await pilot.pause()
        assert ide._document_identity != page and ide._dbt_file is None
        assert failing_sql in ide.editor.text
        nodes.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert ide._dbt_file["project_dir"] == str(home)
        assert ide._dbt_file["path"] == path and ide.editor.text == failing_sql

    async def scenario():
        async with app.run_test(size=(128, 42)) as pilot:
            await app.workers.wait_for_complete()
            grid = app.query_one("#output-slot #results-table", ResultsTable)

            async def query(sql, column):
                app.editor.load_text(sql)
                app.editor.focus()
                await pilot.press("ctrl+enter")
                async with asyncio.timeout(45):
                    while grid.raw_columns != (column,):
                        if app._dbt_query_task is None and app._main_outcome and app._main_outcome.error:
                            pytest.fail(app._main_outcome.error)
                        await pilot.pause(.05)
                assert grid.is_on_screen and grid.raw_rows == ((1000,),)
                assert grid.region.y >= app.editor.region.bottom

            assert not session.dbt_runtime_path and not (home / "target").exists()
            await query("select count(*) as films from main.film;", "films")
            app.open_dbt_file(str(home), path)
            await pilot.pause()
            assert not app.runs.records and not (home / "target").exists()
            assert str(app.query_one("#run-query", Button).label) == "Build & test"
            assert await pilot.click("#run-query")
            passed = await completed_run(app, pilot, 1)
            assert (passed.status, passed.exit_code) == ("success", 0), passed.messages
            assert {uid: node.status for uid, node in passed.nodes.items()} == {
                "model.pagila_analytics.stg_film": "success", "model.pagila_analytics.pagila_analytics_row_count": "success",
                test_id: "pass"}
            await pilot.press("ctrl+n")
            await query("select row_count from main.pagila_analytics_row_count;", "row_count")
            query_page = app._document_identity
            app.open_dbt_file(str(home), path)
            app.editor.load_text(failing_sql)
            assert [r.id for r in app.runs.records] == [passed.id]
            await choose_run_mode(app, pilot, "dbt-test-file")
            failed = await completed_run(app, pilot, 2)
            assert (failed.status, failed.exit_code) == ("failed", 1), failed.messages
            assert {uid: node.status for uid, node in failed.nodes.items()} == {test_id: "fail"}
            assert failed.nodes[test_id].path == path and failed.nodes[test_id].revision
            assert failed.nodes[test_id].reason.startswith("1 failure reported.")
            assert all("dbt debug" not in message for message in failed.messages)
            app.open_page(query_page)
            await pilot.pause()
            await visit_failed_test(app, pilot, passed, failed)
            app.open_page(query_page)
            await pilot.pause()
            assert not session.source_connected() and not session.history

        reopened = DataPugApp(Session(data_dir=state))
        async with reopened.run_test(size=(128, 42)) as pilot:
            await reopened.workers.wait_for_complete()
            await pilot.pause()
            assert reopened.editor.text == "select row_count from main.pagila_analytics_row_count;"
            restored_failure, restored_pass = reopened.runs.records
            assert (restored_failure.id, restored_pass.id) == (failed.id, passed.id)
            assert (restored_failure.status, restored_failure.exit_code) == ("failed", 1)
            assert restored_failure.nodes[test_id].status == "fail"
            assert restored_failure.nodes[test_id].reason == failed.nodes[test_id].reason
            assert restored_failure.nodes[test_id].revision == failed.nodes[test_id].revision
            await visit_failed_test(reopened, pilot, restored_pass, restored_failure)

    asyncio.run(scenario())


@pytest.mark.skipif(os.getenv("DATAPUG_TEST_SQLITE_DBT") != "1", reason="Requires the cached pinned SQLite uv tool")
def test_pagila_run_model_and_compiled_preview_controls(tmp_path, monkeypatch, pagila_starter):
    monkeypatch.setenv("UV_OFFLINE", "1")
    root = tmp_path / "Pagila SQLite"
    app = DataPugApp(Session(data_dir=tmp_path / "state"), start_setup=True)
    path = "models/pagila_analytics_row_count.sql"

    async def scenario():
        async with app.run_test(size=(140, 50)) as pilot:
            setup = await open_example(app, pilot)
            await create_with_keyboard(app, setup, pilot, root)
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await choose_run_mode(app, pilot, "dbt-run-with-deps")
            assert app.screen is app.screen_stack[0] and not app.runs.records and not (root / "target").exists()
            models = app.runs_panel.query_one("#dbt-run-models", OptionList)
            assert models.is_on_screen
            models.highlighted = models.get_option_index(path)
            models.focus()
            await pilot.press("enter")
            record = await completed_run(app, pilot, 1)
            assert record.exit_code == 0 and record.status == "success", record.messages
            assert {(uid, node.status) for uid, node in record.nodes.items()} == {
                ("model.pagila_analytics.stg_film", "success"), ("model.pagila_analytics.pagila_analytics_row_count", "success")}
            assert app._dbt_file["project_dir"] == str(root) and app._dbt_file["path"] == path

            # Give this temporary model a CTE whose result differs from the whole model.
            authored = "with counts as (select count(*) as films from {{ ref('stg_film') }})\nselect films + 1 as answer from counts"
            app.editor.load_text(authored)
            app.editor.move_cursor((0, 14))
            await choose_run_mode(app, pilot, "dbt-compile")
            assert isinstance(app.screen, DbtRunScreen)
            await pilot.press("escape")
            app.editor.focus()
            await pilot.press("ctrl+enter")
            async with asyncio.timeout(30):
                while not app._main_outcome or app._main_outcome.columns != ["answer"]:
                    await pilot.pause(.05)
            assert app.query_one("#results-table", ResultsTable).raw_rows == ((1001,),)
            assert app.query_one("#results-table", ResultsTable).is_on_screen
            assert str(app.query_one("#run-query", Button).label) == "Compile model"
            assert [run.id for run in app.runs.records] == [record.id]
            with closing(sqlite3.connect((root / "pagila.sqlite3").as_uri() + "?mode=ro", uri=True)) as con:
                assert con.execute("select row_count from pagila_analytics_row_count").fetchall() == [(1000,)]
            assert await pilot.click("#run-query")
            await pilot.pause()  # Wait for the new modal's first layout, not just its mount.
            assert isinstance(app.screen, DbtRunScreen) and await pilot.click("#dbt-run-start")
            async with asyncio.timeout(45):
                while isinstance(app.screen, DbtRunScreen):
                    await pilot.pause(.05)
            for button, column, value in (("#dbt-preview-model", "answer", 1001), ("#dbt-preview-cte", "films", 1000)):
                previous = app._main_outcome
                assert await pilot.click(button)
                async with asyncio.timeout(30):
                    while app._main_outcome is previous:
                        await pilot.pause(.05)
                assert app.screen is app.screen_stack[0]
                outcome = app._main_outcome
                assert (outcome.columns, outcome.rows) == ([column], [[value]]), outcome.error
            assert await pilot.click("#dbt-close-compiled")
            assert app.editor.has_focus and not app.query_one("#dbt-compiled-pane").display
            assert app.editor.text == authored and not app.session.history and not app.session.source_connected()

    asyncio.run(scenario())


@pytest.mark.parametrize("entry", ["examples", "welcome", "setup"])
def test_download_is_explicit_and_truncation_keeps_workspace(tmp_path, monkeypatch, entry):
    root = tmp_path / "downloaded project"
    session = Session(data_dir=tmp_path / "state")
    origin = session.source
    app = DataPugApp(session, start_setup=entry != "welcome", show_opening=entry == "welcome")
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
            if entry == "welcome":
                await pilot.press("escape")
            guide = app.screen

            async def choose():
                if entry == "examples":
                    return await open_example(app, pilot)
                assert await pilot.click("#guide-try")
                assert isinstance(app.screen, dbt_setup.DbtSetupScreen)
                return app.screen

            screen = await choose()
            screen.query_one("#dbt-setup-directory", Input).value = str(root)
            assert any("GitHub" in str(item.content) for item in screen.query(Static))
            if entry != "examples":
                await pilot.press("enter")
                assert screen.query_one("#dbt-setup-create", Button).has_focus and not requests
            await pilot.press("escape")
            assert not requests and not root.exists() and app.screen is guide
            screen = await choose()
            await create_with_keyboard(app, screen, pilot, root)
            assert len(requests) == 1 and requests[0].host == "github.com"
            assert requests[0].path.startswith("/harryvgiunta/pagila-analytics/releases/download/")
            assert "Incomplete" in str(screen.query_one("#dbt-setup-message", Static).content)
            assert not root.exists() and session.source is origin and not session.dbt_enabled
            assert not session.history and not session.source_connected()
            await pilot.press("escape")
            assert app.screen is guide

    asyncio.run(scenario())
