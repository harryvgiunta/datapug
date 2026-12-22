"""Delete test files through the real lineage, editor, and project Actions surfaces."""
import pytest
from textual.widgets import Button, OptionList, Static

from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtDeleteFileScreen
from datapug_dbt.tui.lineage_workspace import LineageActions
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_commands_tui import choose_project_item
from tests.test_dbt_delete_test_files import UNIT_YAML
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, tree_node
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action


@pytest.mark.parametrize("entry,kind", [
    ("editor", "sql"), ("editor", "yaml"),
    ("lineage", "sql"), ("lineage", "yaml"),
    ("project-menu", "sql"), ("tree", "yaml"),
])
@async_test
async def test_delete_test_from_actions_preserves_drafts_and_refreshes_graph(
    tmp_path, d1_source, d1_harness, entry, kind,
):
    root = project(tmp_path, extra={"test-paths": ["checks"]})
    model = put(root, "models/orders.sql", "select 1 as id\n")
    metadata = put(root, "models/schema.yml", "models: [{name: orders, columns: [{name: id, tests: [unique]}]}]\n")
    path = "checks/assert_orders.sql" if kind == "sql" else "models/orders_case.yml"
    text = "select * from {{ ref('orders') }} where id < 0\n" if kind == "sql" else UNIT_YAML
    target = put(root, path, text)
    neighbor = put(root, "checks/keep.sql", "select * from {{ ref('orders') }} where id is null\n")
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(145, 50)) as pilot:
        tree = await open_home(app, pilot, root)
        app.open_dbt_file(str(root), "models/orders.sql")
        await feedback_ready(app, pilot)
        model_page = app._document_identity
        app.open_dbt_file(str(root), path)
        await feedback_ready(app, pilot)
        test_page = app._document_identity
        requests = list(d1_harness.requests)

        async def open_delete():
            if entry == "editor":
                await choose_action(app, pilot, "dbt-delete-test-file")
            elif entry == "lineage":
                if not app.lineage.visible:
                    await pilot.press("alt+l")
                await feedback_ready(app, pilot)
                graph = app.lineage.graph
                assert graph is not None
                key = next(key for key, node in graph.test_nodes.items() if node.path == path)
                app.lineage.menu(key)
                await pilot.pause()
                assert isinstance(app.screen, LineageActions)
                menu = app.screen.query_one(OptionList)
                ids = {option.id for option in menu.options}
                assert 'run-test-node' in ids
                assert not {'delete-test-file', 'group-run', 'group-test', 'group-build', 'preview', 'group-create'} & ids
                menu.highlighted = menu.get_option_index('group-manage')
                await pilot.press('enter')
                assert menu.has_focus and menu.highlighted_option.id == 'back'
                await pilot.press('enter')  # Repeated Enter must not open a destructive action.
                assert menu.has_focus and menu.highlighted_option.id == 'group-manage'
                await pilot.press('right')
                assert not menu.get_option("delete-test-file").disabled
                menu.highlighted = menu.get_option_index("delete-test-file")
                await pilot.press("enter")
            else:
                if entry == "tree":
                    await select(tree, pilot, ("action", "dbt-delete-test-file"))
                else:
                    await choose_action(app, pilot, "dbt-project-actions")
                    await choose_project_item(app, pilot, "dbt-delete-test-file")
                await app.workers.wait_for_complete()
                await pilot.pause()
                picker = app.screen.query_one("#dbt-delete-files", OptionList)
                picker.highlighted = picker.get_option_index(path)
                picker.focus()
                await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, DbtDeleteFileScreen)
            assert app.screen.query_one("#dbt-delete-path", Static).content == str(target)
            assert app.screen.query_one("#dbt-close", Button).has_focus
            assert app.screen.query_one("#dbt-delete-confirm", Button).is_on_screen
            frame = app.screen._compositor.render_full_update().render_segments(app.console)
            assert "Delete Test File" in frame

        await open_delete()
        await pilot.press("enter")  # Cancel is the default; merely opening the action never deletes.
        assert target.read_bytes() == text.encode() and app._document_identity == test_page
        await open_delete()
        assert await pilot.click("#dbt-delete-confirm")
        await app.workers.wait_for_complete()
        await feedback_ready(app, pilot)
        assert not target.exists() and tree_node(tree.root, ("file", path)) is None
        assert app._document_identity == model_page and test_page not in app.session.open_page_ids()
        draft = next(page for page in app.session.workspace["pages"] if page["id"] == test_page)
        assert draft["document"] == text and "dbt_file" not in draft and "dbt_views" not in draft
        assert model.read_bytes() == b"select 1 as id\n"
        assert metadata.read_bytes() == b"models: [{name: orders, columns: [{name: id, tests: [unique]}]}]\n"
        assert neighbor.is_file()
        if entry == "lineage":
            graph = app.lineage.graph
            assert graph is not None and all(node.path != path for node in graph.test_nodes.values())
        app.open_page(test_page)
        app.editor.insert("-- retained draft\n", (0, 0))
        app._flush_workspace()
        assert app._dbt_file is None and not target.exists()
        assert not app.session.history and not app.runs.records and d1_harness.requests == requests


@async_test
async def test_delete_unit_test_refuses_shared_yaml_without_removing_any_entry(tmp_path, d1_source):
    root = project(tmp_path)
    put(root, "models/orders.sql", "select 1 as id\n")
    text = UNIT_YAML + "models: [{name: orders, description: Keep this}]\n"
    target = put(root, "models/schema.yml", text)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(130, 45)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), "models/schema.yml")
        await feedback_ready(app, pilot)
        await choose_action(app, pilot, "dbt-delete-test-file")
        assert isinstance(app.screen, DbtDeleteFileScreen)
        assert app.screen.query_one("#dbt-delete-confirm", Button).disabled
        assert "shared properties" in str(app.screen.query_one("#dbt-message", Static).content)
        await pilot.press("escape")
        assert target.read_bytes() == text.encode()
        assert app._dbt_file is not None and app._dbt_file["path"] == "models/schema.yml"
