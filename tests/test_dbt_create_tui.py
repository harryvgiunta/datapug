"""Manual dbt creation through the Files explorer, with no SQL or dbt run."""
import asyncio
from copy import copy

import pytest
from textual.widgets import Input, Static, TextArea

from pugtui.tui.app import PugTUIApp
from pugtui.tui.dbt import DbtCreateScreen
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, tree_node, workspace
from tests.test_native_tui import async_test


@pytest.mark.parametrize(("action", "label", "model_dir", "destination", "relative", "body"), [
    ("new-model", "New Model", "transform/core", "payments", "transform/core/payments.sql", "select 1 as payment_id\n"),
    ("new-model", "New Model", "models", "survey/model_name", "models/survey/model_name.sql", "select 1\n"),
    ("new-model", "New Model", "models", "survey/model_name.sql", "models/survey/model_name.sql", ""),
    ("new-file", "New File", "transform/core", "checks/positive.sql", "checks/positive.sql", ""),
])
@async_test
async def test_create_opens_linked_page_and_autosaves(tmp_path, action, label, model_dir, destination, relative, body):
    root = project(tmp_path, model_path=model_dir)
    session = workspace(tmp_path)
    app = PugTUIApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        node = tree_node(tree.root, ("action", action))
        assert node.label.plain == label and node.parent.data == "actions"
        await select(tree, pilot, node.data)
        form = app.screen
        assert isinstance(form, DbtCreateScreen)
        if action == "new-model":
            assert f"{model_dir}/" in str(form.query_one("#dbt-create-model-dir", Static).content)
        path = form.query_one("#dbt-create-path", Input)
        editor = form.query_one("#dbt-create-body", TextArea)
        assert not path.value and not editor.text
        path.value = destination
        editor.load_text(body)
        assert not (root / relative).exists()
        if action == "new-model":
            editor.focus()
            await pilot.press("ctrl+s")
        else:
            assert await pilot.click("#dbt-create-submit")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert not isinstance(app.screen, DbtCreateScreen)
        assert (root / relative).read_bytes() == body.encode()
        assert app._dbt_file["path"] == relative and app._dbt_file["project_dir"] == str(root)
        assert app.editor.text == body
        assert tree_node(tree.root, ("file", relative)) is not None
        edited = body + "-- a later edit\n"
        app.editor.load_text(edited)
        async with asyncio.timeout(3):
            while (root / relative).read_bytes() != edited.encode():
                await pilot.pause(0.025)
        assert not session.history


@async_test
async def test_existing_file_survives_failed_create_and_cancel(tmp_path):
    root = project(tmp_path)
    existing = put(root, "models/payments.sql", "-- authored elsewhere\r\n")
    original = existing.read_bytes()
    app = PugTUIApp(workspace(tmp_path))
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        active = app._document_identity
        await select(tree, pilot, ("action", "new-model"))
        form = app.screen
        path = form.query_one("#dbt-create-path", Input)
        editor = form.query_one("#dbt-create-body", TextArea)
        path.value = "payments"
        editor.load_text("select 99")
        await pilot.press("enter")
        assert app.screen is form and form.query_one("#dbt-message", Static).content
        assert existing.read_bytes() == original and editor.text == "select 99"
        path.value = "alternate"
        assert await pilot.click("#dbt-close")
        await pilot.pause()
        assert app._document_identity == active and app.screen is not form
        assert not (root / "models/alternate.sql").exists()
        assert not any(page.get("dbt_file") for page in app.session.workspace["pages"])


@pytest.mark.parametrize("change", ["disable", "project", "replace-source"])
@async_test
async def test_stale_create_dialog_cannot_write(tmp_path, monkeypatch, change):
    root = project(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    other_root = project(other)
    session = workspace(tmp_path)
    app = PugTUIApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("action", "new-file"))
        form = app.screen
        form.query_one("#dbt-create-path", Input).value = "models/stale.sql"
        state = session.workspace["source_workspaces"][session.source_key()]
        with monkeypatch.context() as changed:
            if change == "disable":
                changed.setitem(state, "dbt_enabled", False)
            elif change == "project":
                changed.setitem(state, "dbt_project_dir", str(other_root))
            else:
                changed.setitem(session.sources, session.active_id, copy(session.source))
            assert await pilot.click("#dbt-create-submit")
            assert app.screen is form and "workspace changed" in str(form.query_one("#dbt-message", Static).content)
        await pilot.press("escape")
        assert app.screen is not form
        assert not any((home / "models/stale.sql").exists() for home in (root, other_root))
