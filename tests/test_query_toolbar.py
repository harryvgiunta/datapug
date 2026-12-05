"""Use the same mounted controls as mouse and keyboard users."""
from textual.widgets import Button, OptionList, Select

from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtModelScopeScreen
from datapug.tui.destinations import ProjectConnectionScreen
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_run_mode


@async_test
async def test_run_at_caret_does_not_execute_neighbouring_statements(tmp_path, parquet_source):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(116, 40)) as pilot:
        doc = "create table unintended (n integer);\n\nselect ';' as marker;\nselect 3"
        app.editor.load_text(doc)
        app.editor.focus()
        app.editor.move_cursor((2, 8))
        await pilot.press("ctrl+shift+enter")
        await app.workers.wait_for_complete()
        assert app._main_outcome.rows == [[";"]]
        assert [item.doc for item in session.history] == ["select ';' as marker"]
        assert "unintended" not in parquet_source.datasets and app.editor.text == doc
        app.editor.move_cursor((1, 0))
        await pilot.press("ctrl+shift+enter")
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
        row = app.query_one("#query-toolbar").region
        controls = [app.query_one("#" + key).region for key in
                    ("run-query", "run-mode", "query-actions", "dbt-view-controls", "open-find", "format-query")]
        assert row.height == 1 and app.query_one("#page-pin-bar").region.y == row.bottom
        assert all(r.y == row.y and r.height == 1 and row.x <= r.x < r.right <= row.right for r in controls)
        assert all(left.right <= right.x for left, right in zip(controls, controls[1:]))
        assert str(app.query_one("#query-actions", Button).label) == "Actions…"

        await choose_run_mode(app, pilot, "dbt-compile")
        await choose_run_mode(app, pilot, "dbt-run")
        assert app.screen is workspace_screen and not app.session.history and not (home / "target").exists()
        app.editor.focus()
        await pilot.press("ctrl+enter")
        assert isinstance(app.screen, ProjectConnectionScreen)  # Always native Run, never materialize.
        await pilot.press("escape")
        assert await pilot.click("#run-query")
        assert isinstance(app.screen, DbtModelScopeScreen)
        await pilot.press("escape")
        await pilot.press("ctrl+n")
        assert app.query_one("#run-mode", Select).value == "sql"
        assert app.screen is workspace_screen and not app.session.history and not (home / "target").exists()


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
        # Keep the editor marker to the right of the popup, and the result below it.
        app.editor.load_text("select upper('pagilaresult');\n--" + " " * 55 + "VisibleDraft")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app._main_outcome.rows == [["PAGILARESULT"]]
        assert await pilot.click("#query-actions")
        rendered = app.export_screenshot(simplify=True)
        assert "Fold/Expand" in rendered
        assert "VisibleDraft" in rendered and "PAGILARESULT" in rendered
