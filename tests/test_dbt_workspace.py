"""End-to-end dbt draft, navigation, Git and documentation boundaries."""
from __future__ import annotations

import asyncio
import json
import socket
import sys

import httpx
import pytest
import yaml
from textual.widgets import Button, Input, OptionList, Static, TabbedContent, TextArea, Tree

from datapug.ai import client
from datapug.ai.client import AIConfig
from tests.omp_test_support import finish_chat, install_omp, script_steps
from datapug.dbt import DbtError
from datapug.dbt_analysis import analyze_file
from datapug.dbt_files import DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.dbt_profiles import DbtTargetSettings
from datapug.dbt_rename import apply_rename, plan_rename
from datapug.engine import DataSource
from datapug.sql import SchemaContext
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtExplorer, DbtRunScreen
from datapug.tui.session import Session
from datapug.tui.yaml_sheet import YamlSheet
from tests.test_dbt_exchange import manifest, node, project, put, source
from tests.toolbar_support import assert_empty_editor, choose_action


def workspace(tmp_path):
    offline = DataSource("offline", "PostgreSQL", "", "disconnected", "postgres")
    return Session({offline.id: offline}, data_dir=tmp_path / "workspace")


def tree_node(node, data):
    if node.data == data:
        return node
    return next((match for child in node.children if (match := tree_node(child, data)) is not None), None)


async def reveal_dbt_tab(app, pilot):
    if not app.query_one("#explorer-slot").display:
        await pilot.press("alt+1")
    tabs = app.query_one("#explorer-tabs", TabbedContent)
    tab = tabs.get_tab("tab-dbt")
    tab.scroll_visible(animate=False, immediate=True)
    await pilot.pause()
    assert await pilot.click(tab, offset=(tab.region.width // 2, 0))
    async with asyncio.timeout(2):
        while tabs.active != "tab-dbt":
            await pilot.pause(.01)


async def open_home(app, pilot, root):
    assert app.set_dbt_enabled(True)
    await pilot.pause()
    await reveal_dbt_tab(app, pilot)
    assert await pilot.click("#dbt-home")
    field = app.screen.query_one("#dbt-project-dir", Input)
    field.value = str(root)
    field.focus()
    await pilot.press("enter")
    assert app.session.dbt_project_dir == str(root)
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()
    return app.query_one("#dbt-tree", Tree)


async def select(tree, pilot, data):
    if not tree.is_on_screen:
        await reveal_dbt_tab(tree.app, pilot)
        files = tree.app.query_one("#dbt-panels", TabbedContent).get_tab("dbt-panel-files")
        files.scroll_visible(animate=False, immediate=True)
        await pilot.pause()
        assert await pilot.click(files)
    node = tree_node(tree.root, data)
    assert node is not None
    parent = node.parent
    while parent is not None:
        parent.expand()
        parent = parent.parent
    await pilot.pause()
    tree.select_node(node)
    await pilot.pause()


async def follow(app, pilot, line, column):
    await pilot.pause()  # Wait for the previous page's editor and toolbar layout to settle.
    editor = app.editor
    page = app._document_identity
    await pilot.click(editor, offset=(editor.gutter.left + editor.gutter_width + column, editor.gutter.top + line), control=True)
    async with asyncio.timeout(5):
        while app._document_identity == page:
            await app.workers.wait_for_complete()
            await pilot.pause()


def test_explorer_links_edit_real_yaml_and_restore_historical_drafts(tmp_path):
    root = project(tmp_path, model_path="transform/core")
    source(root, model_path="transform/core")
    properties = put(root, "transform/core/properties.yaml", "# Keep my comment\nversion: 2\nmodels:\n  - name: downstream\n    description: Initial\n")
    sql = "select * from {{ source('landing', 'orders') }}\njoin {{ ref('upstream') }} on true\n"
    model = put(root, "transform/core/downstream.sql", sql)
    upstream = put(root, "transform/core/upstream.sql", "select 1 as id\n")
    test_sql = "select * from {{ ref('downstream') }} where id is null\n"
    data_test = put(root, "tests/downstream_has_id.sql", test_sql)
    put(root, "transform/core/incomplete.yml", "models: [\n")
    put(root, "profiles.yml", "secret: excluded\n")
    put(root, "target/compiled/demo/generated.sql", "select 1\n")

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(145, 55)) as pilot:
            tree = await open_home(app, pilot, root)
            assert tree_node(tree.root, ("file", "profiles.yml")) is None
            assert tree_node(tree.root, ("file", "target/compiled/demo/generated.sql")) is None
            await select(tree, pilot, ("file", "transform/core/incomplete.yml"))
            assert app.editor.file_format == "yaml" and app.editor.text == "models: [\n"
            await select(tree, pilot, ("file", "tests/downstream_has_id.sql"))
            edited_test = test_sql.replace("id is null", "id is null or id < 0")
            app.editor.load_text(edited_test)
            async with asyncio.timeout(5):
                while data_test.read_text() != edited_test:
                    await pilot.pause(.02)
            await select(tree, pilot, ("file", "transform/core/downstream.sql"))
            assert app.editor.text == sql
            model_page = app._document_identity
            await follow(app, pilot, 0, sql.index("landing"))
            assert app.editor.file_format == "yaml" and app._dbt_file["path"].endswith("sources.yml")
            await choose_action(app, pilot, "dbt-close-file")
            assert app._document_identity == model_page and app.editor.text == sql and app.editor.has_focus
            await follow(app, pilot, 1, sql.splitlines()[1].index("upstream"))
            assert app.editor.text == upstream.read_text(), str(app.query_one("#status").content)
            app.open_page(model_page)
            await choose_action(app, pilot, "page-details-toggle")
            assert app._dbt_file["path"] == "transform/core/properties.yaml"
            assert app.editor.cursor_location[0] == 3
            app.editor.move_cursor((app.editor.document.line_count - 1, 0))
            await pilot.press("tab")
            assert app.editor.text.endswith("\n  ")
            app.editor.action_undo()
            app.editor.load_text(app.editor.text.replace("Initial", "Edited from DataPug"))
            async with asyncio.timeout(5):
                while "description: Edited from DataPug" not in properties.read_text():
                    await pilot.pause(.02)
            assert properties.read_text().startswith("# Keep my comment")
            await pilot.press("alt+w")
            assert app._document_identity == model_page
            app.editor.load_text(sql + "-- autosaved on page switch\n")
            await pilot.press("ctrl+n")
            assert model.read_text() == sql + "-- autosaved on page switch\n"
        restored = DataPugApp(workspace(tmp_path))
        async with restored.run_test(size=(145, 55)) as pilot:
            tabs = restored.query_one("#explorer-tabs", TabbedContent)
            await pilot.click(tabs.get_tab("tab-pages"))
            pages = restored.query_one("#pages-list", OptionList)
            pages.highlighted = pages.get_option_index(model_page)
            pages.focus()
            await pilot.press("enter")
            assert restored.editor.text == model.read_text()

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", [False, True], ids=["create", "external-create"])
def test_ctrl_s_saves_untouched_generated_model_properties(tmp_path, conflict):
    root = project(tmp_path)
    put(root, "models/orders.sql", "select 1 as id\n")
    path = "models/orders.yml"
    file = root / path
    external = "version: 2\n# created elsewhere\n"

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(145, 55)) as pilot:
            files = await open_home(app, pilot, root)
            await select(files, pilot, ("file", "models/orders.sql"))
            await choose_action(app, pilot, "page-details-toggle")
            assert app._dbt_file["path"] == path and not file.exists()
            generated = app.editor.text
            assert yaml.safe_load(generated)["models"][0]["name"] == "orders"
            if conflict:
                put(root, path, external)

            await pilot.press("ctrl+s")
            state = app.query_one("#dbt-file-state", Static)
            assert app.editor.text == generated
            if conflict:
                assert file.read_bytes() == external.encode()
                assert not state.has_class("saved") and not app._dbt_file["revision"]
                status = str(app.query_one("#status", Static).content)
                assert path in status and "changed on disk" in status
            else:
                assert file.read_bytes() == generated.encode()
                assert state.has_class("saved")
                assert app._dbt_file["revision"] == DbtFiles(root).read(path).revision

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["preview", "apply"])
def test_column_test_preserves_another_sources_persisted_yaml_draft(tmp_path, parquet_source, d1_source, stage):
    root = project(tmp_path)
    put(root, "models/orders.sql", "select 1 as id\n")
    path = "models/schema.yml"
    original = "version: 2\nmodels:\n  - name: orders\n"
    draft = original + "    description: Pending work\n"
    file = put(root, path, original)
    sources = {src.id: src for src in (parquet_source, d1_source)}

    async def scenario():
        app = DataPugApp(Session(sources, data_dir=tmp_path / "workspace"))
        async with app.run_test(size=(145, 55)) as pilot:
            files = await open_home(app, pilot, root)
            await select(files, pilot, ("file", path))
            page_id = app._document_identity
            link = dict(app._dbt_file)
            if stage == "preview":
                # An external edit leaves source A's autosave conflicted on the switch.
                put(root, path, original + "# external change\n")
                app.editor.load_text(draft)
            assert app.select_source(d1_source.id)
            await pilot.pause()
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
            app.open_dbt_file(str(root), path)
            disk = file.read_bytes()
            assert app.editor.text == disk.decode() and app._document_identity != page_id
            app.action_add_column_test("models/orders.sql", column="id")
            await pilot.pause()
            dialog = app.screen
            assert await pilot.click("#dbt-coltest-preview")
            apply = dialog.query_one("#dbt-coltest-apply", Button)
            if stage == "preview":
                assert apply.disabled
            else:
                assert not apply.disabled
                # Persist A's edit after review in the same workspace snapshot B will publish.
                app.session.save_workspace(pages=[
                    {**p, "document": draft} if p["id"] == page_id else p for p in app.session.workspace["pages"]
                ])
                assert await pilot.click(apply)
            assert app.screen is dialog
            message = str(dialog.query_one("#dbt-message", Static).content)
            assert path in message and "unsaved" in message
            assert file.read_bytes() == disk and app.editor.text == disk.decode()
            await pilot.press("escape")
        restored = workspace(tmp_path)
        page = next(p for p in restored.workspace["pages"] if p["id"] == page_id)
        assert page["document"] == draft and page["dbt_file"] == link

    asyncio.run(scenario())


def test_close_models_returns_to_open_files_then_stops(tmp_path):
    root = project(tmp_path)
    first = put(root, "models/first.sql", "select 1 as first\n")
    second = put(root, "models/second.sql", "select 2 as second\n")

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(130, 44)) as pilot:
            files = await open_home(app, pilot, root)
            await select(files, pilot, ("file", "models/first.sql"))
            assert app.editor.text == first.read_text()
            assert await pilot.click("#dbt-close-file")
            assert_empty_editor(app)  # The untouched startup scratch is not a fallback.

            await select(files, pilot, ("file", "models/first.sql"))
            await select(files, pilot, ("file", "models/second.sql"))
            assert app.editor.text == second.read_text()
            listing = app.query_one("#pages-list", OptionList)
            archived = [option.id for option in listing.options]
            await pilot.press("alt+w")
            assert app.editor.has_focus and app.editor.text == first.read_text()
            await pilot.press("alt+w")
            assert_empty_editor(app)
            assert [option.id for option in listing.options] == archived

            assert await pilot.click("#tab-new")
            assert app.editor.has_focus and not app.editor.text
            await select(files, pilot, ("file", "models/second.sql"))
            await pilot.press("alt+w")
            assert app.editor.has_focus and not app.editor.text  # This blank was explicitly opened.
            await pilot.press("alt+w")
            assert_empty_editor(app)
            assert not app.session.history and not app.runs.records

    asyncio.run(scenario())


def test_yaml_sheet_reviews_and_edits_model_and_column_tests_from_the_keyboard(tmp_path):
    root = project(tmp_path)
    path = "models/schema.yml"
    original = ("# keep\nversion: 2\nmodels:\n- name: other\n  tests: [existing]\n"
                "- name: orders\n  columns:\n  - name: id\n    tests: [unique]  # legacy\n"
                "  - name: state\n    data_tests:\n    - accepted_values:\n"
                "        arguments: {values: [paid, void]}\n  - name: notes\n")
    put(root, path, original)

    async def scenario():
        app = DataPugApp(Session(dbt_root=root))
        async with app.run_test(size=(130, 41)) as pilot:
            app.open_dbt_file(str(root), path, row=5)
            await pilot.press("alt+y")
            sheet = app.query_one(YamlSheet)
            assert sheet.has_focus and sheet.cursor_row == 1
            assert [[str(cell) for cell in sheet.get_row_at(i)] for i in range(5)] == [
                ["other", "—", "existing", ""], ["orders", "—", "—", ""],
                ["orders", "id", "Unique", ""],
                ["orders", "state", "Accepted values", "paid, void"],
                ["orders", "notes", "—", ""],
            ]
            assert all(not str(cell) for i in range(5, sheet.row_count) for cell in sheet.get_row_at(i))
            assert app.editor.text == original
            await pilot.press("enter", *"non_empty", "enter")
            assert sheet.has_focus and sheet.test_path == ("models", 1, "data_tests", 0)
            model_added = app.editor.text
            assert yaml.safe_load(model_added)["models"][1]["data_tests"] == ["non_empty"]
            await pilot.press("down", "insert", *"not_null", "enter")
            assert sheet.test_path == ("models", 1, "columns", 0, "tests", 1)
            assert app.editor.text == model_added.replace("[unique]", "[unique, not_null]")
            await pilot.press("insert", *"unique", "enter")
            assert app.query_one("#yaml-error").display and app.query_one("#yaml-key").has_focus
            await pilot.press("escape", "enter", *"another", "enter")
            assert app.editor.text == model_added.replace("[unique]", "[unique, another]")
            await pilot.press("up", "delete", "escape")
            assert "another" in app.editor.text
            await pilot.press("delete", "y")
            assert yaml.safe_load(app.editor.text)["models"][1]["columns"][0]["tests"] == ["unique"]
            await pilot.press("down", "tab", "enter")
            options = app.query_one("#yaml-value", TextArea)
            assert options.has_focus and options.text == 'paid, void'
            options.load_text('returned')
            await pilot.press('enter', 'up', 'alt+t')
            assert not sheet.tests and sheet.has_focus
            await pilot.press('alt+t')
            assert sheet.tests and sheet.test_path == ("models", 1, "columns", 1, "data_tests", 0)
            before = app.editor.text
            assert yaml.safe_load(before)["models"][1]["columns"][1]["data_tests"] == [
                {"accepted_values": {"arguments": {"values": ["returned"]}}}]
            await pilot.press('down', 'alt+c', *'sku', 'enter', 'insert', *'unique', 'enter')
            after = yaml.safe_load(app.editor.text)
            assert after["models"][0] == {"name": "other", "tests": ["existing"]}
            assert after["models"][1]["columns"][-1] == {"name": "sku", "data_tests": ["unique"]}
            await pilot.press("alt+y", "ctrl+z")
            assert app.editor.has_focus and yaml.safe_load(app.editor.text)["models"][1]["columns"][-1] == {"name": "sku"}
            assert not app.session.history

    asyncio.run(scenario())


def test_yaml_form_adds_a_table_to_the_draft_without_clobbering_external_edits(tmp_path):
    root = project(tmp_path)
    original = "# Catalog\r\nsources:\r\n  - name: landing  # keep this\r\n    tables:\r\n      - name: orders\r\n"
    file = put(root, "models/sources.yml", original)
    put(root, "config/checks.yaml", "checks: [\n")

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(120, 40)) as pilot:
            files = await open_home(app, pilot, root)
            await select(files, pilot, ("file", "models/sources.yml"))
            page = app._document_identity
            form = app.query_one("#yaml-form")
            assert app.query_one("#view-raw").has_class("selected") and await pilot.click("#view-form")
            assert form.is_on_screen and app.query_one(YamlSheet).has_focus
            assert app.query_one("#view-form").has_class("selected") and await pilot.click("#view-raw")
            assert not form.is_on_screen and app.editor.has_focus
            assert app.editor.text == original and file.read_bytes() == original.encode()

            external = original + "# Edited on disk\r\n"
            file.write_bytes(external.encode())
            app.editor.load_text(original.replace("landing", "pending"))
            await pilot.press("alt+y")
            sheet = app.query_one(YamlSheet)
            assert sheet.has_focus

            tables = ("sources", 0, "tables")
            sheet.select_path(tables)
            await pilot.pause()
            await pilot.press('insert')
            name = app.query_one("#yaml-value", TextArea)
            details = app.query_one("#yaml-table-details", TextArea)
            assert name.has_focus
            await pilot.press(*"customers", "enter")
            assert name.has_focus and not name.text and sheet.current_path == tables
            await pilot.press(*"returns: US", "tab")
            assert details.has_focus
            details.load_text('description=Refunds; identifier=raw_returns')
            await pilot.press("ctrl+s")
            assert name.has_focus and not name.text and not details.text and sheet.current_path == tables
            await pilot.press(*'discard_me', 'escape')
            assert sheet.has_focus and sheet.current_path == tables
            sheet.select_path((*tables, 2))
            await pilot.press('alt+c', 'i', 'd', 'enter', 'alt+t')
            assert sheet.tests and sheet.current_field == (*tables, 2, 'columns', 0)
            await pilot.press(*'unique', 'enter')
            assert sheet.has_focus and sheet.test_path == (*tables, 2, 'columns', 0, 'data_tests', 0)
            await choose_action(app, pilot, "dbt-close-file")
            assert_empty_editor(app)
            edited = next(p["document"] for p in app.session.workspace["pages"] if p["id"] == page)
            source_entry, = yaml.safe_load(edited)["sources"]
            assert source_entry["name"] == "pending"
            assert source_entry["tables"] == [
                {"name": "orders"},
                {'name': 'customers'},
                {'name': 'returns: US', 'description': 'Refunds', 'identifier': 'raw_returns',
                 'columns': [{'name': 'id', 'data_tests': ['unique']}]}]
            assert "# Catalog" in edited and "# keep this" in edited

            # An incomplete YAML file outside model-paths still opens for repair in RAW.
            await select(files, pilot, ("file", "config/checks.yaml"))
            await choose_action(app, pilot, "yaml-toggle")
            assert not form.is_on_screen and app.editor.has_focus and app.editor.text == "checks: [\n"
            app.open_page(page)
            assert app.editor.text == edited and file.read_bytes() == external.encode()

    asyncio.run(scenario())


def test_table_draft_requires_explicit_add_and_undo_restores_missing_tables(tmp_path):
    root = project(tmp_path)
    original = "sources:\n- name: elsewhere\n  tables: [{name: events}]\n- name: landing  # keep\n"
    file = put(root, "models/sources.yml", original)

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(120, 40)) as pilot:
            files = await open_home(app, pilot, root)
            await select(files, pilot, ("file", "models/sources.yml"))
            await pilot.press("alt+y")
            sheet = app.query_one(YamlSheet)
            source = ("sources", 1)
            sheet.select_path(source)
            await pilot.press('alt+c', *'events', 'tab')
            name = app.query_one("#yaml-value", TextArea)
            details = app.query_one("#yaml-table-details", TextArea)
            assert details.has_focus
            await pilot.press(*'identifier=', 'ctrl+s')
            assert app.query_one('#yaml-error').display and details.text == 'identifier='
            await choose_action(app, pilot, "yaml-toggle")
            assert app.query_one("#yaml-form").is_on_screen and name.text == "events"
            assert details.has_focus and details.text == 'identifier='
            details.load_text('incoming_events')
            screen = app.screen
            await select(files, pilot, ("action", "project-search"))
            assert app.screen is screen and app.query_one("#yaml-error").is_on_screen
            assert name.text == 'events' and details.text == 'incoming_events'
            assert app.editor.text == original
            await choose_action(app, pilot, "dbt-close-file")  # A valid draft isn't confirmation, either.
            assert app.query_one("#yaml-form").is_on_screen and details.has_focus
            assert details.text == 'incoming_events' and app.editor.text == original
            await pilot.pause(app._WORKSPACE_SAVE_INTERVAL + 0.1)
            assert file.read_bytes() == original.encode()

            await pilot.press('enter')
            assert sheet.current_path == (*source, "tables") and name.has_focus
            assert yaml.safe_load(app.editor.text)["sources"] == [
                {"name": "elsewhere", "tables": [{"name": "events"}]},
                {"name": "landing", "tables": [{"name": "events", "identifier": "incoming_events"}]}]
            await pilot.press("alt+y", "ctrl+z")  # A blank next entry doesn't block RAW or add a row.
            assert app.editor.has_focus and app.editor.text == original
            await select(files, pilot, ("action", "project-search"))
            assert app.screen.query_one("#psearch-query", Input).is_on_screen
            await pilot.press("escape")

    asyncio.run(scenario())


def test_git_reconcile_preserves_pending_yaml_table_and_its_revision(tmp_path, repo):
    directory, git = repo
    root = project(directory)
    path = "models/sources.yml"
    original = "sources:\n  - name: landing\n"
    file = put(root, path, original)
    git("add", ".")
    git("commit", "-qm", "original sources")
    git("checkout", "-qb", "other")
    external = original.replace("landing", "upstream")
    put(root, path, external)
    git("commit", "-qam", "change source")
    git("checkout", "-q", "trunk")

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(120, 40)) as pilot:
            files = await open_home(app, pilot, root)
            await select(files, pilot, ("file", path))
            link = dict(app._dbt_file)
            await pilot.press("alt+y")
            app.query_one(YamlSheet).select_path(('sources', 0))
            await pilot.press('alt+c', *'events', 'tab')
            details = app.query_one("#yaml-table-details", TextArea)
            details.load_text('incoming_events')
            assert app.editor.text == original

            git("checkout", "-q", "other")
            report = app.reconcile_workspace(str(root), git_changed=True)
            await pilot.pause()
            assert path in report.conflicting_dirty_pages and path not in report.reloaded_pages
            assert app._dbt_file == link and app.editor.text == original
            assert app.query_one("#yaml-value", TextArea).text == "events"
            assert details.has_focus and details.text == 'incoming_events'
            await pilot.press('enter')
            assert yaml.safe_load(app.editor.text)["sources"] == [
                {"name": "landing", "tables": [{"name": "events", "identifier": "incoming_events"}]}]
            await pilot.press("alt+y", "ctrl+s")
            assert file.read_bytes() == external.encode() and app._dbt_file == link

    asyncio.run(scenario())


def test_adding_a_column_to_a_legacy_text_table_preserves_its_name_and_undo(tmp_path):
    home = project(tmp_path)
    original = 'sources:\n  - name: landing\n    tables:\n      - staging\n      - "orders"  # warehouse table\n'
    put(home, "models/sources.yml", original)

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(100, 36)) as pilot:
            files = await open_home(app, pilot, home)
            await select(files, pilot, ("file", "models/sources.yml"))
            await pilot.press("alt+y")
            sheet = app.query_one(YamlSheet)
            table = ("sources", 0, "tables", 1)
            sheet.select_path(table)
            await pilot.press('alt+c', *'ignored', 'escape')
            assert app.editor.text == original  # Opening or cancelling must not convert anything.
            await pilot.press('alt+c', *'order_id', 'enter')
            assert sheet.has_focus and sheet.current_path == (*table, "columns", 0)
            assert yaml.safe_load(app.editor.text)["sources"][0]["tables"] == [
                "staging", {"name": "orders", "columns": [{"name": "order_id"}]}]
            assert "# warehouse table" in app.editor.text
            await pilot.press("alt+y", "ctrl+z")
            assert app.editor.text == original  # Conversion plus column creation is one undo.

    asyncio.run(scenario())


def test_yaml_names_and_values_edit_on_click_without_leaving_the_workspace(tmp_path):
    root = project(tmp_path)
    original = ("metadata:\n  owner: Alex  # maintainer\nsources:\n"
                "  - schema: raw\n    name: landing\n    tags: [nightly, core]\n  - name: landing\n")
    put(root, "models/sources.yml", original)

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(120, 40)) as pilot:
            files = await open_home(app, pilot, root)
            await select(files, pilot, ("file", "models/sources.yml"))
            await choose_action(app, pilot, "yaml-toggle")
            sheet = app.query_one(YamlSheet)
            workspace_screen = app.screen

            async def click_cell(column):
                region = sheet.content_region
                y = region.y + sheet.cursor_row + 1 - sheet.scroll_offset.y
                x = next(x for x in range(region.x, region.right)
                         if app.screen.get_style_at(x, y).meta.get("column") == column)
                await pilot.click(offset=(x, y), times=2)

            sheet.select_path(("sources", 0))
            await pilot.pause()
            assert [str(cell) for cell in sheet.get_row_at(sheet.cursor_row)][1:] == ['Name', 'landing']
            await click_cell(1)
            key = app.query_one("#yaml-key", Input)
            assert app.screen is workspace_screen and key.has_focus and key.value == "name"
            await pilot.press("a", "l", "i", "a", "s")
            await pilot.press('tab')
            value = app.query_one("#yaml-value", TextArea)
            assert value.has_focus and value.text == "landing" and key.value == "alias"
            await pilot.press("r", "a", "w", "enter")
            await pilot.press('up')
            assert sheet.current_field == ('sources', 0, 'alias')
            await click_cell(2)
            await pilot.press("s", "r", "c")
            await choose_action(app, pilot, "yaml-toggle")  # No Apply click or dialog to dismiss.
            assert app.editor.has_focus and app.editor.text == original.replace("name: landing", "alias: src", 1)

    asyncio.run(scenario())


def test_mixed_switch_normalizes_and_does_not_save_a_sql_preview(tmp_path):
    root = project(tmp_path)
    source(root)
    sql = "{{ config(materialized='table') }}\nselect * from {{ source('landing', 'orders') }} a join raw.orders b on true\n"
    model = put(root, "models/current.sql", sql)

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(145, 55)) as pilot:
            async def wait_for_saved_model():
                expected = app.editor.text
                async with asyncio.timeout(5):
                    while model.read_text() != expected:
                        await pilot.pause(.02)

            tree = await open_home(app, pilot, root)
            await select(tree, pilot, ("file", "models/current.sql"))
            sql_view = app.query_one("#view-sql", Button)
            dbt_view = app.query_one("#view-dbt", Button)
            state = app.query_one("#dbt-file-state", Static)
            path = app.query_one("#dbt-file-path", Static)
            page = app._document_identity
            assert path.is_on_screen and str(path.content) == "models/current.sql"
            assert state.is_on_screen and str(state.content) == "✓ Saved"
            assert dbt_view.has_class("selected") and not sql_view.has_class("selected")
            assert await pilot.click(dbt_view)
            assert app.editor.text == sql and not app._active_page().get("dbt_views")
            await pilot.press("left")
            assert sql_view.has_focus and dbt_view.has_class("selected")
            await pilot.press("enter")
            assert sql_view.has_class("selected") and not dbt_view.has_class("selected") and "{{" not in app.editor.text
            assert path.is_on_screen and state.is_on_screen and str(state.content) == "SQL preview"
            await pilot.pause(app._WORKSPACE_SAVE_INTERVAL + 0.1)
            assert model.read_text() == sql
            assert await pilot.click(dbt_view)
            assert dbt_view.has_class("selected") and app.editor.text.count("{{ source('landing', 'orders') }}") == 2
            assert path.is_on_screen and str(state.content) == "✓ Saved"
            assert app.editor.text.startswith("{{ config(materialized='table') }}")
            assert model.read_text() == sql
            await pilot.pause(app._WORKSPACE_SAVE_INTERVAL + 0.1)
            assert model.read_text() == sql  # The toggle alone is not an edit to the file.
            app.editor.insert("-- edited in dbt\n", (0, 0))
            await wait_for_saved_model()
            assert model.read_text().startswith("-- edited in dbt\n")
            assert model.read_text().count("{{ source('landing', 'orders') }}") == 2
            saved = model.read_bytes()
            assert await pilot.click(sql_view)
            app.editor.insert("-- edited in SQL preview\n", (0, 0))
            async with asyncio.timeout(5):
                while app._active_page()["document"] != app.editor.text:
                    await pilot.pause(.02)
            assert model.read_bytes() == saved
            assert str(state.content) == "SQL preview"
            assert await pilot.click(dbt_view)
            await wait_for_saved_model()
            assert "-- edited in SQL preview" in model.read_text()
            assert model.read_text().count("{{ source('landing', 'orders') }}") == 2
            saved = model.read_bytes()
            assert await pilot.click(sql_view)
            preview = app.editor.text
            assert str(state.content) == "SQL preview"
            app._flush_workspace()
        restored = DataPugApp(workspace(tmp_path))
        async with restored.run_test(size=(145, 55)) as pilot:
            await pilot.pause()
            assert restored._document_identity == page and restored.editor.text == preview
            file_path = restored.query_one("#dbt-file-path", Static)
            state = restored.query_one("#dbt-file-state", Static)
            assert file_path.is_on_screen and str(file_path.content) == "models/current.sql"
            assert state.is_on_screen and str(state.content) == "SQL preview"
            assert restored.query_one("#view-sql").has_class("selected")
            assert model.read_bytes() == saved
            assert restored.set_dbt_enabled(False)
            await pilot.pause()
            assert file_path.is_on_screen and restored.editor.read_only
            assert state.is_on_screen and str(state.content) == "Read-only draft"
            await pilot.press("ctrl+n")
            assert not file_path.is_on_screen and not state.is_on_screen
            assert model.read_bytes() == saved

    asyncio.run(scenario())


def test_project_action_recovers_missing_manifest_without_an_open_model(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "demo", "config-version": 2, "target-path": "build artifacts"})
    profiles = put(tmp_path, "private profiles/profiles.yml", """demo:
  target: dev
  outputs:
    dev: &pg {type: postgres, host: 127.0.0.1, port: 1, user: nobody, password: unused,
              dbname: warehouse, schema: working, threads: 1}
    stage: {<<: *pg, schema: staging}
""")
    monkeypatch.setenv("DBT_POPULATE_CACHE", "false")  # Compile these literal models without a live warehouse.
    put(root, "models/one.sql", "select 1 as id\n")
    put(root, "models/two.sql", "select 2 as id\n")
    output = root / "build artifacts" / "stage"

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path / "workspace", dbt_root=root))
        async with app.run_test(size=(145, 55)) as pilot:
            assert app.set_dbt_project_dir(str(root), target_settings=DbtTargetSettings(str(profiles), "stage"),
                                           runtime_path=sys.prefix)
            tree = app.query_one("#dbt-tree", Tree)
            query = "select 7 as scratch"
            app.editor.load_text(query)
            page = app._document_identity
            problems = app.query_one("#dbt-problems-list", OptionList)

            def notes():
                return "\n".join(str(problems.get_option_at_index(i).prompt) for i in range(problems.option_count))

            async def review():
                await select(tree, pilot, ("action", "compile-project"))
                async with asyncio.timeout(5):
                    while not app.screen.query_one("#dbt-approve-compile", Button).display:
                        await pilot.pause(0.05)
                assert str(output) in str(app.screen.query_one("#dbt-run-target", Static).content)

            async with asyncio.timeout(5):
                while not app.dbt_authoring.current:
                    await pilot.pause(0.05)
            assert "manifest.json" in notes() and "Compile Project" in notes()
            await review()
            await pilot.press("escape")
            assert not (output / "manifest.json").exists()
            await review()
            assert await pilot.click("#dbt-approve-compile")
            async with asyncio.timeout(25):
                while str(app.screen.query_one("#dbt-run-dismiss", Button).label) != "Close":
                    await pilot.pause(0.1)
            report = app.screen.query_one("#dbt-run-nodes", OptionList)
            assert report.option_count == 2, app.screen.query_one("#dbt-message", Static).content
            assert await pilot.click("#dbt-run-dismiss")
            async with asyncio.timeout(5):
                while not app.dbt_authoring.current:
                    await pilot.pause(0.05)
            assert "manifest.json" not in notes()
            assert app._document_identity == page and app.editor.text == query and not app.session.history
            manifest_json = json.loads((output / "manifest.json").read_bytes())
            results = json.loads((output / "run_results.json").read_bytes())
            assert results["metadata"]["invocation_id"] == manifest_json["metadata"]["invocation_id"]
            assert {item["unique_id"] for item in results["results"]} == {"model.demo.one", "model.demo.two"}
            assert results["args"]["target"] == "stage" and not (output.parent / "dev" / "manifest.json").exists()
            assert app.session.dbt_project(str(root)).render_query("select * from {{ ref('two') }}", database="warehouse") == (
                'select * from "warehouse"."staging"."two"')

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy", [False, True], ids=["fresh-checkout", "legacy-artifacts"])
def test_switch_compiles_a_ref_that_navigation_already_resolves(tmp_path, monkeypatch, legacy):
    root = project(tmp_path, extra={"profile": "demo", "config-version": 2})
    put(root, "profiles.yml", """demo:
  target: dev
  outputs:
    dev: {type: postgres, host: 127.0.0.1, port: 1, user: nobody,
          password: unused, dbname: warehouse, schema: dev_schema, threads: 1}
""")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    monkeypatch.setenv("DBT_POPULATE_CACHE", "false")  # Stock Core can compile these models without a server.
    upstream = "select 1 as id\n"
    raw = "select * from {{ ref('upstream') }}\n"
    put(root, "models/upstream.sql", upstream)
    model = put(root, "models/consumer.sql", raw)
    if legacy:
        manifest(root, {"model.demo.upstream": node("upstream", '"warehouse"."legacy"."upstream"')})
    artifact = root / "target/dev/manifest.json"

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(145, 55)) as pilot:
            tree = await open_home(app, pilot, root)
            assert app.set_dbt_project_dir(str(root), runtime_path=sys.prefix)
            await select(tree, pilot, ("file", "models/consumer.sql"))
            page = app._document_identity
            await follow(app, pilot, 0, raw.index("upstream"))
            assert app.editor.text == upstream
            app.open_page(page)
            await pilot.pause()
            dbt_view = app.query_one("#view-dbt", Button)
            sql_view = app.query_one("#view-sql", Button)
            assert await pilot.click(sql_view)
            async with asyncio.timeout(15):
                while (not isinstance(app.screen, DbtRunScreen)
                       or not app.screen.query_one("#dbt-approve-compile", Button).display):
                    await pilot.pause(0.05)
            assert not artifact.exists() and app.editor.text == raw
            assert dbt_view.has_class("selected") and not sql_view.has_class("selected")
            await pilot.press("escape")
            assert not artifact.exists() and app.editor.text == raw and dbt_view.has_class("selected")

            await pilot.pause(0.25)
            assert await pilot.click(sql_view)
            async with asyncio.timeout(15):
                while not app.screen.query_one("#dbt-approve-compile", Button).display:
                    await pilot.pause(0.05)
            assert await pilot.click("#dbt-approve-compile")
            async with asyncio.timeout(20):
                while isinstance(app.screen, DbtRunScreen):
                    await pilot.pause(0.1)
            assert '"warehouse"."dev_schema"."upstream"' in app.editor.text
            assert app.editor.read_only and sql_view.has_class("selected") and not app.session.history
            assert model.read_bytes() == raw.encode()
            assert await pilot.click(dbt_view)
            assert dbt_view.has_class("selected") and app.editor.text == raw and not app.editor.read_only
            assert model.read_bytes() == raw.encode()

    asyncio.run(scenario())


@pytest.mark.parametrize("artifact", [False, True], ids=["live-jinja", "compiled-artifact"])
def test_open_model_previews_and_runs_jinja_without_rewriting_file(tmp_path, parquet_source, artifact):
    root = project(tmp_path, extra={"vars": {"columns": ["id", "label"], "record_id": 2}})
    path = "models/current.sql"
    if artifact:
        raw = "{% if is_incremental() %}\r\nselect id, label from {{ package.pick_records() }}\r\n{% endif %}\r\n"
        manifest(root, {"model.demo.current": node(
            "current", raw_code=raw.strip().replace("\r\n", "\n"),
            compiled_code="select id, label from data where id = 2",
        )})
    else:
        raw = ("{# query the selected record -#}\n"
               "{%- set fields = var('columns') -%}\n"
               "{% if fields %}select {% for field in fields %}{{ field }}{{ ', ' if not loop.last }}{% endfor %}\n"
               "from data where id = {{ var('record_id') }}{% else %}select 0 as id{% endif %}\n")
    model = put(root, path, raw)
    original = model.read_bytes()

    async def scenario():
        session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
        app = DataPugApp(session)
        async with app.run_test(size=(145, 55)) as pilot:
            tree = await open_home(app, pilot, root)
            await select(tree, pilot, ("file", path))
            assert app.editor.text == raw
            await pilot.press("ctrl+k")
            sql = app.query_one("#sql-text", TextArea).text
            assert "select id, label from data where id = 2" == " ".join(sql.split())
            assert not session.history and app.editor.text == raw

            app.editor.focus()
            await pilot.press("ctrl+enter")
            await app.workers.wait_for_complete()
            assert app._main_outcome.rows == [[2, "beta"]]
            assert session.history[0].doc == raw

            dbt_view = app.query_one("#view-dbt", Button)
            sql_view = app.query_one("#view-sql", Button)
            assert dbt_view.has_class("selected")
            assert await pilot.click(sql_view)
            assert sql_view.has_class("selected") and app.editor.read_only
            assert str(app.query_one("#dbt-file-state", Static).content) == "SQL preview (read-only)"
            assert " ".join(app.editor.text.split()) == " ".join(sql.split())
            await pilot.press("ctrl+enter")
            await app.workers.wait_for_complete()
            assert len(session.history) == 2 and app._main_outcome.rows == [[2, "beta"]]
            await pilot.pause(app._WORKSPACE_SAVE_INTERVAL + 0.1)
            assert model.read_bytes() == original

            if artifact:
                (root / "target" / "manifest.json").unlink()  # Restoring does not depend on artifacts.
            assert await pilot.click(dbt_view)
            assert dbt_view.has_class("selected") and not app.editor.read_only and app.editor.text == raw
            assert model.read_bytes() == original

    asyncio.run(scenario())


def test_git_diff_and_external_edit_do_not_overwrite_disk(tmp_path, repo, monkeypatch):
    directory, git = repo
    root = project(directory)
    model = put(root, "models/current.sql", "select 1\n")
    caller_index = tmp_path / "caller.index"
    monkeypatch.setenv("GIT_INDEX_FILE", str(caller_index))

    git("add", "--", "models/current.sql", cwd=root)
    git("commit", "-qm", "baseline", cwd=root)
    model.write_text("select 2\n", newline="\n")
    git("add", "--", "models/current.sql", cwd=root)
    model.write_text("select 3\n", newline="\n")

    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(145, 55)) as pilot:
            tree = await open_home(app, pilot, root)
            await select(tree, pilot, ("file", "models/current.sql"))
            model.write_text("select 5\n", newline="\n")  # External edit after opening the model.
            app.editor.load_text("select 4\n")
            async with asyncio.timeout(5):
                while app.session.workspace["document"] != "select 4\n":
                    await pilot.pause(.02)
            assert model.read_text() == "select 5\n"
            assert app.editor.text == "select 4\n"
            assert str(app.query_one("#dbt-file-state", Static).content) == "Draft"
            await choose_action(app, pilot, "dbt-file-diff")
            await app.workers.wait_for_complete()
            await pilot.pause()
            diff = app.screen.query_one("#dbt-diff-text", TextArea).text
            assert "-select 1\n+select 2" in diff
            assert "-select 2\n+select 5" in diff
            assert "-select 5\n+select 4" in diff
            await pilot.press("escape")
            await select(tree, pilot, ("action", "reload"))
            assert app.editor.text == "select 5\n"
            app.editor.action_undo()
            assert app.editor.text == "select 4\n"
            async with asyncio.timeout(5):
                while model.read_text() != "select 4\n":
                    await pilot.pause(.02)

    asyncio.run(scenario())
    assert not caller_index.exists()


def test_assistant_applies_ten_tests_that_real_dbt_documents(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"test-paths": ["checks"]})
    original = "select " + ", ".join(f"{i} as col_{i}" for i in range(10)) + ", 42 as manual_limit"
    model = put(root, "models/orders.sql", original)
    metadata = put(root, "models/properties.yml", "# an authored comment\nversion: 2\nmodels:\n  - name: orders\n    config: {tags: [keep]}\n")
    names = [f"orders_col_{i}_required" for i in range(10)]
    edited = "-- Reviewed projection\n" + original + "\n"
    steps = [
        ("write_file", {"path": "models/orders.sql", "content": edited}),
        ("edit_file", {
            "path": "models/properties.yml",
            "old_text": "models:\n  - name: orders",
            "new_text": "models:\n  - name: orders\n    description: Synthetic order fields",
        }),
        *[
            ("write_file", {
                "path": f"checks/{name}.sql",
                "content": f"select * from {{{{ ref('orders') }}}} where col_{i} is null\n",
                "create_only": True,
            })
            for i, name in enumerate(names)
        ],
    ]

    async def scenario():
        session = workspace(tmp_path)
        session.update_settings(ai=AIConfig(base_url="http://127.0.0.1:9999/v1", model="synthetic"),
                                remember_ai_key=False, ai_auto_accept=False)
        install_omp(session, script_steps(steps, reply="Staged 10 tests, model comment, and description."), config=None)
        app = DataPugApp(session)
        async with app.run_test(size=(155, 60)) as pilot:
            tree = await open_home(app, pilot, root)
            tests = tree_node(tree.root, ("group", "tests"))
            models = tree_node(tree.root, "models")
            assert tree.root.children[tree.root.children.index(models) + 1] is tests
            await select(tree, pilot, ("file", "models/orders.sql"))
            model_page = app._document_identity
            await select(tree, pilot, ("action", "test"))
            app.screen.query_one("#dbt-test-name", Input).value = "orders_nonnegative"
            test_sql = app.screen.query_one("#dbt-test-sql", TextArea)
            test_sql.focus()
            test_sql.move_cursor((2, 6))
            await pilot.press("m", "a", "n", "ctrl+space", "tab", "space", "less_than_sign", "space", "0")
            assert "where manual_limit < 0" in test_sql.text
            await pilot.click("#dbt-test-create")
            manual_test = root / "checks/orders_nonnegative.sql"
            assert manual_test.read_text() == "select *\nfrom {{ ref('orders') }}\nwhere manual_limit < 0\n"
            app.open_page(model_page)
            await app.workers.wait_for_complete()
            tests = tree_node(tree.root, ("group", "tests"))
            assert tree_node(tests, ("file", "checks/orders_nonnegative.sql")) is not None
            await select(tree, pilot, ("file", "checks/orders_nonnegative.sql"))
            assert app.editor.text == manual_test.read_text()
            app.open_page(model_page)
            await choose_action(app, pilot, "open-ai")
            app.query_one("#ai-input", TextArea).load_text("Make me 10 tests for this model, describe it, and add a review comment")
            await pilot.click("#ai-send")
            await finish_chat(app, pilot)
            assert sorted(path.stem for path in (root / "checks").glob("*.sql")) == [manual_test.stem]
            assert "Synthetic order fields" not in metadata.read_text()
            assert model.read_text() == original
            assert not app.query_one("#ai-apply", Button).disabled
            await pilot.click("#ai-apply")
            assert app.editor.text == edited
            assert sorted(path.stem for path in (root / "checks").glob("*.sql")) == sorted([*names, manual_test.stem])
            tabs = app.query_one("#explorer-tabs", TabbedContent)
            await pilot.click(tabs.get_tab("tab-dbt"))
            await app.workers.wait_for_complete()
            tests = tree_node(tree.root, ("group", "tests"))
            assert all(tree_node(tests, ("file", f"checks/{name}.sql")) is not None for name in names)
            await select(tree, pilot, ("file", f"checks/{names[0]}.sql"))
            assert app.editor.text == (root / "checks" / f"{names[0]}.sql").read_text()
            assert "Synthetic order fields" in metadata.read_text()
            assert metadata.read_text().startswith("# an authored comment")
            assert "tags: [keep]" in metadata.read_text()
            assert model.read_text() == edited
            assert not session.history
            with socket.socket() as port_check:
                port_check.bind(("127.0.0.1", 0))
                port = port_check.getsockname()[1]
            await select(tree, pilot, ("action", "docs"))
            app.screen.query_one("#dbt-docs-port", Input).value = str(port)
            await pilot.click("#dbt-docs-start")
            await app.workers.wait_for_complete()
            docs = app.query_one(DbtExplorer).docs
            assert docs.port == port
            url = f"http://127.0.0.1:{port}/"
            async with httpx.AsyncClient(trust_env=False) as browser:
                assert (await browser.get(url)).status_code == 200
                nodes = (await browser.get(url + "manifest.json")).json()["nodes"]
                assert nodes["model.demo.orders"]["description"] == "Synthetic order fields"
                for name in [*names, manual_test.stem]:
                    assert nodes[f"test.demo.{name}"]["depends_on"]["nodes"] == ["model.demo.orders"]
                assert (await browser.get(url + "profiles.yml")).status_code == 404
                await select(tree, pilot, ("action", "stop-docs"))
                await app.workers.wait_for_complete()
                with pytest.raises(httpx.ConnectError):
                    await browser.get(url)

    asyncio.run(scenario())


def test_paths_exclude_credentials_and_refuse_external_changes(tmp_path):
    root = project(tmp_path)
    path = put(root, "models/utf8.yml", "\ufeffversion: 2\r\n")
    put(root, "models/profiles.yml", "secret: no\n")
    files = DbtFiles(root)
    with pytest.raises(DbtError, match="profiles"):
        files.read("models/profiles.yml")
    baseline = files.read("models/utf8.yml")
    files.save("models/utf8.yml", baseline.text + "models: []\r\n", baseline.revision)
    assert path.read_bytes() == b"\xef\xbb\xbfversion: 2\r\nmodels: []\r\n"
    with pytest.raises(DbtError, match="changed on disk"):
        files.save("models/utf8.yml", "version: 2", baseline.revision)


@pytest.mark.parametrize("entered", ["top_5_custies", "top_5_custies.sql"])
def test_rename_model_with_private_profiles(tmp_path, entered):
    home = project(tmp_path)
    old = put(home, "models/new_model.sql", "select 1 as customer_id\n")
    new = home / "models/top_5_custies.sql"
    ref = put(home, "models/report.sql", "select * from {{ ref('new_model') }}\n")
    profile = put(home, "profiles.yml", "# Private dbt connection settings\n")
    nested = put(home, "models/private/Profiles.YAML", "# {{ ref('new_model') }}\n")

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path / "workspace", dbt_root=home))
        async with app.run_test(size=(135, 50)) as pilot:
            app.open_dbt_file(str(home), "models/new_model.sql")
            await pilot.press("f2")
            dialog = app.screen
            dialog.query_one("#dbt-rename-name", Input).value = entered
            assert await pilot.click("#dbt-rename-submit")
            await app.workers.wait_for_complete()
            diff = dialog.query_one("#dbt-rename-diff", TextArea).text
            assert "models/top_5_custies.sql" in diff, str(dialog.query_one("#dbt-message", Static).content)
            assert "ref('top_5_custies')" in diff and "profiles.y" not in diff.casefold()
            assert old.exists() and not new.exists()
            profile.write_bytes(b"# Updated private settings\n")
            # Preview and Apply share a button; don't send Apply during its first press animation.
            await pilot.pause(dialog.query_one('#dbt-rename-submit', Button).active_effect_duration)
            assert await pilot.click("#dbt-rename-submit")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen is not dialog and app._dbt_file["path"] == "models/top_5_custies.sql"
            assert not old.exists() and new.read_bytes() == b"select 1 as customer_id\n"
            assert ref.read_bytes() == b"select * from {{ ref('top_5_custies') }}\n"
            assert profile.read_bytes() == b"# Updated private settings\n"
            assert nested.read_bytes() == b"# {{ ref('new_model') }}\n"

    asyncio.run(scenario())


def test_rename_refuses_new_project_reference_after_review(tmp_path):
    home = project(tmp_path)
    model = put(home, "models/base.sql", "select 1 as id\n")
    ref = "select * from {{ ref('base') }}\n"
    report = put(home, "models/report.sql", ref)
    files = DbtFiles(home)
    plan = plan_rename(files, "models/base.sql", "upstream")

    # A concurrent addition could otherwise keep a reference to the old name
    # even if every file in the diff still has its original revision.
    late = put(home, "tests/new_check.sql", ref)
    with pytest.raises(DbtError, match="no longer safe"):
        apply_rename(files, plan)
    assert model.read_text() == "select 1 as id\n"
    assert report.read_text() == late.read_text() == ref
    assert not (home / "models/upstream.sql").exists()


def test_star_reveals_partial_source_without_rewriting_projection(tmp_path):
    home = project(tmp_path)
    put(home, "models/sources.yml", """version: 2
sources:
  - name: landing
    tables:
      - name: orders
        columns: [{name: id, data_type: bigint}]
""")
    path = "models/report.sql"
    text = "select o.* from {{ source('landing', 'orders') }} o\n"
    put(home, path, text)
    index = DbtIndex(DbtFiles(home), {})
    result = analyze_file(index, path, text, "postgres", SchemaContext())

    # YAML documents one field; it is not evidence that the warehouse relation
    # has only one field. Expanding this projection could drop data.
    star, = result.stars
    assert text[star.start:star.end] == "o.*"
    assert any("id" in label and "bigint" in label.lower() for label in star.columns)
    assert not star.replacement
