"""Source isolation and concurrent-create protection for new dbt projects."""
from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
from textual.widgets import Button, Checkbox, Input, OptionList, Select

from datapug.ai import client
from datapug.dbt import DbtError, DbtProject
from datapug.dbt_setup import SetupInput, plan_scaffold, write_scaffold
from datapug.engine import close_source
from datapug.sql import relation_name
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug.tui.dbt_setup import DbtSetupScreen
from datapug.tui.session import Session
from tests.d1_support import ACCOUNT_ID, API_TOKEN, DATABASE_ID, DATABASE_NAME
from tests.test_setup_guide_tui import activate


@pytest.mark.parametrize("name", ["source", "ref", "adapter", "invocation_id"])
def test_reserved_project_name_refused_before_scaffold_but_model_name_allowed(tmp_path, name):
    root = tmp_path / "new"
    args = dict(model=name, materialization="view", check="summary")
    with pytest.raises(DbtError, match="reserved by dbt"):
        plan_scaffold(str(root), name, "postgres", SetupInput("public", "orders"), **args)
    assert not root.exists()
    plan = plan_scaffold(str(root), "warehouse", "postgres", SetupInput("public", "orders"), **args)
    assert f"models/{name}.sql" in dict(plan.files)


def test_scaffold_late_collision_preserves_external_file_and_rolls_back_own_files(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    plan = plan_scaffold(str(root), "orders", "postgres", SetupInput("public", "sales"),
                         model="stg_records", materialization="view", check="summary")
    external = root / "models" / "sources.yml"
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


def test_create_d1_project_keeps_secure_credentials_out_of_advice_and_files(
    tmp_path, d1_harness, credential_backend, monkeypatch,
):
    root = tmp_path / "private-folder"
    root.mkdir()
    state = tmp_path / "app-state"
    ai_key = "dbt-interview-provider-key"
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        assert request.headers["Authorization"] == f"Bearer {ai_key}"
        choices = [{"index": 0, "delta": {"content": '{"materialization":"table","check":"nonempty"}'},
                    "finish_reason": "stop"}]
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              text=f'data: {json.dumps({"choices": choices})}\n\ndata: [DONE]\n\n')

    monkeypatch.setattr(client, "create_client", lambda config: httpx.AsyncClient(transport=httpx.MockTransport(provider)))
    session = Session(data_dir=state)
    provider_id = session.save_ai_provider(
        "Interview", client.AIConfig(base_url="https://example.invalid/v1", model="test", api_key=ai_key)
    )
    session.update_settings(ai_auto_accept=True)

    async def interview() -> None:
        app = DataPugApp(session)
        async with app.run_test(size=(120, 42)) as pilot:
            app.action_settings()
            await pilot.pause()
            navigation = app.screen.query_one("#settings-sidebar", OptionList)
            navigation.highlighted = navigation.get_option_index("workspace")
            await pilot.pause()
            await pilot.press("enter", "down", "enter")
            await pilot.pause()
            setup = app.screen
            assert isinstance(setup, DbtSetupScreen)
            setup.query_one("#dbt-setup-target", Select).value = "d1"
            setup.query_one("#dbt-setup-directory", Input).value = str(root)
            setup.query_one("#dbt-setup-name", Input).value = "source"
            await pilot.click("#dbt-setup-next")
            assert setup.stage == 1 and not session.dbt_enabled and not any(root.iterdir())
            setup.query_one("#dbt-setup-name", Input).value = "private_project"
            next_button = setup.query_one("#dbt-setup-next", Button)
            async with asyncio.timeout(3):
                while next_button.has_class("-active"):
                    await pilot.pause()
            assert await pilot.click(next_button)
            assert setup.stage == 2
            assert await pilot.click("#dbt-setup-connect")
            form = app.screen
            assert isinstance(form, AddSourceModal)
            assert form.query_one("#source-backend", Select).value == "d1"
            form.query_one("#d1-account", Input).value = ACCOUNT_ID
            form.query_one("#d1-database", Input).value = DATABASE_NAME
            token = form.query_one("#d1-token", Input)
            assert token.password
            token.value = API_TOKEN
            await pilot.pause()
            form.action_add()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen is setup and session.active_id == "postgres" and not session.dbt_enabled
            connection_requests = len(d1_harness.requests)
            setup.query_one("#dbt-setup-expects-rows", Checkbox).value = True
            await pilot.click("#dbt-setup-next")
            await app.workers.wait_for_complete()
            await pilot.pause()
            # Advancing from Step 2 to Step 3 must not implicitly call AI.
            assert not requests
            assert not setup.query_one("#dbt-setup-get-advice", Button).disabled
            await pilot.click("#dbt-setup-get-advice")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not setup.query_one("#dbt-setup-use-advice", Button).disabled
            assert session.ai_usage()["utility"]["requests"] == 0  # PostgreSQL is still active.
            await pilot.click("#dbt-setup-use-advice")
            setup.query_one("#dbt-setup-key", Select).value = "id"
            assert setup.stage == 3 and not any(root.iterdir()) and not session.dbt_enabled
            assert str(setup.query_one("#dbt-setup-create", Button).label) == "Create"
            assert await pilot.click("#dbt-setup-create")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert session.active_ai_provider == provider_id
            assert app.screen is app.screen_stack[0] and app.editor.text == (root / "README.md").read_text("utf-8")
            assert session.dbt_enabled and session.dbt_project_dir == str(root)
            assert session.source.kind == "d1-live" and session.dialect == "sqlite"
            usage = session.ai_usage()["utility"]
            assert (usage["requests"], usage["accepts"], usage["usage_requests"]) == (1, 1, 0)
            assert len(d1_harness.requests) == connection_requests  # Setup doesn't run dbt or starter SQL.

    asyncio.run(interview())
    assert len(requests) == 1 and "tools" not in requests[0]
    assert json.loads(requests[0]["messages"][1]["content"]) == {"target": "d1", "workload": "explore", "expects_rows": True}
    assert all(secret not in json.dumps(requests) for secret in (API_TOKEN, ai_key, ACCOUNT_ID, str(root), "private_project"))
    assert {API_TOKEN, ai_key} <= set(credential_backend.values.values())
    assert not session.load_chats() and not session.history
    assert not list(root.glob("profiles*"))
    for path in [*root.rglob("*"), *state.glob("*.json")]:
        if path.is_file():
            data = path.read_bytes()
            assert API_TOKEN.encode() not in data and ai_key.encode() not in data
            if path.is_relative_to(root):
                assert ACCOUNT_ID.encode() not in data
    assert (root / "tests" / "nonempty_input.sql").exists()
    assert (root / "tests" / "valid_input_key.sql").exists()
    project = DbtProject(root, dialect="sqlite")
    stage = project.render_query((root / "models" / "stg_records.sql").read_text("utf-8"), database="")
    assert len(d1_harness.connection.execute(stage).fetchall()) == 3
    restored = Session(data_dir=state)
    assert restored.dbt_enabled and restored.dbt_project_dir == str(root) and restored.dialect == "sqlite"
    assert restored.ai_usage()["utility"]["accepts"] == 1


def test_create_project_from_saved_d1_without_switching_workspace_before_create(
    tmp_path, parquet_source, d1_source, d1_harness, credential_backend,
):
    root = tmp_path / "analytics"
    state = tmp_path / "state"
    # A cloned workspace can point at the same remote database with its own drafts and login.
    d1_source.workspace_id = "ac" * 16
    saved = Session({s.id: s for s in (parquet_source, d1_source)}, data_dir=state)
    key = saved.source_key(d1_source.id)
    saved.save_workspace(document="SELECT label FROM data", source=saved.source_key(), dialect="duckdb")
    session = Session({parquet_source.id: parquet_source}, data_dir=state)
    app = DataPugApp(session)

    async def scenario():
        requests = len(d1_harness.requests)
        async with app.run_test(size=(110, 38)) as pilot:
            app.action_new_dbt_project()
            await pilot.pause()
            wizard = app.screen
            wizard.query_one("#dbt-setup-target", Select).value = "d1"
            wizard.query_one("#dbt-setup-directory", Input).value = str(root)
            wizard.query_one("#dbt-setup-name", Input).value = "analytics"
            await activate(app, pilot, "#dbt-setup-next")
            assert wizard.query_one("#dbt-setup-source", Select).value == key
            assert wizard.query_one("#dbt-setup-relation", Select).disabled
            for cancel in (True, False):
                await activate(app, pilot, "#dbt-setup-reconnect")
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
                    assert app.screen is wizard and session.source is parquet_source and not root.exists()
                else:
                    token.value = API_TOKEN
                    await activate(app, pilot, "#add")
                    await app.workers.wait_for_complete()
                    await pilot.pause()
            assert app.screen is wizard and session.source is parquet_source
            selected = wizard.query_one("#dbt-setup-source", Select).value
            assert session.source_connected(selected) and session.source_key(selected) == key
            assert not wizard.query_one("#dbt-setup-reconnect", Button).display
            assert wizard.query_one("#dbt-setup-relation", Select).value == relation_name("records")
            requests = len(d1_harness.requests)
            await activate(app, pilot, "#dbt-setup-next")
            assert wizard.stage == 3 and not root.exists()
            await activate(app, pilot, "#dbt-setup-create")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert session.source_key() == key and session.dbt_project_dir == str(root)
            assert (root / "models" / "sources.yml").is_file() and not session.history
            assert len(d1_harness.requests) == requests and not credential_backend.values
        close_source(session.source)
        restored = Session(data_dir=state)
        assert restored.source_key() == key and restored.dbt_project_dir == str(root)
        assert not restored.workspace["source_workspaces"][parquet_source.connection_key].get("dbt_project_dir")

    asyncio.run(scenario())
