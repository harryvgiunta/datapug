"""Delete one reviewed model through the actual editor and project Actions menus."""
from copy import copy

import pytest
from textual.widgets import Button, OptionList, Static

from datapug.tui.app import DataPugApp
from tests.test_dbt_commands_tui import choose_project_item
from tests.test_dbt_exchange import project, put, source
from tests.test_dbt_workspace import open_home, select, tree_node, workspace
from tests.test_native_tui import async_test
from tests.toolbar_support import action_available, choose_action


@async_test
async def test_editor_delete_closes_model_but_keeps_authored_draft_and_neighbors(tmp_path):
    home = project(tmp_path)
    source(home)
    path = "models/orders.sql"
    template = "select * from {{ source('landing', 'orders') }}\n"
    model = put(home, path, template)
    downstream = put(home, "models/summary.sql", "select * from {{ ref('orders') }}\n")
    metadata = put(home, "models/schema.yml", "models: [{name: orders}]\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(130, 45)) as pilot:
        tree = await open_home(app, pilot, home)
        await select(tree, pilot, ("file", "models/summary.sql"))
        previous = app._document_identity
        await select(tree, pilot, ("file", path))
        page = app._document_identity
        assert await pilot.click("#view-sql")
        assert app.editor.text != template
        stale_writer = workspace(tmp_path)

        await choose_action(app, pilot, "dbt-delete-model")
        assert app.screen.query_one("#dbt-delete-path", Static).content == str(model)
        assert app.screen.query_one("#dbt-close", Button).has_focus
        await pilot.press("enter")  # Cancel is the safe default, even when invoked with the keyboard.
        assert model.read_bytes() == template.encode() and app._document_identity == page

        await choose_action(app, pilot, "dbt-delete-model")
        await pilot.press("tab", "enter")
        await app.workers.wait_for_complete()
        assert not model.exists() and tree_node(tree.root, ("file", path)) is None
        assert app._document_identity == previous and page not in app.session.open_page_ids()
        assert app.editor.text == downstream.read_bytes().decode() == "select * from {{ ref('orders') }}\n"
        assert metadata.read_bytes() == b"models: [{name: orders}]\n"
        assert not app.session.history and not app.runs.records
        archived = next(p for p in app.session.workspace["pages"] if p["id"] == page)
        assert archived["document"] == template and "dbt_file" not in archived and "dbt_views" not in archived
        app.open_page(page)
        assert app._dbt_file is None and app.editor.text == template
        app.editor.insert("-- local note\n", (0, 0))
        app._flush_workspace()
    assert not model.exists()
    # A writer that never saw the deletion must keep subsequent typing in its own unlinked draft.
    stale = DataPugApp(stale_writer)
    async with stale.run_test(size=(120, 42)):
        assert stale._dbt_file is not None and stale._dbt_file["path"] == path
        stale.editor.load_text("select 'another draft'")
        stale._flush_workspace()
        assert stale._dbt_file is None and stale._document_identity != page
        stale.editor.insert("-- kept\n", (0, 0))
        stale._flush_workspace()
    restored = {p["id"]: p for p in workspace(tmp_path).workspace["pages"]}
    assert restored[page]["document"] == "-- local note\n" + template and "dbt_file" not in restored[page]
    recovered = restored[stale_writer.workspace["document_id"]]
    assert recovered["document"] == "-- kept\nselect 'another draft'" and "dbt_file" not in recovered
    assert not model.exists()


@pytest.mark.parametrize("entry", ["tree", "project-menu"])
@async_test
async def test_project_delete_chooses_python_model_without_replacing_open_page(tmp_path, entry):
    home = project(tmp_path, model_path="transform/core")
    path = "transform/core/report.py"
    model = put(home, path, "def model(dbt, session):\n    return dbt.ref('sales')\n")
    put(home, "transform/core/sales.sql", "select 1\n")
    put(home, "README.md", "Notes\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(125, 42)) as pilot:
        tree = await open_home(app, pilot, home)
        await select(tree, pilot, ("file", "README.md"))
        page = app._document_identity
        assert not await action_available(app, pilot, "dbt-delete-model")
        if entry == "tree":
            await select(tree, pilot, ("action", "dbt-delete-model"))
        else:
            await choose_action(app, pilot, "dbt-project-actions")
            await choose_project_item(app, pilot, "dbt-delete-model")
        picker = app.screen.query_one("#dbt-models", OptionList)
        picker.highlighted = picker.get_option_index(path)
        picker.focus()
        await pilot.press("enter")
        assert app.screen.query_one("#dbt-delete-path", Static).content == str(model) and model.is_file()
        assert await pilot.click("#dbt-delete-confirm")
        await app.workers.wait_for_complete()
        assert not model.exists() and tree_node(tree.root, ("file", path)) is None
        assert (home / "transform/core/sales.sql").is_file()
        assert app._document_identity == page and app.editor.text == "Notes\n"


@pytest.mark.parametrize("change", ["disk", "source", "linked-draft"])
@async_test
async def test_delete_refuses_a_changed_review_without_detaching_page(tmp_path, monkeypatch, change):
    home = project(tmp_path)
    path = "models/activity.sql"
    model = put(home, path, "select 1\n")
    session = workspace(tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 42)) as pilot:
        tree = await open_home(app, pilot, home)
        await select(tree, pilot, ("file", path))
        page = app._document_identity
        await choose_action(app, pilot, "dbt-delete-model")
        form = app.screen
        expected = b"select 1\n"
        with monkeypatch.context() as replaced:
            if change == "disk":
                expected = b"select 2\n"
                model.write_bytes(expected)
            elif change == "source":
                replaced.setitem(session.sources, session.active_id, copy(session.source))
            else:
                other = workspace(tmp_path)
                other.save_workspace(document="select 'unsaved elsewhere'")
            assert await pilot.click("#dbt-delete-confirm")
        assert app.screen is form and form.query_one("#dbt-delete-confirm", Button).disabled
        assert model.read_bytes() == expected and app._document_identity == page
        assert app._dbt_file is not None and app._dbt_file["path"] == path
        await pilot.press("escape")
