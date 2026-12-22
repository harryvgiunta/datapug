"""Source isolation and concurrent-create protection for new dbt projects."""
from __future__ import annotations

import os

import pytest
import yaml
from textual.widgets import Checkbox, Input, OptionList, Select, Static, TabbedContent

from datapug.ai import client
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_setup import plan_scaffold, write_scaffold
from datapug.engine import close_source
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_setup import DbtSetupScreen
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen
from tests.d1_support import ACCOUNT_ID, API_TOKEN, DATABASE_ID, DATABASE_NAME
from tests.test_native_tui import async_test
from tests.test_setup_guide_tui import activate


@pytest.mark.parametrize("name", ["source", "ref", "adapter", "invocation_id"])
def test_reserved_project_name_refused_before_scaffold(tmp_path, name):
    root = tmp_path / "new"
    with pytest.raises(DbtError, match="reserved by dbt"):
        plan_scaffold(str(root), name, "postgres")
    assert not root.exists()


def test_scaffold_late_collision_preserves_external_file_and_rolls_back_own_files(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    plan = plan_scaffold(str(root), "orders", "postgres")
    external = root / "profiles.yml.example"
    real_link = os.link

    def link(source, destination):
        if destination == external:
            external.write_bytes(b"concurrent creation")
        real_link(source, destination)
    monkeypatch.setattr(os, "link", link)
    with pytest.raises(DbtError):
        write_scaffold(plan)
    assert external.read_bytes() == b"concurrent creation"
    assert [path for path in root.rglob("*") if not path.is_dir()] == [external]


def fill_project(form, root):
    form.query_one("#dbt-setup-directory", Input).value = str(root)
    form.query_one("#dbt-setup-name", Input).value = "analytics"


def check_query(app, root):
    assert app.screen is app.screen_stack[0] and app.editor.has_focus
    assert app.session.dbt_enabled and app.session.dbt_project_dir == str(root)
    assert app._dbt_file is None and app._dbt_home == str(root)
    assert app.editor.file_format == "sql" and not app.editor.text and not app.editor.read_only
    assert app.query_one("#explorer-tabs", TabbedContent).active == "tab-dbt"
    assert not app.session.history and not app.runs.records
    assert yaml.safe_load((root / "dbt_project.yml").read_bytes())["name"] == "analytics"
    for folder in ("models", "tests"):
        assert not any((root / folder).iterdir())


@pytest.mark.parametrize(("target", "dialect"), [("postgres", "postgres"), ("duckdb", "duckdb"), ("d1", "sqlite")])
@async_test
async def test_create_offline_from_guide_and_skip_provider(tmp_path, target, dialect, credential_backend, monkeypatch):
    monkeypatch.setenv("DBT_PROFILES_DIR", str(tmp_path / "private"))
    state, root = tmp_path / "state", tmp_path / "analytics"
    app = DataPugApp(Session(data_dir=state), start_setup=True)
    async with app.run_test(size=(80, 24)) as pilot:
        await activate(app, pilot, "#guide-next")
        await activate(app, pilot, "#guide-next")
        await activate(app, pilot, "#guide-dbt-new")
        form = app.screen
        fill_project(form, root)
        form.query_one("#dbt-setup-target", Select).value = target
        form.query_one("#dbt-setup-name", Input).focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, AIProviderScreen) and (root / "dbt_project.yml").is_file()
        assert app.screen.query_one("#ai-api-key", Input).password
        await pilot.press("escape")
        check_query(app, root)
        assert app.editor.dialect == dialect and not app.session.source_connected()
        assert not app.session.dbt_runtime_path and not app.session.dbt_target_settings(str(root)).profiles_path
        assert not app.session.active_ai_provider and not credential_backend.values
        assert (root / "profiles.yml.example").exists() == (target != "d1")
        assert not (root / "profiles.yml").exists()
        await pilot.press(*"select 42")
        assert app.editor.text == "select 42"
    restored = Session(data_dir=state)
    assert restored.dbt_enabled and restored.dbt_project_dir == str(root) and restored.dialect == dialect
    assert restored.workspace["document"] == "select 42" and restored.setup_guide == "completed"


@async_test
async def test_existing_connection_opens_fresh_query_without_losing_draft(tmp_path, parquet_source):
    session = Session({parquet_source.id: parquet_source})
    session.save_ai_provider("Local", client.AIConfig("http://localhost:8080/v1", "local"), remember=False)
    root = tmp_path / "new"
    app = DataPugApp(session)
    async with app.run_test(size=(110, 38)) as pilot:
        original = app._document_identity
        app.editor.load_text("select label from data")
        assert app.set_dbt_enabled(True)
        await pilot.press("ctrl+comma")
        navigation = app.screen.query_one("#settings-sidebar", OptionList)
        navigation.highlighted = navigation.get_option_index("workspace")
        await pilot.pause()
        await pilot.press("enter", "down", "enter")
        form = app.screen
        assert isinstance(form, DbtSetupScreen)
        fill_project(form, root)
        await activate(app, pilot, "#dbt-setup-create")
        await app.workers.wait_for_complete()
        await pilot.pause()
        check_query(app, root)
        assert session.source is parquet_source and app._document_identity != original
        app.open_page(original)
        await pilot.pause()
        assert app.editor.text == "select label from data"


@async_test
async def test_create_d1_project_keeps_credentials_out_of_files(tmp_path, d1_harness, credential_backend, monkeypatch):
    root = tmp_path / "private-folder"
    root.mkdir()
    state = tmp_path / "app-state"
    ai_key = "dbt-provider-key"
    monkeypatch.setattr(client, "create_client", lambda *_: pytest.fail("Creation contacted an AI provider"))
    session = Session(data_dir=state)
    provider = session.save_ai_provider("Team", client.AIConfig("https://example.invalid/v1", "test", ai_key))
    app = DataPugApp(session)
    async with app.run_test(size=(120, 42)) as pilot:
        app.action_new_dbt_project()
        await pilot.pause()
        form = app.screen
        fill_project(form, root)
        form.query_one("#dbt-setup-name", Input).value = "source"
        await activate(app, pilot, "#dbt-setup-create")
        assert app.screen is form and not any(root.iterdir()) and not session.dbt_enabled
        assert "reserved" in str(form.query_one("#dbt-setup-message", Static).content)
        form.query_one("#dbt-setup-name", Input).value = "analytics"
        target = form.query_one("#dbt-setup-target", Select)
        target.focus()
        await pilot.press("enter", "down", "down", "enter")
        assert target.value == "d1"
        await pilot.press("enter", "down", "enter")
        connection = app.screen
        assert isinstance(connection, AddSourceModal) and connection.query_one("#source-backend", Select).value == "d1"
        connection.query_one("#d1-account", Input).value = ACCOUNT_ID
        connection.query_one("#d1-database", Input).value = DATABASE_NAME
        token = connection.query_one("#d1-token", Input)
        assert token.password
        token.value = API_TOKEN
        await activate(app, pilot, "#add")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen is form and session.active_id == "postgres" and not session.dbt_enabled
        requests = len(d1_harness.requests)
        await activate(app, pilot, "#dbt-setup-create")
        await app.workers.wait_for_complete()
        await pilot.pause()
        check_query(app, root)
        assert session.active_ai_provider == provider and session.source.kind == "d1-live"
        assert len(d1_harness.requests) == requests
    close_source(session.source)
    assert {API_TOKEN, ai_key} <= set(credential_backend.values.values())
    assert not list(root.glob("profiles*")) and not session.load_chats()
    for path in [*root.rglob("*"), *state.glob("*.json")]:
        if path.is_file():
            data = path.read_bytes()
            assert API_TOKEN.encode() not in data and ai_key.encode() not in data
            if path.is_relative_to(root):
                assert ACCOUNT_ID.encode() not in data
    restored = Session(data_dir=state)
    assert restored.dbt_enabled and restored.dbt_project_dir == str(root) and restored.dialect == "sqlite"


@async_test
async def test_create_project_from_saved_d1_without_switching_workspace_before_create(
    tmp_path, parquet_source, d1_source, d1_harness, credential_backend,
):
    root, state = tmp_path / "analytics", tmp_path / "state"
    d1_source.workspace_id = "ac" * 16
    saved = Session({s.id: s for s in (parquet_source, d1_source)}, data_dir=state)
    key = saved.source_key(d1_source.id)
    saved.save_workspace(document="SELECT label FROM data", source=saved.source_key(), dialect="duckdb")
    session = Session({parquet_source.id: parquet_source}, data_dir=state)
    app = DataPugApp(session)
    async with app.run_test(size=(110, 38)) as pilot:
        requests = len(d1_harness.requests)
        app.action_new_dbt_project()
        await pilot.pause()
        project = app.screen
        fill_project(project, root)
        target = project.query_one("#dbt-setup-target", Select)
        previous = target.value
        for cancel in (True, False):
            target.value = f"source:{key}"
            await pilot.pause()
            form = app.screen
            assert isinstance(form, AddSourceModal)
            database = form.query_one("#d1-database", Input)
            token = form.query_one("#d1-token", Input)
            assert database.value == DATABASE_ID and database.disabled
            assert token.password and not token.value and token.has_focus
            assert not form.query_one("#remember-credentials", Checkbox).value
            assert len(d1_harness.requests) == requests
            if cancel:
                await pilot.press("escape")
                assert app.screen is project and target.value == previous and not root.exists()
            else:
                token.value = API_TOKEN
                await activate(app, pilot, "#add")
                await app.workers.wait_for_complete()
                await pilot.pause()
        assert app.screen is project and session.source is parquet_source and not root.exists()
        requests = len(d1_harness.requests)
        await activate(app, pilot, "#dbt-setup-create")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await activate(app, pilot, "#ai-setup-skip")
        check_query(app, root)
        assert session.source_key() == key and session.source_connected()
        assert len(d1_harness.requests) == requests and not credential_backend.values
    close_source(session.source)
    restored = Session(data_dir=state)
    assert restored.source_key() == key and restored.dbt_project_dir == str(root)
    assert not restored.workspace["source_workspaces"][parquet_source.connection_key].get("dbt_project_dir")
