"""Pilot coverage for navigating between Lineage and ordinary documents."""
from __future__ import annotations

from textual.widgets import OptionList, TabbedContent, Tree

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_workspace import open_home, tree_node
from tests.test_lineage_workspace import lineage_project
from tests.test_native_tui import async_test


async def open_config(tree, pilot, *, mouse=False):
    node = tree_node(tree.root, ('file', 'dbt_project.yml'))
    assert node is not None and tree.is_on_screen
    tree.scroll_to_node(node, animate=False)
    await pilot.pause()
    if mouse:
        y = tree.gutter.top + node.line - tree.scroll_offset.y
        assert await pilot.click(tree, offset=(tree.gutter.left + 10, y))
    else:
        tree.focus()
        tree.move_cursor(node)
        await pilot.press('enter')
    await feedback_ready(tree.app, pilot)


def assert_full_editor(app):
    lineage = app.lineage
    assert lineage.is_open and not lineage.visible and not lineage.editor_visible
    assert not lineage.canvas.is_on_screen and not lineage.code_popup.display and not lineage.diff_popup.display
    assert not lineage.graph_edit_key and not lineage.graph_show_key
    assert app.query_one('#lineage-tab-open').is_on_screen
    assert app.query_one('#query-toolbar').is_on_screen and not app.query_one('#lineage-editor-header').is_on_screen
    assert app.editor.is_on_screen and app.editor.has_focus


@async_test
async def test_files_opens_new_current_and_background_config_from_lineage(tmp_path, d1_source, d1_harness):
    root, sql = lineage_project(tmp_path)
    config = (root / 'dbt_project.yml').read_bytes()
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(160, 52)) as pilot:
        tree = await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        model = app._document_identity
        requests = list(d1_harness.requests)
        app.action_dbt_lineage()
        await feedback_ready(app, pilot)
        assert await pilot.click('#lineage-open')
        await feedback_ready(app, pilot)
        graph = app.lineage
        key = graph.canvas.focused_key
        assert graph.canvas.view.has_focus and key
        tabs = app.query_one('#dbt-panels', TabbedContent)
        files = tabs.get_tab('dbt-panel-files')
        files.scroll_visible(animate=False, immediate=True)
        await pilot.pause()
        assert await pilot.click(files)
        await pilot.pause()
        await open_config(tree, pilot, mouse=True)
        assert_full_editor(app)
        page = app._document_identity
        assert page != model and app._dbt_file['path'] == 'dbt_project.yml'
        assert app.editor.file_format == 'yaml' and app.editor.text.splitlines() == config.decode().splitlines()
        app.editor.move_cursor((1, 2))

        # The same page is still loaded behind the graph. Enter must reveal it
        # without a reload, and dismiss the read-only preview at the same time.
        assert await pilot.click('#lineage-tab-open')
        await feedback_ready(app, pilot)
        assert graph.canvas.view.has_focus and graph.canvas.focused_key == key
        graph.show_node(key)
        await pilot.pause()
        assert graph.code_popup.viewer.has_focus
        await open_config(tree, pilot)
        assert_full_editor(app)
        assert app._document_identity == page and app.editor.cursor_location == (1, 2)
        # A queued canvas request must not retarget the now-visible document.
        graph.canvas.post_message(graph.canvas.OpenNode(key))
        await pilot.pause()
        assert app._document_identity == page and app.editor.has_focus

        # In-graph Edit deliberately keeps Lineage, but a Files click is a
        # document switch even when that file already has a background tab.
        assert await pilot.click('#lineage-tab-open')
        await feedback_ready(app, pilot)
        graph.edit_node(key)
        await feedback_ready(app, pilot)
        assert graph.graph_edit and app._document_identity == model and app.editor.text == sql
        await pilot.resize_terminal(90, 26)
        await pilot.pause()
        await pilot.press('alt+1')
        await open_config(tree, pilot, mouse=True)
        assert_full_editor(app)
        assert app._document_identity == page and app.editor.cursor_location == (1, 2)
        assert (root / 'dbt_project.yml').read_bytes() == config
        assert not app.session.history and d1_harness.requests == requests


@async_test
async def test_current_tab_pages_and_new_query_leave_lineage_without_late_focus(tmp_path, d1_source):
    root, sql = lineage_project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    async with app.run_test(size=(160, 52)) as pilot:
        await open_home(app, pilot, root)
        app.open_dbt_file(str(root), 'models/marts/fct_shutdown_scenarios.sql')
        model = app._document_identity
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        graph = app.lineage
        graph.open_node(graph.canvas.focused_key, split=True)
        await feedback_ready(app, pilot)
        assert graph.split and app.editor.has_focus
        assert await pilot.click('#dbt-file-path')
        await pilot.pause()
        assert_full_editor(app)

        assert await pilot.click('#lineage-tab-open')
        await feedback_ready(app, pilot)
        tabs = app.query_one('#explorer-tabs', TabbedContent)
        pages = tabs.get_tab('tab-pages')
        pages.scroll_visible(animate=False, immediate=True)
        await pilot.pause()
        assert await pilot.click(pages)
        await pilot.pause()
        listing = app.query_one('#pages-list', OptionList)
        listing.highlighted = listing.get_option_index(model)
        listing.focus()
        await pilot.press('enter')
        await pilot.pause()
        assert_full_editor(app)
        assert app._document_identity == model and app.editor.text == sql

        # Both requests land before the refresh that normally focuses the DAG.
        graph.open_graph()
        app.action_new_query()
        await feedback_ready(app, pilot)
        assert_full_editor(app)
        assert app._document_identity != model and app._dbt_file is None and not app.editor.text
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        assert graph.canvas.view.has_focus
        await pilot.press('ctrl+n')
        await pilot.pause()
        assert_full_editor(app)
        assert await pilot.click('#lineage-tab-close')
        await pilot.pause()
        assert not graph.is_open and app.editor.has_focus


@async_test
async def test_stale_files_and_page_events_cannot_retarget_a_new_source(tmp_path, parquet_source, d1_source):
    root, _ = lineage_project(tmp_path)
    session = Session({src.id: src for src in (parquet_source, d1_source)}, data_dir=tmp_path / 'workspace')
    app = DataPugApp(session)
    async with app.run_test(size=(160, 52)) as pilot:
        tree = await open_home(app, pilot, root)
        await open_config(tree, pilot)
        previous = app._document_identity
        old = tree_node(tree.root, ('file', 'dbt_project.yml'))
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        assert app.select_source(d1_source.id)
        await pilot.pause()
        assert not app.lineage.is_open and not app.lineage.canvas.is_on_screen
        destination = app.editor if app._document_identity else app.query_one('#tab-new')
        assert destination.is_on_screen and destination.has_focus
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
        app.show_dbt_explorer('dbt-panel-files')
        await app.workers.wait_for_complete()
        await pilot.pause()
        app.open_dbt_file(str(root), 'models/report.sql')
        current = app._document_identity
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        tree.post_message(Tree.NodeSelected(old))
        await pilot.pause()
        app.open_page(previous)
        app.open_dbt_file(str(root), 'models/missing.sql')
        await pilot.pause()
        assert app._document_identity == current and app.lineage.canvas.view.has_focus
        assert app._dbt_file['path'] == 'models/report.sql'
        await open_config(tree, pilot)
        assert_full_editor(app)
        assert app._document_identity not in {previous, current}
        assert app._dbt_file['path'] == 'dbt_project.yml' and not session.history
