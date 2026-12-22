"""Delete one reviewed model through the actual editor and project Actions menus."""
from copy import copy

import pytest
from textual.widgets import Button, OptionList, Static

from datapug.keybindings import DEFAULT_COMPLETION_KEYS
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtDeleteFileScreen, DbtDeleteFolderScreen
from datapug.tui.settings import binding_rows
from tests.test_dbt_commands_tui import choose_project_item
from tests.test_dbt_exchange import project, put, source
from tests.test_dbt_workspace import open_home, select, tree_node, workspace
from tests.test_integration_command_effects import command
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
        picker = app.screen.query_one("#dbt-delete-files", OptionList)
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


async def focus_tree_node(tree, pilot, data):
    node = tree_node(tree.root, data)
    assert node is not None
    parent = node.parent
    while parent is not None:
        parent.expand()
        parent = parent.parent
    await pilot.pause()
    tree.focus()
    tree.move_cursor(node)
    await pilot.pause()
    return node


@async_test
async def test_tree_delete_key_removes_empty_folder_and_protects_roots(tmp_path):
    home = project(tmp_path)
    empty = home / "models/oops"
    empty.mkdir(parents=True)
    keep = put(home, "models/keep.sql", "select 1\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(130, 45)) as pilot:
        tree = await open_home(app, pilot, home)
        assert "Delete delete file/folder" in str(app.query_one("#dbt-explorer-status", Static).content)

        # Pressing Delete on Actions does nothing; pressing Delete on a file leaf opens Delete File (Cancel default).
        await focus_tree_node(tree, pilot, "actions")
        await pilot.press("delete")
        assert not isinstance(app.screen, (DbtDeleteFolderScreen, DbtDeleteFileScreen))
        await focus_tree_node(tree, pilot, ("file", "models/keep.sql"))
        await pilot.press("delete")
        assert isinstance(app.screen, DbtDeleteFileScreen)
        assert app.screen.query_one("#dbt-close", Button).has_focus
        await pilot.press("enter")
        assert keep.is_file() and not isinstance(app.screen, DbtDeleteFileScreen)

        # Pressing Delete on protected dbt_project.yml refuses safely.
        await focus_tree_node(tree, pilot, ("file", "dbt_project.yml"))
        await pilot.press("delete")
        assert isinstance(app.screen, DbtDeleteFileScreen)
        assert app.screen.query_one("#dbt-delete-confirm", Button).disabled
        assert "protected" in str(app.screen.query_one("#dbt-message", Static).content).lower()
        await pilot.press("escape")
        assert (home / "dbt_project.yml").is_file()

        # Pressing Delete on configured root folders refuses safely.
        await focus_tree_node(tree, pilot, ("group", "tests"))
        await pilot.press("delete")
        assert not isinstance(app.screen, DbtDeleteFolderScreen)
        assert "Configured dbt root" in str(app.query_one("#status", Static).content)

        await focus_tree_node(tree, pilot, "models")
        await pilot.press("delete")
        assert isinstance(app.screen, DbtDeleteFolderScreen)
        assert app.screen.query_one("#dbt-delete-confirm", Button).disabled
        assert "configured or protected" in str(app.screen.query_one("#dbt-message", Static).content).lower()
        await pilot.press("escape")
        assert (home / "models").is_dir()

        # Pressing Delete on an empty subfolder defaults to Cancel, then deletes on confirmation.
        await focus_tree_node(tree, pilot, "models/oops")
        await pilot.press("delete")
        assert isinstance(app.screen, DbtDeleteFolderScreen)
        assert app.screen.query_one("#dbt-delete-path", Static).content == str(empty)
        assert not app.screen.query_one("#dbt-folder-contents", OptionList).display
        assert app.screen.query_one("#dbt-close", Button).has_focus
        await pilot.press("enter")
        assert empty.is_dir()

        await focus_tree_node(tree, pilot, "models/oops")
        await pilot.press("delete")
        await pilot.press("tab", "enter")
        await app.workers.wait_for_complete()
        assert not empty.exists()
        assert tree_node(tree.root, "models/oops") is None
        assert keep.read_bytes() == b"select 1\n"
        assert not app.session.history and not app.runs.records


@async_test
async def test_tree_delete_nonempty_folder_lists_contents_and_preserves_unlinked_drafts(tmp_path):
    home = project(tmp_path)
    source(home)
    path = "models/oops/orders.sql"
    template = "select * from {{ source('landing', 'orders') }}\n"
    put(home, path, template)
    put(home, "models/oops/sub/details.yml", "models: [{name: orders}]\n")
    (home / "models/oops/empty_sub").mkdir(parents=True)
    downstream = put(home, "models/summary.sql", "select * from {{ ref('orders') }}\n")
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

        await focus_tree_node(tree, pilot, "models/oops")
        await pilot.press("delete")
        form = app.screen
        assert isinstance(form, DbtDeleteFolderScreen)
        assert form.query_one("#dbt-delete-path", Static).content == str(home / "models/oops")
        contents = form.query_one("#dbt-folder-contents", OptionList)
        assert contents.display
        listed = [str(option.prompt) for option in contents.options]
        assert listed == [
            "models/oops/orders.sql",
            "models/oops/sub/details.yml",
            "models/oops/empty_sub/ (empty)",
        ]
        assert form.query_one("#dbt-close", Button).has_focus
        await pilot.press("tab", "enter")
        await app.workers.wait_for_complete()

        assert not (home / "models/oops").exists()
        assert tree_node(tree.root, "models/oops") is None
        assert app._document_identity == previous and page not in app.session.open_page_ids()
        assert app.editor.text == downstream.read_bytes().decode() == "select * from {{ ref('orders') }}\n"
        archived = next(p for p in app.session.workspace["pages"] if p["id"] == page)
        assert archived["document"] == template and "dbt_file" not in archived and "dbt_views" not in archived
        app.open_page(page)
        assert app._dbt_file is None and app.editor.text == template
        app.editor.insert("-- local note\n", (0, 0))
        app._flush_workspace()
    assert not (home / "models/oops").exists()

    # A stale session that never saw the folder deletion must not recreate the file or folder.
    stale = DataPugApp(stale_writer)
    async with stale.run_test(size=(120, 42)):
        assert stale._dbt_file is not None and stale._dbt_file["path"] == path
        stale.editor.load_text("select 'another draft'")
        stale._flush_workspace()
        assert stale._dbt_file is None and stale._document_identity != page
    assert not (home / "models/oops").exists()


@pytest.mark.parametrize("entry", ["tree", "project-menu"])
@async_test
async def test_project_delete_folder_picker_removes_chosen_folder_without_replacing_open_page(tmp_path, entry):
    home = project(tmp_path, model_path="transform/core")
    target_dir = home / "transform/core/oops"
    put(home, "transform/core/oops/draft.sql", "select 1\n")
    put(home, "transform/core/keep/sales.sql", "select 2\n")
    put(home, "README.md", "Notes\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(125, 42)) as pilot:
        tree = await open_home(app, pilot, home)
        await select(tree, pilot, ("file", "README.md"))
        page = app._document_identity
        if entry == "tree":
            await select(tree, pilot, ("action", "dbt-delete-folder"))
        else:
            await choose_action(app, pilot, "dbt-project-actions")
            await choose_project_item(app, pilot, "dbt-delete-folder")
        await app.workers.wait_for_complete()
        picker = app.screen.query_one("#dbt-folders", OptionList)
        assert {option.id for option in picker.options} == {"transform/core/keep", "transform/core/oops"}
        picker.highlighted = picker.get_option_index("transform/core/oops")
        picker.focus()
        await pilot.press("enter")
        assert app.screen.query_one("#dbt-delete-path", Static).content == str(target_dir) and target_dir.is_dir()
        assert await pilot.click("#dbt-delete-confirm")
        await app.workers.wait_for_complete()
        assert not target_dir.exists() and tree_node(tree.root, "transform/core/oops") is None
        assert (home / "transform/core/keep/sales.sql").is_file()
        assert app._document_identity == page and app.editor.text == "Notes\n"


@pytest.mark.parametrize("change", ["disk", "source", "linked-draft"])
@async_test
async def test_delete_folder_refuses_changed_review_without_detaching_pages(tmp_path, monkeypatch, change):
    home = project(tmp_path)
    folder = home / "models/oops"
    path = "models/oops/activity.sql"
    model = put(home, path, "select 1\n")
    session = workspace(tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 42)) as pilot:
        tree = await open_home(app, pilot, home)
        await select(tree, pilot, ("file", path))
        page = app._document_identity
        await focus_tree_node(tree, pilot, "models/oops")
        await pilot.press("delete")
        form = app.screen
        assert isinstance(form, DbtDeleteFolderScreen)
        expected = b"select 1\n"
        with monkeypatch.context() as replaced:
            if change == "disk":
                put(home, "models/oops/new_file.sql", "select 2\n")
            elif change == "source":
                replaced.setitem(session.sources, session.active_id, copy(session.source))
            else:
                other = workspace(tmp_path)
                other.save_workspace(document="select 'unsaved elsewhere'")
            assert await pilot.click("#dbt-delete-confirm")
        assert app.screen is form and form.query_one("#dbt-delete-confirm", Button).disabled
        assert folder.is_dir() and model.read_bytes() == expected and app._document_identity == page
        assert app._dbt_file is not None and app._dbt_file["path"] == path
        await pilot.press("escape")


def test_delete_folder_keybinding_is_registered_in_settings():
    rows = binding_rows(DEFAULT_COMPLETION_KEYS, {})
    assert any(row.action == "edit-key" and row.value == "dbt_tree_delete_folder" for row in rows)


@pytest.mark.parametrize("use_yaml_form", [False, True])
@async_test
async def test_editor_delete_yaml_file_preserves_unlinked_draft_and_model(tmp_path, use_yaml_form):
    home = project(tmp_path)
    model = put(home, "models/big_model.sql", "select 1 as id, 'active' as status\n")
    yml_path = "models/big_model_tests.yml"
    yml_text = (
        "version: 2\n"
        "models:\n"
        "  - name: big_model\n"
        "    columns:\n"
        "      - name: id\n"
        "        data_tests: [unique, not_null]\n"
        "      - name: status\n"
        "        data_tests:\n"
        "          - accepted_values:\n"
        "              values: ['active', 'closed']\n"
    )
    yml_file = put(home, yml_path, yml_text)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(135, 45)) as pilot:
        tree = await open_home(app, pilot, home)
        await select(tree, pilot, ("file", "dbt_project.yml"))
        assert not await action_available(app, pilot, "dbt-delete-file")

        await select(tree, pilot, ("file", "models/big_model.sql"))
        model_page = app._document_identity
        await select(tree, pilot, ("file", yml_path))
        yml_page = app._document_identity
        if use_yaml_form:
            await pilot.press("alt+y")
            assert app._yaml_form_page == yml_page

        await choose_action(app, pilot, "dbt-delete-file")
        assert isinstance(app.screen, DbtDeleteFileScreen)
        assert app.screen.query_one("#dbt-delete-path", Static).content == str(yml_file)
        assert app.screen.query_one("#dbt-close", Button).has_focus
        await pilot.press("enter")  # Cancel is the safe default.
        assert yml_file.read_text() == yml_text and app._document_identity == yml_page

        await choose_action(app, pilot, "dbt-delete-file")
        await pilot.press("tab", "enter")
        await app.workers.wait_for_complete()
        assert not yml_file.exists() and tree_node(tree.root, ("file", yml_path)) is None
        assert model.read_text() == "select 1 as id, 'active' as status\n"
        assert app._document_identity == model_page and yml_page not in app.session.open_page_ids()
        assert app._yaml_form_page is None
        archived = next(p for p in app.session.workspace["pages"] if p["id"] == yml_page)
        assert archived["document"] == yml_text and "dbt_file" not in archived
        app.open_page(yml_page)
        assert app._dbt_file is None and app.editor.text == yml_text


@pytest.mark.parametrize("entry", ["tree-key", "tree-action", "project-menu", "palette"])
@async_test
async def test_delete_file_from_tree_pickers_and_palette_removes_yaml_file(tmp_path, entry):
    home = project(tmp_path)
    model = put(home, "models/big_model.sql", "select 1 as id\n")
    yml_path = "models/big_model_tests.yml"
    yml_file = put(home, yml_path, "version: 2\nmodels:\n  - name: big_model\n    columns:\n      - name: id\n        data_tests: [unique, not_null]\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(135, 45)) as pilot:
        tree = await open_home(app, pilot, home)
        await select(tree, pilot, ("file", "models/big_model.sql"))
        page = app._document_identity
        if entry == "tree-key":
            await focus_tree_node(tree, pilot, ("file", yml_path))
            await pilot.press("delete")
        else:
            if entry == "tree-action":
                await select(tree, pilot, ("action", "dbt-delete-file"))
            elif entry == "project-menu":
                await choose_action(app, pilot, "dbt-project-actions")
                await choose_project_item(app, pilot, "dbt-delete-file")
            else:
                await command(app, pilot, "dbt-delete-file")
            await app.workers.wait_for_complete()
            picker = app.screen.query_one("#dbt-delete-files", OptionList)
            assert "dbt_project.yml" not in {opt.id for opt in picker.options}
            picker.highlighted = picker.get_option_index(yml_path)
            picker.focus()
            await pilot.press("enter")
        assert isinstance(app.screen, DbtDeleteFileScreen)
        assert app.screen.query_one("#dbt-delete-path", Static).content == str(yml_file)
        assert app.screen.query_one("#dbt-close", Button).has_focus
        assert await pilot.click("#dbt-delete-confirm")
        await app.workers.wait_for_complete()
        assert not yml_file.exists() and tree_node(tree.root, ("file", yml_path)) is None
        assert model.read_text() == "select 1 as id\n"
        assert app._document_identity == page and app.editor.text == "select 1 as id\n"
