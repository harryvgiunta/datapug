"""Modal keyboard exits must preserve the invoking document and uncommitted choices."""
import asyncio
import json

import pytest
from textual.widgets import Button, Checkbox, Input, Select, Static, TextArea

from datapug.tui.app import DataPugApp
from datapug.tui.catalog import CatalogDefinitionScreen, DefinitionLink
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_edit_connection import choose_connection
from tests.test_execution_destinations import home_with_targets
from tests.test_native_tui import async_test


@async_test
async def test_catalog_definition_copy_and_escape_restore_original_caret(sources):
    session = Session(sources)
    app = DataPugApp(session)
    draft = "SELECT label FROM data ORDER BY id"
    # The viewer accepts retrieved text and must not turn it into a new executable query.
    ddl = 'CREATE VIEW "Mixed Values" AS\nSELECT id, label FROM data;'
    async with app.run_test(size=(80, 24)) as pilot:
        app.editor.load_text(draft)
        app.editor.move_cursor((0, 9))
        app.editor.focus()
        origin = app.screen
        app.push_screen(CatalogDefinitionScreen(DefinitionLink("view", "Mixed Values", "Mixed Values"), ddl))
        await pilot.pause()
        viewer = app.screen.query_one("#catalog-definition-text", TextArea)
        viewer.focus()
        await pilot.press("x", "f5")
        assert viewer.read_only and viewer.text == ddl and app.editor.text == draft
        assert await pilot.click("#catalog-definition-copy")
        assert app.clipboard == ddl
        await pilot.press("escape")
        assert app.screen is origin and app.editor.has_focus and app.editor.cursor_location == (0, 9)
        assert not session.history


@async_test
async def test_destination_escape_discards_protection_and_previewed_project_settings(tmp_path):
    root = home_with_targets(tmp_path)
    session = Session(dbt_root=root)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        await pilot.press("ctrl+n")
        app.editor.load_text("select 41")
        target = session.dbt_target_settings(str(root)).resolve(root, {"profile": "analytics"})
        original = session.dbt_target_settings(str(root))
        await choose_connection(app, pilot, "Execution protection…")
        assert await pilot.click("#protect-dbt")
        assert app.screen.query_one("#protect-dbt", Checkbox).value
        await pilot.press("escape")
        assert not session.workspace["protected_dbt_outputs"].get(target.protection_key)
        await choose_connection(app, pilot, "Execution protection…")
        assert not app.screen.query_one("#protect-dbt", Checkbox).value
        await pilot.press("escape")
        app.show_dbt_explorer()
        await pilot.pause()
        home = app.query_one("#dbt-home", Button)
        assert await pilot.click(home)
        form = app.screen
        form.query_one("#dbt-target-override", Input).value = "dev"
        assert await pilot.click("#dbt-list-targets")
        assert "dev" in str(form.query_one("#dbt-profile-targets", Static).content)
        await pilot.press("escape")
        assert home.has_focus and session.dbt_target_settings(str(root)) == original
        assert app.editor.text == "select 41" and not session.history


@pytest.mark.parametrize("change", [False, True], ids=["escape", "edited-after-preview"])
@async_test
async def test_nested_resource_review_validates_then_returns_to_picker(tmp_path, change):
    root = project(tmp_path)
    path = "models/orders.sql"
    sql = "select 71 as order_id"
    put(root, path, sql)
    properties = put(root, "models/schema.yml", "models:\n- name: orders\n  columns: [{name: order_id}]\n")
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(155, 58)) as pilot:
        app.open_dbt_file(str(root), path)
        await app.workers.wait_for_complete()
        app.action_ai()
        chat = app.ai_panel.chat
        launch = app.ai_panel.query_one("#ai-evidence", Button)
        await pilot.pause()
        launch.focus()
        await pilot.pause()
        assert launch.has_focus and launch.is_on_screen
        await pilot.press("enter")
        picker = app.screen
        column = picker.query_one("#evidence-column", Select)
        async with asyncio.timeout(5):
            while column.disabled:
                await pilot.pause()
        column.value = "order_id"
        assert await pilot.click("#evidence-preview")
        review = app.screen
        viewer = review.query_one(TextArea)
        assert viewer.read_only and json.loads(viewer.text)["column"] == "order_id" and sql not in viewer.text
        if change:
            properties.write_text(properties.read_text() + "# a newer revision\n")
            assert await pilot.click("#evidence-attach")
            assert app.screen is review and "stale" in str(review.query_one("#evidence-status", Static).content).lower()
        await pilot.press("escape")
        assert app.screen is picker and picker.query_one("#evidence-preview", Button).has_focus and column.value == "order_id"
        await pilot.press("escape")
        assert launch.has_focus and chat.attachment is None and not app.session.history
        assert app.editor.text == sql
