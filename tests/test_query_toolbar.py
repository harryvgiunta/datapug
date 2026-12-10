"""Use the same mounted controls as mouse and keyboard users."""
import pytest
from textual.widgets import Button, OptionList, Select, Tooltip

from datapug.tui.app import DataPugApp
from datapug.tui.destinations import ProjectConnectionScreen
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_execution_destinations import sqlite_project as sqlite_project
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action, choose_run_mode


def assert_toolbar_above_editor(app):
    toolbar = app.query_one("#query-toolbar").region
    editor = app.editor.region
    assert (toolbar.x, toolbar.right) == (editor.x, editor.right)
    assert toolbar.bottom <= editor.y
    controls = [app.query_one("#" + key) for key in
                ("toolbar-new-query", "run-query", "run-mode", "dbt-model-run", "page-doc-ai", "dbt-view-controls",
                 "git-diff-controls", "open-find", "format-query", "query-actions")]
    visible = [control for control in controls if control.display]
    positions = [(control.region.y, control.region.x) for control in visible]
    assert positions == sorted(positions)
    for i, control in enumerate(visible):
        assert control.is_on_screen and toolbar.contains_region(control.region)
        assert not any(control.region.overlaps(other.region) for other in visible[:i])
        hit, _ = app.screen.get_widget_at(*control.region.center)
        assert hit is control or control in hit.ancestors
    return toolbar


@pytest.mark.parametrize("size", [(140, 40), (80, 24)])
@async_test
async def test_toolbar_new_query_opens_blank_page_without_running(size, tmp_path, parquet_source):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=size) as pilot:
        draft = "select 12 as keep_me"
        original = app._document_identity
        app.editor.load_text(draft)
        app.editor.move_cursor((0, 7))
        await pilot.pause()
        assert_toolbar_above_editor(app)
        new = app.query_one("#toolbar-new-query", Button)
        run = app.query_one("#run-query", Button)
        assert new.render_line(0).text.strip() == "+" and new.name == "New Query Page"
        assert "New Query Page" in str(new.tooltip) and "Ctrl+N" in str(new.tooltip)
        assert new.region.y == run.region.y and new.region.right == run.region.x

        assert await pilot.click(new)
        assert app._document_identity and app._document_identity != original
        assert app.editor.has_focus and app.editor.text == "" and app.editor.cursor_location == (0, 0)
        assert session.source is parquet_source and not session.history
        app.open_page(original)
        assert app.editor.text == draft and app.editor.cursor_location == (0, 7)


@async_test
async def test_run_at_caret_does_not_execute_neighbouring_statements(tmp_path, parquet_source):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(116, 40)) as pilot:
        doc = "create table unintended (n integer);\n\nselect ';' as marker;\nselect 3"
        app.editor.load_text(doc)
        app.editor.focus()
        app.editor.move_cursor((2, 8))
        await choose_action(app, pilot, "run-statement")
        await app.workers.wait_for_complete()
        assert app._main_outcome.rows == [[";"]]
        assert [item.doc for item in session.history] == ["select ';' as marker"]
        assert "unintended" not in parquet_source.datasets and app.editor.text == doc
        app.editor.move_cursor((1, 0))
        await choose_action(app, pilot, "run-statement")
        await app.workers.wait_for_complete()
        assert len(session.history) == 1


@async_test
async def test_toolbar_modes_do_not_execute_or_replace_native_shortcuts(tmp_path):
    home = project(tmp_path)
    path = "models/orders.sql"
    put(home, path, "select 12 as count\n")
    app = DataPugApp(Session(dbt_root=home))
    async with app.run_test(size=(80, 32)) as pilot:
        app.open_dbt_file(str(home), path)
        await app.workers.wait_for_complete()
        await pilot.pause()
        workspace_screen = app.screen
        row = assert_toolbar_above_editor(app)
        header = app.query_one("#document-header").region
        assert header.bottom == row.y and row.contains_region(app.query_one("#dbt-view-controls").region)
        target = app.query_one("#dbt-destination")
        assert app.editor.region.bottom <= target.region.y < app.query_one("#output-slot").region.y
        assert str(app.query_one("#run-query", Button).label) == "Connect to run"

        await choose_run_mode(app, pilot, "dbt-compile")
        await choose_run_mode(app, pilot, "dbt-run")
        assert app.screen is workspace_screen and not app.session.history and not (home / "target").exists()
        app.editor.focus()
        await pilot.press("ctrl+enter")
        assert isinstance(app.screen, ProjectConnectionScreen)  # Always native Run, never materialize.
        await pilot.press("escape")
        assert await pilot.click("#toolbar-new-query")
        assert app.query_one("#run-mode", Select).value == "sql"
        assert app.screen is workspace_screen and not app.session.history and not (home / "target").exists()


@async_test
async def test_sqlite_controls_follow_editor_and_side_panes(sqlite_project):
    app = DataPugApp(Session(dbt_root=sqlite_project))
    app.TOOLTIP_DELAY = 0.01
    async with app.run_test(size=(144, 40), tooltips=True) as pilot:
        await app.workers.wait_for_complete()
        app.action_new_query()
        app.editor.load_text("select 1")
        await pilot.pause()
        tabs = app.query_one("#explorer-tabs")
        show = app.query_one("#show-explorer", Button)
        sidebar = app.query_one("#show-sidebar", Button)
        assert not show.is_on_screen
        assert await pilot.click(tabs.get_tab("tab-schema"))
        mode = app.query_one("#run-mode", Select)
        assert mode.value == "dbt-query" and mode.is_on_screen
        schema = app.query_one("#schema-tree")
        wide = assert_toolbar_above_editor(app)
        assert schema.is_on_screen and schema.region.right <= wide.x

        app.query_one("#explorer-splitter").focus()
        await pilot.press("shift+right")
        resized = assert_toolbar_above_editor(app)
        assert resized.x > wide.x and resized.right == wide.right
        await pilot.hover(sidebar)
        await pilot.pause(0.1)
        tip = app.screen.query_one(Tooltip)
        assert tip.display and str(tip.content) == "toggle Conversations / Runs"
        assert await pilot.click(sidebar)
        await pilot.pause()
        middle = assert_toolbar_above_editor(app)
        assistant = app.query_one("#assistant-slot")
        assert assistant.is_on_screen and middle.right <= assistant.region.x < resized.right
        assert app.ai_panel.is_on_screen and not sidebar.is_on_screen
        assert tabs.get_tab("tab-schema").region.y == app.query_one("#sidebar-conversations").region.y == middle.y
        assert app.query_one("#explorer-close").region.y == app.query_one("#assistant-close").region.y == middle.y
        app.query_one("#ai-splitter").focus()
        await pilot.press("shift+left")
        await pilot.pause()
        assert assert_toolbar_above_editor(app).right < middle.right
        assert await pilot.click("#assistant-close")
        await pilot.pause()  # The new editor width triggers the toolbar's own resize layout.
        assert assert_toolbar_above_editor(app) == resized
        assert sidebar.is_on_screen

        assert await pilot.click(tabs.get_tab("tab-dbt"))
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await app.workers.wait_for_complete()
        await pilot.resize_terminal(60, 28)
        await pilot.pause()
        narrow = assert_toolbar_above_editor(app)
        assert tabs.active == "tab-dbt" and app.query_one("#explorer-slot").region.right <= narrow.x
        scope = app.query_one("#dbt-model-run", Select)
        assert scope.is_on_screen and mode.is_on_screen
        scope.focus()
        await pilot.press("enter")
        assert scope.expanded
        menu = scope.query_one(OptionList)
        assert app.screen.get_widget_at(*menu.content_region.center)[0] is menu
        await pilot.press("escape")
        await pilot.click(mode)
        assert mode.expanded
        menu = mode.query_one(OptionList)
        index = next(i for i, (_, value) in enumerate(mode._options) if value == "dbt-compile")
        await pilot.click(offset=(menu.content_region.x + 1, menu.content_region.y + index))
        assert mode.value == "dbt-compile" and not mode.expanded
        assert not app.session.history and not (sqlite_project / "target").exists()

        assert await pilot.click("#explorer-close")
        await pilot.pause()
        assert assert_toolbar_above_editor(app).x < narrow.x
        await pilot.hover(show)
        await pilot.pause(0.1)
        assert tip.display and str(tip.content) == "toggle Explorer"
        assert await pilot.click(show)  # Narrow header, desktop side pane.
        assert tabs.is_on_screen and tabs.active == "tab-dbt"
        assert not show.is_on_screen and tabs.has_focus_within
        assert await pilot.click("#explorer-close")
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert_toolbar_above_editor(app)
        brand = app.query_one("#workspace-brand").region
        run = app.query_one("#run-query").region
        assert brand.bottom == show.region.y and show.region.bottom == run.y
        assert brand.x <= show.region.center[0] < brand.right
        assert await pilot.click(show)  # Compact drawer, without changing desktop pane preferences.
        assert tabs.active == "tab-dbt" and not app.session.pane_visibility["schema"]
        assert app.query_one("#explorer-slot").is_on_screen
        assert not show.is_on_screen
        assert not any(control.is_on_screen for control in (app.query_one("#run-query"), mode, scope))
        await pilot.press("escape")
        assert_toolbar_above_editor(app)
        assert show.is_on_screen

        app.action_dbt_selection()
        await pilot.pause()
        assert app.runs_panel.query_one("#dbt-run-options-preview", Button).is_on_screen
        assert app.runs_panel.query_one("#dbt-close", Button).is_on_screen
        await pilot.press("escape")
        assert not app.runs_panel.query("#dbt-run-options")
        assert app.runs_panel.query_one("#runs-selection", Button).is_on_screen
        await pilot.press("escape")
        assert not app.runs_panel.is_on_screen and not app.runs.records
        assert_toolbar_above_editor(app)


@async_test
async def test_actions_highlight_dismiss_and_reopen_on_narrow_bench(tmp_path):
    home = project(tmp_path)
    app = DataPugApp(Session(dbt_root=home))
    async with app.run_test(size=(60, 28)) as pilot:
        app.editor.load_text("select 1")
        await pilot.pause()
        original = app._document_identity
        assert await pilot.click("#query-actions")
        listing = app.screen.query_one("#query-action-list", OptionList)
        labels = [str(option.prompt) for option in listing.options]
        assert labels == sorted(labels, key=str.casefold)
        trigger = app.query_one("#query-actions", Button).region
        assert listing.region.y == trigger.bottom and listing.region.x <= trigger.x < listing.region.right
        listing.highlighted = listing.get_option_index("query-new")
        await pilot.press("escape")
        assert app._document_identity == original and app.editor.text == "select 1"
        assert await pilot.click("#query-actions")
        listing = app.screen.query_one("#query-action-list", OptionList)
        listing.highlighted = listing.get_option_index("page-details-toggle")
        await pilot.press("enter")
        assert app._document_identity == original and app.query_one("#page-name").has_focus
        assert not app.session.history


@async_test
async def test_actions_dropdown_leaves_editor_and_results_visible(tmp_path, parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path))
    async with app.run_test(size=(140, 40)) as pilot:
        # The menu opens by its trigger; it must not cover the draft or results elsewhere.
        app.editor.load_text("select upper('pagilaresult');\n-- VisibleDraft")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app._main_outcome.rows == [["PAGILARESULT"]]
        assert await pilot.click("#query-actions")
        rendered = app.export_screenshot(simplify=True)
        assert "Fold/Expand" in rendered
        assert "VisibleDraft" in rendered and "PAGILARESULT" in rendered
