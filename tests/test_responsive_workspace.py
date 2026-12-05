"""Viewport transitions must preserve drafts, result selections and saved dimensions."""
import json
from dataclasses import replace

from textual.widgets import TabbedContent, TextArea
from textual.widgets.text_area import Selection

from datapug.tui.app import DataPugApp, _CompiledDbt, _DbtReport
from datapug.tui.results import ResultsTable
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
        assert bench.region.width == 80 and not explorer.display and not output.display
        sql = "select upper('visible_value') as rendered_header"
        editor.load_text(sql + ";\nselect 2")
        editor.selection = selection = Selection((0, len(sql)), (0, 0))
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        rendered = app.export_screenshot(simplify=True)
        assert "VISIBLE_VALUE" in rendered and "rendered_header" in rendered
        assert output.region.width == 80 and table.has_focus and not app.query_one("#editor-slot").display
        await pilot.press("alt+1")
        assert explorer.display and not bench.display and app.query_one("#native-destination").is_on_screen
        await pilot.press("escape")
        assert table.has_focus and not explorer.display
        await pilot.press("alt+2")
        assert editor.has_focus and editor.selection == selection and not output.display
        assert editor.text == sql + ";\nselect 2"
        assert preferences == (session.pane_visibility, session.pane_sizes)


@async_test
async def test_resize_keeps_result_cursor_and_restores_explicit_geometry(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    sizes = {"explorer": 28, "editor": 16, "ai": 45}
    session.update_settings(pane_sizes=sizes)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 36)) as pilot:
        editor, table = app.editor, app.query_one("#results-table", ResultsTable)
        editor.load_text("select i from range(3) t(i) order by i")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        table.focus()
        await pilot.press("down")
        assert table.cursor_row == 1
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert not app.query_one("#editor-slot").display and table.has_focus
        await pilot.press("alt+2", "alt+2")
        assert table.cursor_row == 1 and table.has_focus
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
async def test_read_only_report_dock_is_scoped_to_project(tmp_path):
    run, result, _, _ = report(tmp_path)
    session = Session(dbt_root=run.root, data_dir=tmp_path / "workspace")
    session.save_workspace(protected_dbt_outputs={run.target.protection_key: True})
    app = DataPugApp(session)
    async with app.run_test(size=(120, 36)) as pilot:
        app._last_dbt_run = _DbtReport(app._workspace_key, run, result, None)
        app.workspace_layout.show_report()
        await pilot.pause()
        tabs = app.query_one("#result-tabs", TabbedContent)
        view = app.query_one("#dbt-report-text", TextArea)
        assert tabs.active == "tab-dbt-report" and app.editor.is_on_screen and view.is_on_screen
        assert view.read_only and "model.demo.orders" in view.text and "Exit 1" in view.text
        await app.workers.wait_for_complete()
        view.focus()
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        native, dbt = app.query_one("#native-destination"), app.query_one("#dbt-destination")
        assert native.is_on_screen and dbt.is_on_screen and view.is_on_screen
        assert "project-only workspace" in str(native.content)
        assert "PROTECTED BLOCKED" in str(dbt.content) and "demo / dev" in str(dbt.content)
        assert not app.session.history
        assert app.set_dbt_enabled(False)
        await pilot.pause()
        assert not app.workspace_layout.report_available
        assert not tabs.get_tab("tab-dbt-report").display and not view.text


@async_test
async def test_transaction_indicator_survives_maximized_results(parquet_source, tmp_path):
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path))
    async with app.run_test(size=(80, 24)) as pilot:
        native = app.query_one("#native-destination")
        for statement, expected in (("begin", "TX open"), ("rollback", "TX idle")):
            app.editor.load_text(statement)
            await pilot.press("ctrl+shift+f5")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app._main_outcome.ok and native.is_on_screen
            assert expected in str(native.content)
            await pilot.press("alt+2")
            assert app.editor.has_focus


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
        assert compiled.is_on_screen and app.editor.region.right <= compiled.region.x
        assert compiled.max_scroll_x == 0 and explorer.region.width < initial_width
        assert not app.query_one("#assistant-slot").display
        app._close_dbt_compile_view()
        await pilot.pause()
        assert not app.query_one("#dbt-compiled-pane").display
        assert app.editor.selection == selection and explorer.region.width == initial_width


@async_test
async def test_medium_explorer_tabs_fit_and_user_narrowed_tabs_scroll(tmp_path):
    session = Session(data_dir=tmp_path / "workspace")
    app = DataPugApp(session)
    async with app.run_test(size=(104, 36)) as pilot:
        assert app.set_dbt_enabled(True)
        await pilot.pause()
        explorer, tabs = app.query_one("#explorer-slot"), app.query_one("#explorer-tabs", TabbedContent)
        assert explorer.region.width == 26
        for name in ("dbt", "schema", "pages", "functions", "dbt"):
            tab = tabs.get_tab("tab-" + name)
            assert explorer.region.contains_region(tab.region)
            assert await pilot.click(tab)
            assert tabs.active == "tab-" + name
        assert await pilot.click("#dbt-home")
        assert app.screen.query_one("#dbt-project-dir").is_on_screen
        await pilot.press("escape")
        assert await pilot.click(tabs.get_tab("tab-schema"))
        handle = app.query_one("#explorer-splitter")
        handle.focus()
        await pilot.press("shift+left", "shift+left")
        assert explorer.region.width == 16
        assert await pilot.click(tabs.get_tab("tab-schema"))
        await pilot.press("right", "right", "right")
        await pilot.pause()
        assert tabs.active == "tab-dbt"
        dbt_tab = tabs.get_tab("tab-dbt")
        assert app.screen.get_widget_at(*dbt_tab.region.center)[0] is dbt_tab
        assert await pilot.click("#dbt-home")
        assert app.screen.query_one("#dbt-project-dir").is_on_screen
