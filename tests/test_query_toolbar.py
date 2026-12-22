"""Use the same mounted controls as mouse and keyboard users."""
import pytest
from textual.widgets import Button, OptionList, Tooltip

from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtFullRefreshConfirmScreen, DbtRunScreen
from datapug.tui.destinations import ProjectConnectionScreen
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_execution_destinations import dispatches as dispatches, settle, sqlite_project as sqlite_project
from tests.test_native_tui import async_test
from tests.toolbar_support import action_available, choose_action, choose_run_mode


def assert_toolbar_above_editor(app):
    toolbar = app.query_one("#query-toolbar").region
    editor = app.editor.region
    assert (toolbar.x, toolbar.right) == (editor.x, editor.right)
    assert toolbar.bottom <= editor.y
    controls = [app.query_one("#" + key) for key in
                ("run-sql", "run-query", "run-arrow", "dbt-destination", "dbt-view-controls",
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
        assert app.query_one("#run-query", Button).render_line(0).text.strip() == "RUN SQL"
        new = app.query_one("#tab-new", Button)
        assert new.render_line(0).text.strip() == "+ Query" and new.name == "New Query Page"
        assert "New Query Page" in str(new.tooltip) and "Ctrl+N" in str(new.tooltip)
        assert new.is_on_screen and app.query_one("#document-header").region.contains_region(new.region)

        assert await pilot.click(new)
        assert app._document_identity and app._document_identity != original
        assert app.editor.has_focus and app.editor.text == "" and app.editor.cursor_location == (0, 0)
        assert session.source is parquet_source and not session.history
        app.open_page(original)
        assert app.editor.text == draft and app.editor.cursor_location == (0, 7)

        # Toolbar New query button (#toolbar-new-query) is always visible across wide, compact and tiny viewports
        # and creates a scratch query page without running SQL.
        toolbar_new = app.query_one("#toolbar-new-query", Button)
        assert toolbar_new.display and toolbar_new.is_on_screen
        assert await pilot.click(toolbar_new)
        assert app._document_identity and app._document_identity != original and app.editor.text == ""
        assert not session.history

        # Even in tiny viewports or compact maximized-output (context-only), New query cannot be hidden.
        await pilot.resize_terminal(44, 15)
        await pilot.pause()
        assert toolbar_new.display and toolbar_new.is_on_screen
        assert new.display and new.is_on_screen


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
        assert not await action_available(app, pilot, "run-statement")
        await app.workers.wait_for_complete()
        assert len(session.history) == 1


@async_test
async def test_run_choices_leave_native_shortcuts_and_new_page_default_intact(tmp_path):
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
        assert row.contains_region(target.region) and target.is_on_screen
        assert str(app.query_one("#run-query", Button).label) == "Connect to run"

        await choose_run_mode(app, pilot, "dbt-selection")
        assert app.runs_panel.query_one("#dbt-run-options").is_on_screen
        await pilot.press("escape", "escape")
        assert str(app.query_one("#run-query", Button).label) == "dbt resources…"
        assert app.screen is workspace_screen and not app.session.history and not (home / "target").exists()
        app.editor.focus()
        await pilot.press("ctrl+enter")
        assert isinstance(app.screen, ProjectConnectionScreen)  # Always native Run, never materialize.
        await pilot.press("escape")
        assert await pilot.click("#tab-new")
        assert str(app.query_one("#run-query", Button).label) == "Connect to run"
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
        arrow = app.query_one("#run-arrow", Button)
        assert app.query_one("#run-query", Button).render_line(0).text.strip() == "RUN SQL" and arrow.is_on_screen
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
        assert tip.display and "sidebar" in str(tip.content).lower()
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
        assert app.query_one("#git-diff-controls").is_on_screen
        assert app.query_one("#git-diff-off", Button).render_line(0).text.strip() == "Off"
        assert tabs.active == "tab-dbt" and app.query_one("#explorer-slot").region.right <= narrow.x
        assert arrow.is_on_screen
        arrow.focus()
        await pilot.press("enter")
        menu = app.screen.query_one("#run-action-list", OptionList)
        assert app.screen.get_widget_at(*menu.content_region.center)[0] is menu
        await pilot.press("escape")
        assert await pilot.click(arrow)
        menu = app.screen.query_one("#run-action-list", OptionList)
        index = menu.get_option_index("dbt-compile")
        await pilot.click(offset=(menu.content_region.x + 1, menu.content_region.y + index))
        await pilot.pause()
        assert isinstance(app.screen, DbtRunScreen)
        await pilot.press("escape")
        assert app.query_one("#run-query", Button).render_line(0).text.strip() == "Compile model"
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
        assert not any(control.is_on_screen for control in (app.query_one("#run-query"), arrow))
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
async def test_selected_command_wraps_below_sql_without_shrinking(sqlite_project, dispatches):
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(180, 44)) as pilot:
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await settle(app, pilot)
        await choose_run_mode(app, pilot, "dbt-run")
        await settle(app, pilot)
        assert await pilot.click("#assistant-close")  # Runs opens beside the editor.
        await pilot.pause()
        sql, run, arrow = (app.query_one(key, Button) for key in ("#run-sql", "#run-query", "#run-arrow"))
        assert sql.region.y == run.region.y and run.region.width >= 14

        await pilot.resize_terminal(60, 28)
        await pilot.pause()
        assert_toolbar_above_editor(app)
        assert sql.render_line(0).text.strip() == "RUN SQL"
        assert run.region.y == sql.region.bottom and run.region.width >= 14
        assert run.render_line(0).text.strip() == "Run model"
        assert run.region.right == arrow.region.x and run.region.y == arrow.region.y


@async_test
async def test_native_run_choice_executes_once_and_survives_dbt_toggle(tmp_path, parquet_source):
    home = project(tmp_path)
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(128, 42)) as pilot:
        run = app.query_one("#run-query", Button)
        arrow = app.query_one("#run-arrow", Button)
        assert not arrow.is_on_screen
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
        app.editor.load_text("select 42 as answer")
        await settle(app, pilot)
        assert await pilot.click(arrow)
        menu = app.screen.query_one("#run-action-list", OptionList)
        assert menu.get_option("sql") and "explain" not in {opt.id for opt in menu.options}
        assert menu.highlighted == menu.get_option_index("sql") and not app.session.history
        await pilot.press("enter")
        await settle(app, pilot)
        assert app._main_outcome.rows == [[42]] and len(app.session.history) == 1
        await choose_run_mode(app, pilot, "dbt-selection")
        assert app.runs_panel.query_one("#dbt-run-options").is_on_screen
        await pilot.press("escape", "escape")
        assert app.set_dbt_enabled(False)
        await settle(app, pilot)
        assert not arrow.is_on_screen and not run.disabled
        app.editor.load_text("select 43 as answer")
        assert await pilot.click(run)
        await settle(app, pilot)
        assert app._main_outcome.rows == [[43]] and len(app.session.history) == 2
        assert not app.runs.records


@async_test
async def test_run_arrow_launches_once_repeats_scope_and_resets_on_page_change(sqlite_project, dispatches):
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(132, 44)) as pilot:
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await settle(app, pilot)
        run, arrow = (app.query_one(key, Button) for key in ("#run-query", "#run-arrow"))
        assert run.region.right == arrow.region.x and run.region.y == arrow.region.y
        assert str(run.label) == "Preview model"
        assert await pilot.click(arrow)
        menu = app.screen.query_one("#run-action-list", OptionList)
        assert not dispatches and not app.runs.records
        assert menu.highlighted_option.id == "dbt-preview"
        assert {item.id for item in menu.options if item.id} == {
            "dbt-compile", "dbt-preview", "dbt-selection", "dbt-run", "dbt-build", "dbt-test",
            "model-scopes", "project-operations",
        }
        menu.highlighted = menu.get_option_index("project-operations")
        await pilot.press("enter")
        assert {item.id for item in menu.options if item.id} == {
            "back", "dbt-seed", "dbt-snapshot", "dbt-source-freshness", "dbt-run-operation",
            "dbt-compile-project", "dbt-debug",
        }
        await pilot.press("escape")
        assert "dbt-preview-cte" not in {item.id for item in menu.options}
        menu.highlighted = menu.get_option_index("model-scopes")
        await pilot.press("enter")
        assert {item.id for item in menu.options if item.id} == {
            "back", "dbt-run-with-deps", "dbt-run-with-descendants", "dbt-run-with-both",
            "dbt-run-full-refresh", "dbt-build-full-refresh",
        }
        assert not dispatches
        menu.highlighted = menu.get_option_index("dbt-run-with-deps")
        await pilot.press("enter")
        await settle(app, pilot)
        assert [plan.model_scope for plan in dispatches] == ["run-with-deps"]
        assert str(run.label) == "Run + ancestors" and "ancestors" in str(run.tooltip)
        assert await pilot.click(run)
        await settle(app, pilot)
        assert [plan.model_scope for plan in dispatches] == ["run-with-deps"] * 2
        app.editor.focus()
        await pilot.press("alt+r")
        menu = app.screen.query_one("#run-action-list", OptionList)
        assert menu.highlighted == menu.get_option_index("dbt-run-with-deps")
        await pilot.press("enter")  # Reselecting the same command is an invocation too.
        await settle(app, pilot)
        assert [plan.model_scope for plan in dispatches] == ["run-with-deps"] * 3
        run.focus()
        await pilot.press("down", "end", "escape", "escape")
        assert str(run.label) == "Run + ancestors" and len(dispatches) == 3
        assert await pilot.click("#tab-new")
        assert str(run.label) == "dbt resources…"
        app.editor.load_text("select 1")
        await pilot.pause()
        assert str(run.label) == "RUN SQL" and len(dispatches) == 3
        assert await pilot.click(arrow)
        menu = app.screen.query_one("#run-action-list", OptionList)
        assert "dbt-preview-cte" not in {option.id for option in menu.options}
        await pilot.click(offset=(0, 0))
        assert app.screen is app.screen_stack[0] and len(dispatches) == 3


@pytest.mark.parametrize("command", ["run", "build"])
@async_test
async def test_run_full_refresh_requires_review_on_selection_and_repeat(sqlite_project, dispatches, command):
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(120, 42)) as pilot:
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await settle(app, pilot)
        await choose_run_mode(app, pilot, f"dbt-{command}-full-refresh")
        assert isinstance(app.screen, DbtFullRefreshConfirmScreen)
        await pilot.press("escape")
        assert await pilot.click("#run-query")
        assert isinstance(app.screen, DbtFullRefreshConfirmScreen)
        await pilot.press("escape")
        assert not dispatches and not app.runs.records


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
        labels = [str(option.prompt) for option in listing.options if not option.id]
        assert "Document" in labels and "Workspace" in labels
        assert not listing.highlighted_option.disabled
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


@async_test
async def test_search_nested_runner_and_actions_preserves_caret_and_honors_remaps(sqlite_project, dispatches):
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(120, 44), tooltips=True) as pilot:
        app.open_dbt_file(str(sqlite_project), "models/orders.sql")
        await settle(app, pilot)
        draft, caret = app.editor.text, app.editor.cursor_location
        await pilot.press("alt+r", *"fresh")
        menu = app.screen.query_one("#run-action-list", OptionList)
        assert {opt.id for opt in menu.options if opt.id} == {"dbt-run-full-refresh", "dbt-build-full-refresh", "dbt-source-freshness"}
        await pilot.press("escape")
        app.editor.focus()
        await pilot.press("f10", *"uses")
        references = app.screen.query_one(OptionList).highlighted_option
        assert references.id == "dbt-references" and "Shift+F12" in str(references.prompt)
        await pilot.press("escape")
        assert not dispatches and app.editor.text == draft and app.editor.cursor_location == caret
        await choose_run_mode(app, pilot, "dbt-build")
        await settle(app, pilot)
        button = app.query_one("#run-query", Button)
        assert str(button.tooltip).splitlines()[:2] == ["Run dbt command: Build model and tests", "Ctrl+Shift+Enter"]
        app.TOOLTIP_DELAY = 0.01
        await pilot.hover("#workspace-brand")
        await pilot.hover(button)
        await pilot.pause(0.1)
        tooltip = app.screen.query_one(Tooltip)
        assert tooltip.display
        assert [tooltip.render_line(i).text.strip() for i in range(2)] == str(button.tooltip).splitlines()[:2]
        assert app.query_one("#run-sql", Button).render_line(0).text.strip() == "RUN SQL"
        button.focus()
        await pilot.pause()
        hint = app.query_one("#run-key-hint")
        assert [hint.render_line(i).text.strip() for i in range(2)] == str(button.tooltip).splitlines()[:2]
        assert app.update_settings(keybindings={"editor_run_or_chat": "ctrl+g", "editor_run_selected": "f11"})
        await pilot.pause()
        assert "F11" in hint.render_line(1).text
        assert "Ctrl+G" in str(app.query_one("#run-sql").tooltip) and "F11" in str(button.tooltip)
        assert len(dispatches) == 1


@async_test
async def test_run_context_tooltip_and_pointer_execute_only_the_caret_statement(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    app.TOOLTIP_DELAY = 0.01
    async with app.run_test(size=(120, 36), tooltips=True) as pilot:
        app.editor.load_text("SELECT 1;")
        await pilot.pause()
        run = app.query_one("#run-query", Button)
        await pilot.hover(run)
        await pilot.pause(0.1)
        tip = str(app.screen.query_one(Tooltip).content)
        assert "SELECT statement\nCtrl+Enter" in tip
        run.focus()
        await pilot.pause()
        hint = app.query_one("#run-key-hint")
        assert [hint.render_line(i).text.strip() for i in range(2)] == [
            "Runs the SQL as a SELECT statement", "Ctrl+Enter"]
        app.editor.focus()
        assert not app.query_one("#run-statement").display
        app.editor.load_text("create table unwanted (n integer);\n\nselect ';' as answer;")
        app.editor.move_cursor((1, 0))
        await pilot.pause()
        assert not app.query_one("#run-statement").display and "including any writes" in str(run.tooltip)
        app.editor.move_cursor((2, 2))
        await pilot.pause()
        assert await pilot.click("#run-statement")
        await app.workers.wait_for_complete()
        assert app._main_outcome.rows == [[";"]] and "unwanted" not in parquet_source.datasets


@async_test
async def test_datapug_brand_menu_accesses_sidebars_and_settings(sqlite_project):
    from datapug.tui.query_toolbar import QueryActions
    from datapug.tui.settings import SettingsScreen

    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(130, 38)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        brand = app.query_one("#workspace-brand", Button)
        explorer = app.query_one("#explorer-slot")
        assistant = app.query_one("#assistant-slot")
        assert brand.is_on_screen and explorer.is_on_screen and not assistant.is_on_screen

        async def choose_brand_item(option_id: str, *, via: str = "click") -> None:
            if via == "click":
                assert await pilot.click("#workspace-brand")
            elif via == "mark":
                assert await pilot.click("#brand-mark")
            else:
                await pilot.press("alt+m")
            await pilot.pause()
            assert isinstance(app.screen, QueryActions)
            menu = app.screen.query_one("#query-action-list", OptionList)
            assert str(menu.border_title) == "DataPug"
            idx = menu.get_option_index(option_id)
            menu.highlighted = idx
            await pilot.press("enter")
            await pilot.pause()

        # 1. Hide and reopen Left sidebar (Explorer).
        await choose_brand_item("left-hide")
        assert not explorer.is_on_screen
        await choose_brand_item("left-open")
        assert explorer.is_on_screen and explorer.has_focus_within

        # 2. Open Right sidebar (AI Chat), switch to Runs, then hide Right sidebar.
        await choose_brand_item("right-ai")
        assert assistant.is_on_screen and app.ai_panel.is_on_screen
        await choose_brand_item("right-runs")
        assert assistant.is_on_screen and app._sidebar.view == "runs"
        await choose_brand_item("right-hide")
        assert not assistant.is_on_screen

        # 3. Open Settings via clicking >_ brand mark.
        await choose_brand_item("settings", via="mark")
        assert isinstance(app.screen, SettingsScreen)
        await pilot.press("escape")
        await pilot.pause()

        # 4. Keyboard Alt+M opens the menu even in narrow layout and Esc returns focus to editor.
        app.editor.focus()
        await pilot.resize_terminal(56, 26)
        await pilot.pause()
        assert not brand.is_on_screen
        await pilot.press("alt+m")
        await pilot.pause()
        assert isinstance(app.screen, QueryActions)
        await pilot.press("escape")
        await pilot.pause()
        assert app.editor.has_focus

