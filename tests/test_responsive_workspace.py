"""Viewport transitions must preserve drafts, result selections and saved dimensions."""
import json
from dataclasses import replace

from textual.widgets import TabbedContent, TextArea
from textual.widgets.text_area import Selection

from datapug_dbt.run_history import RunHistory, RunRecord
from datapug.tui.app import DataPugApp, _CompiledDbt
from datapug.tui.results import ExportModal, ResultsTable
from datapug.tui.session import Session
from tests.test_dbt_investigation import report
from tests.test_native_tui import async_test


@async_test
async def test_compact_run_renders_header_and_value_then_restores_selection(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(80, 24)) as pilot:
        bench = app.query_one("#work-bench")
        editor, table = app.editor, app.query_one("#results-table", ResultsTable)
        explorer, output = app.query_one("#explorer-slot"), app.query_one("#output-slot")
        preferences = (dict(session.pane_visibility), dict(session.pane_sizes))
        assert bench.region.width == 80 and not explorer.display
        status = app.query_one("#results-status")
        assert editor.has_focus and editor.region.bottom <= output.region.y
        assert app.screen.get_widget_at(*status.region.center)[0] is status
        sql = "select upper('visible_value') as rendered_header"
        editor.load_text(sql + ";\nselect 2")
        editor.selection = selection = Selection((0, len(sql)), (0, 0))
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        rendered = app.export_screenshot(simplify=True)
        assert "VISIBLE_VALUE" in rendered and "rendered_header" in rendered
        assert output.region.width == 80 and table.has_focus and not app.query_one("#editor-slot").display
        assert not app.query_one("#run-query").is_on_screen
        await pilot.press("alt+1")
        assert explorer.display and not bench.display and app.query_one("#native-destination").is_on_screen
        assert not app.query_one("#run-query").is_on_screen
        await pilot.press("escape")
        assert table.has_focus and not explorer.display
        await pilot.press("alt+2")
        assert editor.has_focus and editor.selection == selection and table.is_on_screen
        toolbar = app.query_one("#query-toolbar").region
        assert toolbar.contains_region(app.query_one("#run-query").region) and toolbar.bottom <= editor.region.y
        assert editor.text == sql + ";\nselect 2"
        assert preferences == (session.pane_visibility, session.pane_sizes)
        assert await pilot.click("#output-close")
        assert editor.has_focus and not output.display

    restored = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path))
    async with restored.run_test(size=(80, 24)):
        assert restored.editor.is_on_screen and not restored.query_one("#output-slot").display


@async_test
async def test_resize_keeps_result_cursor_and_restores_explicit_geometry(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    sizes = {"explorer": 28, "editor": 16, "ai": 45}
    session.update_settings(pane_sizes=sizes)
    app = DataPugApp(session)
    async with app.run_test(size=(132, 36)) as pilot:
        editor, table = app.editor, app.query_one("#results-table", ResultsTable)
        editor.load_text("select i, i+1 as j from range(3) t(i) order by i")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        table.focus()
        await pilot.press("shift+down", "shift+right")
        assert table.selection_size == (2, 2)
        assert await pilot.click("#results-export")
        assert isinstance(app.screen, ExportModal)
        await pilot.press("escape")
        table.focus()
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert not app.query_one("#editor-slot").display and table.has_focus
        await pilot.press("alt+2")
        focus = app.query_one("#compact-focus")
        assert app.screen.region.contains_region(focus.region) and await pilot.click(focus)
        assert not app.query_one("#output-slot").display
        assert "3 rows" in app.query_one("#compact-surface").render_line(0).text
        await pilot.press("alt+2")
        assert table.selection_size == (2, 2) and table.has_focus
        await pilot.resize_terminal(120, 36)
        await pilot.pause()
        assert app.query_one("#explorer-slot").region.width == sizes["explorer"]
        assert app.query_one("#editor-slot").region.height == sizes["editor"]
        assert session.pane_sizes == sizes and table.cursor_row == 1
        await pilot.resize_terminal(160, 50)
        await pilot.pause()
        assert not app.query_one("#assistant-slot").display
        assert editor.is_on_screen and table.is_on_screen


@async_test
async def test_query_results_stay_below_editor_across_wide_resizes(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    session.update_settings(pane_sizes={"explorer": 37, "editor": 15})
    app = DataPugApp(session)
    async with app.run_test(size=(150, 40)) as pilot:
        app.editor.load_text("select i from range(3) t(i) order by i")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        bench, editor = app.query_one("#work-bench"), app.query_one("#editor-slot")
        output, handle = app.query_one("#output-slot"), app.query_one("#editor-splitter")
        table = app.query_one("#results-table", ResultsTable)

        def assert_stacked(width, height):
            assert editor.is_on_screen and table.is_on_screen
            assert editor.region.x == output.region.x == bench.region.x
            assert editor.region.width == output.region.width == width
            context = app.query_one("#editor-context").region
            assert editor.region.bottom == context.y and context.bottom == handle.region.y
            assert handle.region.bottom == output.region.y
            assert editor.region.height == session.pane_sizes["editor"] == height

        assert_stacked(112, 15)
        table.focus()
        await pilot.press("shift+down")
        assert table.cursor_row == 1

        # Shrinking the workbench by one column crosses the former layout threshold.

        explorer_handle = app.query_one("#explorer-splitter")
        explorer_handle.focus()
        await pilot.press("right")
        assert_stacked(111, 15)
        await pilot.resize_terminal(200, 40)
        await pilot.pause()
        assert_stacked(161, 15)

        handle.focus()
        await pilot.press("shift+up")
        assert_stacked(161, 10)
        x, y = handle.region.x + 2, handle.region.y
        await pilot.mouse_down(offset=(x, y))
        await pilot.mouse_up(offset=(x, y + 2))
        assert_stacked(161, 12)
        assert table.cursor_row == 1
        assert await pilot.click("#results-export")
        assert isinstance(app.screen, ExportModal) and app.screen.snapshot.rows == ((0,), (1,), (2,))
        assert tuple(app.screen.snapshot.selected) == (0, 1)
        await pilot.press("escape")
        app.action_query_to_fn()
        await pilot.pause()
        assert app.function_mode and editor.region.bottom <= output.region.y


@async_test
async def test_runs_sidebar_is_scoped_and_returns_to_compact_editor(tmp_path):
    run, _, _, _ = report(tmp_path)
    data = tmp_path / "workspace"
    session = Session(dbt_root=run.root, data_dir=data)
    session.save_workspace(protected_dbt_outputs={run.target.protection_key: True})
    record = RunRecord("run-1", session.source_key(), session.dbt_project_dir, "Build & test", "dev", 1.0,
                       status="failed", finished=2.0, exit_code=1)
    RunHistory(session.storage_path.parent).save(record)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 36)) as pilot:
        tabs = app.query_one("#result-tabs", TabbedContent)
        active = tabs.active
        preferences = dict(session.pane_visibility)
        await pilot.press("alt+3")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.runs.available and app.runs_panel.is_on_screen
        sidebar = app.query_one("#show-sidebar")
        assert not sidebar.is_on_screen
        assert app.runs.records[0].id == record.id
        assert tabs.active == active and tabs.region.right <= app.runs_panel.region.x
        assert app.editor.is_on_screen and app.editor.region.bottom <= tabs.region.y
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert app.query_one("#assistant-slot").region.width == 80 and not app.editor.is_on_screen
        native, dbt = app.query_one("#native-destination"), app.query_one("#compact-dbt-target")
        assert native.is_on_screen and dbt.is_on_screen and app.runs_panel.is_on_screen
        assert str(native.content) == "Native SQL · Offline" and "project-only workspace" in str(native.tooltip)
        assert "PROTECTED BLOCKED" in str(dbt.content) and "demo / dev" in str(dbt.content)
        assert await pilot.click("#show-explorer")
        assert not app.runs_panel.is_on_screen and sidebar.is_on_screen
        assert await pilot.click(sidebar)
        assert app.runs_panel.is_on_screen and not sidebar.is_on_screen
        assert await pilot.click("#assistant-close")
        await pilot.pause()
        assert app.editor.is_on_screen and app.editor.has_focus and not app.runs_panel.is_on_screen
        assert await pilot.click(sidebar)
        assert app.runs_panel.is_on_screen and not sidebar.is_on_screen
        assert await pilot.click("#assistant-close")
        assert not app.ai_chats.chats and not session.load_chats() and not session.history
        assert session.pane_visibility == preferences
        assert app.set_dbt_enabled(False)
        await pilot.press("alt+3")
        assert app.runs_panel.is_on_screen and not app.runs.available and not app.runs.records


@async_test
async def test_transaction_indicator_survives_maximized_results(parquet_source, tmp_path):
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path))
    async with app.run_test(size=(80, 24)) as pilot:
        native = app.query_one("#native-destination")
        for statement, expected in (("begin", "TX open"), ("rollback", None)):
            app.editor.load_text(statement)
            await pilot.press("ctrl+shift+f5")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app._main_outcome.ok and native.is_on_screen
            if expected:
                assert expected in str(native.content)
            else:
                assert "TX idle" not in str(native.content) and "TX idle" in str(native.tooltip)
            await pilot.press("alt+2")
            assert app.editor.has_focus
        assert await pilot.click("#compact-focus")
        assert app.editor.is_on_screen and not app.query_one("#output-slot").is_on_screen
        assert await pilot.click("#compact-surface")
        assert app.query_one("#results-table").is_on_screen and not app.editor.is_on_screen
        await pilot.press("alt+2")
        assert app.editor.has_focus and not app.query_one("#output-slot").is_on_screen
        assert await pilot.click("#compact-focus")
        assert app.editor.is_on_screen and app.query_one("#output-slot").is_on_screen


@async_test
async def test_wide_compare_restores_authored_view_and_explorer_width(tmp_path):
    run, result, _, settings = report(tmp_path)
    manifest = json.loads((run.artifact_dir / "manifest.json").read_bytes())
    compiled_sql = manifest["nodes"]["model.demo.orders"]["compiled_code"]
    app = DataPugApp(Session(dbt_root=run.root, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(160, 50)) as pilot:
        app.open_dbt_file(str(run.root), run.model_path)
        await app.workers.wait_for_complete()
        await pilot.pause()
        explorer = app.query_one("#explorer-slot")
        initial_width = explorer.region.width
        selection = Selection((0, 4), (0, 0))
        app.editor.selection = selection
        app._set_compiled_dbt(_CompiledDbt(app._workspace_key, run.model_path, run.source_revision,
                                           settings, app.session.dbt_runtime_path, run,
                                           replace(result, compiled_sql=compiled_sql)))
        await pilot.pause()
        compiled = app.query_one("#dbt-compiled-sql", TextArea)
        assert app.query_one("#editor-slot").region.bottom <= app.query_one("#output-slot").region.y
        assert compiled.is_on_screen and app.editor.region.right <= compiled.region.x
        toolbar = app.query_one("#query-toolbar").region
        assert explorer.region.right <= toolbar.x == app.editor.region.x and toolbar.bottom <= app.editor.region.y
        assert compiled.max_scroll_x == 0 and explorer.region.width < initial_width
        assert not app.query_one("#assistant-slot").display
        app._close_dbt_compile_view()
        await pilot.pause()
        assert not app.query_one("#dbt-compiled-pane").display
        assert app.query_one("#query-toolbar").region.x == app.editor.region.x > toolbar.x
        assert app.editor.selection == selection and explorer.region.width == initial_width


@async_test
async def test_medium_explorer_tabs_fit_and_user_narrowed_tabs_scroll(tmp_path):
    session = Session(data_dir=tmp_path / "workspace")
    app = DataPugApp(session)
    async with app.run_test(size=(104, 36)) as pilot:
        assert app.set_dbt_enabled(True)
        await pilot.pause()
        explorer, tabs = app.query_one("#explorer-slot"), app.query_one("#explorer-tabs", TabbedContent)
        close = app.query_one("#explorer-close")
        assert explorer.region.width < session.pane_sizes["explorer"]
        for name in ("dbt", "schema", "pages", "functions", "dbt"):
            tab = tabs.get_tab("tab-" + name)
            assert explorer.region.contains_region(tab.region)
            assert tab.region.right <= close.region.x
            assert await pilot.click(tab)
            assert tabs.active == "tab-" + name
        assert await pilot.click("#dbt-home")
        await pilot.pause()
        assert app.screen.query_one("#dbt-project-dir").is_on_screen
        await pilot.press("escape")
        assert await pilot.click(tabs.get_tab("tab-schema"))
        handle = app.query_one("#explorer-splitter")
        handle.focus()
        await pilot.press("shift+left", "shift+left", "shift+left")
        assert explorer.region.width == 16
        assert await pilot.click(tabs.get_tab("tab-schema"))
        await pilot.press("right", "right", "right")
        await pilot.pause()
        assert tabs.active == "tab-dbt"
        dbt_tab = tabs.get_tab("tab-dbt")
        assert app.screen.get_widget_at(*dbt_tab.region.center)[0] is dbt_tab
        assert await pilot.click("#dbt-home")
        await pilot.pause()
        assert app.screen.query_one("#dbt-project-dir").is_on_screen
