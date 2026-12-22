"""End-to-end tests for alias jump/highlighting, uniform aligned tabs, close-all-tabs, model tests viewer, and dbt Runs."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest
from textual.widgets import Button, Input, OptionList, Select, Static, TabbedContent, TextArea, Tree

from datapug_dbt import dbt_run
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_model_tests import collect_model_tests, format_test_detail
from datapug_dbt.run_history import RunNode, RunRecord
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_model_tests import ModelTestsScreen
from datapug.tui.query_editor import RelationHover
from datapug.tui.session import Session
from tests.test_alias_navigation_tui import cell
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_investigation import TEST_ID, click_run_node, open_report, report
from tests.test_dbt_run import _artifacts, _event
from tests.test_dbt_workspace import open_home
from tests.test_native_tui import async_test
from tests.toolbar_support import action_available, assert_empty_editor, choose_action


# ---------------------------------------------------------------------------
# Features 1 & 2: CTRL+Click alias -> definition & highlighting alias -> origin
# ---------------------------------------------------------------------------

def test_ctrl_click_alias_jumps_to_definition_and_highlight_shows_origin(tmp_path, d1_source):
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / "workspace"))
    sql = (
        "WITH grouped AS (\n"
        "  SELECT id AS gid FROM records\n"
        ")\n"
        "SELECT\n"
        "  r.id,\n"
        "  g.gid,\n"
        "  ext.code,\n"
        "  r.id + 1 AS score\n"
        "FROM records AS r\n"
        "JOIN grouped AS g ON g.gid = r.id\n"
        "JOIN absent_table AS ext ON ext.id = r.id\n"
        "ORDER BY score"
    )

    async def scenario():
        async with app.run_test(size=(150, 50)) as pilot:
            await pilot.pause()
            editor = app.editor
            popup = editor.parent.query_one(RelationHover)
            origin_badge = app.query_one("#alias-origin", Static)
            editor.load_text(sql)
            editor.focus()
            await feedback_ready(app, pilot)

            # 1. Highlighting an alias tells you where it's from in RelationHover AND #alias-origin.
            r_use = sql.index("r.id")
            r_decl = sql.rindex("AS r") + len("AS ")
            editor.move_cursor(editor.document.get_location_from_index(r_use))
            await pilot.press("shift+right")
            await pilot.pause()
            assert editor.selected_text == "r"
            assert popup.display and popup.insight is not None and popup.insight.alias == "r"
            assert "records" in str(popup._title.content)
            assert "From (line 9)" in popup._body.content.plain
            assert "records AS r" in popup._body.content.plain
            assert "Ctrl+click to jump to alias definition" in popup._body.content.plain
            assert origin_badge.display and "records" in str(origin_badge.content) and "Ln 9" in str(origin_badge.content)
            # Matching alias spans (usage + declaration) are highlighted in the editor.
            assert len(editor._highlighted_alias_spans) >= 2

            # Selecting `r.` (with trailing dot) still resolves alias `r`.
            editor.move_cursor(editor.document.get_location_from_index(r_use))
            await pilot.press("shift+right", "shift+right")
            await pilot.pause()
            assert editor.selected_text == "r."
            assert popup.display and popup.insight is not None and popup.insight.alias == "r"

            # 2. Ctrl+Click on catalog table alias usage `r` jumps to `AS r` in the query (staying in editor).
            await pilot.click(editor, offset=cell(editor, r_use), control=True)
            await pilot.pause()
            assert editor.has_focus
            assert editor.cursor_location == editor.document.get_location_from_index(r_decl)
            assert "Jumped to alias r definition" in str(app.query_one("#status", Static).content)

            # Ctrl+Click AGAIN while on the declaration `AS r` reveals the table in Schema Explorer.
            await pilot.click(editor, offset=cell(editor, r_decl), control=True)
            await pilot.pause()
            tree = app.query_one("#schema-tree", Tree)
            assert app.query_one("#explorer-tabs", TabbedContent).active == "tab-schema"
            assert tree.cursor_node is not None and tree.cursor_node.data["kind"] == "dataset"
            editor.focus()

            # 3. Ctrl+Click on unresolved/offline table alias `ext` jumps to `AS ext`.
            ext_use = sql.index("ext.code")
            ext_decl = sql.rindex("AS ext") + len("AS ")
            await pilot.click(editor, offset=cell(editor, ext_use), control=True)
            await pilot.pause()
            assert editor.has_focus
            assert editor.cursor_location == editor.document.get_location_from_index(ext_decl)

            # Highlighting unresolved alias `ext` still tells you where it's from.
            editor.move_cursor(editor.document.get_location_from_index(ext_use))
            await pilot.press(*(["shift+right"] * 3))
            await pilot.pause()
            assert popup.display and "absent_table" in str(popup._title.content)
            assert "From (line 11)" in popup._body.content.plain
            assert origin_badge.display and "absent_table" in str(origin_badge.content) and "Ln 11" in str(origin_badge.content)

            # 4. Ctrl+Click on CTE alias usage `g` jumps to `JOIN grouped AS g`; second Ctrl+Click jumps to CTE body.
            g_use = sql.index("g.gid")
            g_decl = sql.rindex("AS g") + len("AS ")
            await pilot.click(editor, offset=cell(editor, g_use), control=True)
            await pilot.pause()
            assert editor.cursor_location == editor.document.get_location_from_index(g_decl)
            await pilot.click(editor, offset=cell(editor, g_decl), control=True)
            await pilot.pause()
            assert editor.cursor_location == (0, sql.index("grouped"))

            # 5. Ctrl+Click on output column alias `score` in ORDER BY jumps to `AS score`.
            score_use = sql.rindex("score")
            score_decl = sql.index("AS score") + len("AS ")
            await pilot.click(editor, offset=cell(editor, score_use), control=True)
            await pilot.pause()
            assert editor.cursor_location == editor.document.get_location_from_index(score_decl)

            # 6. DML alias jump (UPDATE ... AS u ... WHERE u.id = 1).
            dml = "UPDATE records AS u\nSET id = 2\nWHERE u.id = 1"
            editor.load_text(dml)
            app.palette.close()
            await feedback_ready(app, pilot)
            app.palette.close()
            await pilot.pause()
            u_use = dml.index("u.id")
            u_decl = dml.index("AS u") + len("AS ")
            await pilot.click(editor, offset=cell(editor, u_use), control=True)
            await pilot.pause()
            assert editor.cursor_location == editor.document.get_location_from_index(u_decl)

            # Moving cursor onto non-alias hides #alias-origin.
            editor.move_cursor((0, 0))
            await pilot.pause()
            assert not origin_badge.display

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Features 3 & 4: Tabs aligned above query editor & fixed uniform tab sizes
# ---------------------------------------------------------------------------

@async_test
async def test_tabs_align_over_query_editor_and_have_uniform_fixed_width(tmp_path):
    root = project(tmp_path)
    short_path = "models/a.sql"
    long_path = "models/accounting/monthly_revenue_breakdown.sql"
    put(root, short_path, "select 1 as id\n")
    put(root, long_path, "select 2 as revenue\n")
    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(150, 44)) as pilot:
        app.open_dbt_file(str(root), short_path)
        app.open_dbt_file(str(root), long_path)
        await pilot.press("ctrl+n")
        app.editor.load_text("SELECT 1")
        await pilot.pause()
        await pilot.pause()

        pin_bar = app.query_one("#page-pin-bar")
        bench = app.query_one("#work-bench")
        explorer = app.query_one("#explorer-slot")
        assert explorer.is_on_screen

        # Feature 3: Tabs start directly over the query editor window, NOT above Schema Explorer.
        assert pin_bar.region.x == bench.region.x == app.editor.region.x
        assert pin_bar.region.x > explorer.region.x

        # Resizing Schema Explorer shifts tabs to stay aligned with the query editor.
        before_x = pin_bar.region.x
        app.query_one("#explorer-splitter").focus()
        await pilot.press("shift+right")
        await pilot.pause()
        assert bench.region.x > before_x
        assert pin_bar.region.x == bench.region.x

        # Closing Schema Explorer moves tabs back left over the now full-width query editor.
        assert await pilot.click("#explorer-close")
        await pilot.pause()
        assert not explorer.is_on_screen
        assert pin_bar.region.x < before_x

        # Reopening Schema Explorer moves tabs right again over the query editor.
        assert await pilot.click("#show-explorer")
        await pilot.pause()
        assert explorer.is_on_screen
        assert pin_bar.region.x == bench.region.x

        # Feature 4: Every tab has the exact same width and does not move when switching or typing.
        current = app.query_one("#active-page-tab")
        pins = list(app.query(".pinned-tab"))
        assert len(pins) == 2
        widths = {current.region.width, *(tab.region.width for tab in pins)}
        assert len(widths) == 1
        uniform_width = next(iter(widths))
        slot_xs = sorted([current.region.x, *(tab.region.x for tab in pins)])

        # Typing a much longer SQL query in the active tab must not change tab widths or positions.
        app.editor.load_text("SELECT a_very_long_column_name_that_used_to_grow_the_tab FROM some_table")
        await pilot.pause()
        assert current.region.width == uniform_width
        assert sorted([current.region.x, *(tab.region.x for tab in app.query(".pinned-tab"))]) == slot_xs

        # Clicking an inactive tab keeps all tab widths and x positions identical.
        first_btn = next(b for b in app.query(".pinned-page") if str(b.tooltip) == short_path)
        assert await pilot.click(first_btn)
        await pilot.pause()
        all_tabs = [current, *app.query(".pinned-tab")]
        assert all(tab.region.width == uniform_width for tab in all_tabs)
        assert sorted(tab.region.x for tab in all_tabs) == slot_xs


# ---------------------------------------------------------------------------
# Feature 8: "Close all tabs" action
# ---------------------------------------------------------------------------

@async_test
async def test_close_all_tabs_action_palette_shortcut_and_restart(tmp_path):
    root = project(tmp_path)
    put(root, "models/one.sql", "select 1 as id\n")
    put(root, "models/two.sql", "select 2 as id\n")
    home = tmp_path / "workspace"
    app = DataPugApp(Session(dbt_root=root, data_dir=home))
    async with app.run_test(size=(145, 46)) as pilot:
        app.open_dbt_file(str(root), "models/one.sql")
        app.open_dbt_file(str(root), "models/two.sql")
        await pilot.press("ctrl+n")
        app.editor.load_text("SELECT 'keep_draft'")
        await pilot.pause()
        pages_before = {p["id"] for p in app.session.workspace["pages"]}
        assert len(list(app.query(".pinned-page"))) == 2
        assert await action_available(app, pilot, "close-all-tabs")

        # Close all tabs via the Actions menu.
        await choose_action(app, pilot, "close-all-tabs")
        await pilot.pause()
        assert_empty_editor(app)
        assert not list(app.query(".pinned-page"))
        assert not app._open_pages
        assert {p["id"] for p in app.session.workspace["pages"]} == pages_before
        assert "All tabs closed" in str(app.query_one("#status", Static).content)

        # Reopen two tabs and close all via keyboard shortcut Alt+Shift+W.
        app.open_dbt_file(str(root), "models/one.sql")
        app.open_dbt_file(str(root), "models/two.sql")
        await pilot.pause()
        assert len(list(app.query(".pinned-page"))) == 1
        await pilot.press("alt+shift+w")
        await pilot.pause()
        assert_empty_editor(app)
        assert not list(app.query(".pinned-page"))

        # Reopen a tab + Lineage tab and close all via backslash command dispatch.
        app.open_dbt_file(str(root), "models/one.sql")
        app.action_lineage_graph()
        await pilot.pause()
        assert app.lineage.is_open
        app._dispatch_command("close-all-tabs")
        await pilot.pause()
        assert_empty_editor(app)
        assert not app.lineage.is_open and not app.query_one("#lineage-tab").is_on_screen

    # Restarting preserves the closed state and keeps every draft in Pages.
    restored = DataPugApp(Session(dbt_root=root, data_dir=home))
    async with restored.run_test(size=(145, 46)) as pilot:
        await pilot.pause()
        assert_empty_editor(restored)
        assert not list(restored.query(".pinned-page"))
        assert {p["id"] for p in restored.session.workspace["pages"]} == pages_before


# ---------------------------------------------------------------------------
# Feature 5: Clean Model Tests review UI under Actions
# ---------------------------------------------------------------------------

def test_collect_model_tests_enriches_generic_singular_and_unit_tests(tmp_path):
    root = project(tmp_path)
    put(root, "models/customers.sql", "select 1 as id\n")
    put(root, "models/orders.sql", "select 1 as order_id, 1 as customer_id, 'paid' as status, null as notes\n")
    put(root, "models/schema.yml", """version: 2
models:
  - name: orders
    data_tests:
      - dbt_utils.unique_combination_of_columns:
          arguments:
            combination_of_columns: [order_id, customer_id]
          config:
            severity: warn
    columns:
      - name: order_id
        data_tests:
          - not_null
          - unique
      - name: customer_id
        data_tests:
          - relationships:
              to: ref('customers')
              field: id
      - name: status
        data_tests:
          - accepted_values:
              values: ['pending', 'paid', 'refunded']
              config:
                where: "status is not null"
      - name: notes
unit_tests:
  - name: test_orders_basic
    description: Validates basic order projection
    model: orders
    given:
      - input: ref('customers')
        rows:
          - {id: 1}
          - {id: 2}
    expect:
      rows:
        - {order_id: 1, status: paid}
""")
    put(root, "tests/assert_orders_positive.sql", "select order_id from {{ ref('orders') }} where order_id <= 0\n")

    index = DbtIndex(DbtFiles(root), {})
    run_rec = RunRecord(
        "r1", "ws", str(root), "Test", "dev", 1700000000.0, status="failed", finished=1700000002.0, exit_code=1,
        nodes={
            "test.demo.not_null_orders_order_id.1234567890": RunNode(
                "test.demo.not_null_orders_order_id.1234567890", "pass", "", "models/schema.yml", 12,
            ),
            "test.demo.assert_orders_positive": RunNode(
                "test.demo.assert_orders_positive", "fail", "2 failures reported.", "tests/assert_orders_positive.sql", 0,
            ),
        },
    )
    inv = collect_model_tests(index, "models/orders.sql", runs=[run_rec])
    assert inv.model_name == "orders"
    assert len(inv.tests) == 7
    assert inv.untested_columns == ("notes",)

    by_cat = {cat: [t for t in inv.tests if t.category == cat] for cat in ("column", "model", "singular", "unit")}
    assert len(by_cat["column"]) == 4
    assert len(by_cat["model"]) == 1
    assert len(by_cat["singular"]) == 1
    assert len(by_cat["unit"]) == 1

    rel = next(t for t in by_cat["column"] if t.test_type == "relationships")
    assert "ref('customers').id" in rel.summary
    av = next(t for t in by_cat["column"] if t.test_type == "accepted_values")
    assert "'pending'" in av.summary and "where" in av.summary
    nn = next(t for t in by_cat["column"] if t.test_type == "not_null")
    assert nn.status == "pass"

    model_test = by_cat["model"][0]
    assert model_test.severity == "warn"
    assert "combination_of_columns" in model_test.summary

    singular = by_cat["singular"][0]
    assert singular.status == "fail"
    assert "where order_id <= 0" in singular.sql_preview

    unit = by_cat["unit"][0]
    assert unit.name == "test_orders_basic"
    assert any("2 rows" in inp for inp in unit.unit_inputs)
    assert "1 expected row" in unit.unit_expect

    formatted = format_test_detail(rel)
    assert "Column test on 'customer_id'" in formatted
    assert "ref('customers')" in formatted
    assert "models/schema.yml:" in formatted


@async_test
async def test_model_tests_viewer_accessible_under_actions_in_model_file(tmp_path):
    root = project(tmp_path)
    put(root, "models/orders.sql", "select 1 as id, 'paid' as status, 'note' as extra\n")
    put(root, "models/schema.yml", """version: 2
models:
  - name: orders
    columns:
      - name: id
        data_tests: [not_null, unique]
      - name: status
        data_tests:
          - accepted_values:
              values: ['paid', 'pending']
      - name: extra
""")
    put(root, "tests/check_orders.sql", "select * from {{ ref('orders') }} where id < 0\n")

    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(145, 48)) as pilot:
        await app.workers.wait_for_complete()
        # Non-model scratch query does not offer Model tests.
        app.action_new_query()
        await pilot.pause()
        assert not await action_available(app, pilot, "dbt-model-tests")

        # Model file offers "Model tests…" under Actions.
        app.open_dbt_file(str(root), "models/orders.sql")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert await action_available(app, pilot, "dbt-model-tests")

        await choose_action(app, pilot, "dbt-model-tests")
        await pilot.pause()
        assert isinstance(app.screen, ModelTestsScreen)
        screen = app.screen
        assert "3 column" in str(screen.query_one("#model-tests-title", Static).content)
        assert "1 singular" in str(screen.query_one("#model-tests-title", Static).content)
        assert "Untested: extra" in str(screen.query_one("#model-tests-coverage", Static).content)

        listing = screen.query_one("#model-tests-list", OptionList)
        assert listing.option_count == 4

        # Filter by search input -> narrows list and updates clean detail view.
        screen.query_one("#model-tests-search", Input).value = "accepted_values"
        await pilot.pause()
        assert listing.option_count == 1
        detail = screen.query_one("#model-tests-detail", TextArea).text
        assert "Column test on 'status'" in detail
        assert "'paid'" in detail and "pending" in detail

        # Filter by category -> Singular SQL shows SQL preview cleanly.
        screen.query_one("#model-tests-search", Input).value = ""
        screen.query_one("#model-tests-category", Select).value = "singular"
        await pilot.pause()
        assert listing.option_count == 1
        detail = screen.query_one("#model-tests-detail", TextArea).text
        assert "Singular SQL test" in detail and "where id < 0" in detail

        # Clicking "Open Source" jumps directly to the test file without running dbt/SQL.
        assert await pilot.click("#model-tests-open")
        await pilot.pause()
        assert app._dbt_file is not None and app._dbt_file["path"] == "tests/check_orders.sql"
        assert not app.session.history and not (root / "target").exists()


# ---------------------------------------------------------------------------
# Features 6 & 7: DBT Runs — Ctrl+Click failed test query & click problem error
# ---------------------------------------------------------------------------

@async_test
async def test_dbt_runs_click_problem_shows_error_and_ctrl_click_failed_test_opens_query(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "demo"})
    put(root, "profiles.yml", "demo: {target: dev, outputs: {dev: {type: postgres, schema: scratch}}}")
    put(root, "models/report.sql", "select missing_col from raw_orders\n")
    put(root, "models/schema.yml", "version: 2\nmodels:\n  - name: report\n    columns:\n      - name: id\n        data_tests: [not_null]\n")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))

    model_uid = "model.demo.report"
    test_uid = "test.demo.not_null_report_id.1234567890"
    test_sql = "select id\nfrom scratch.report\nwhere id is null"
    raw_model_err = 'Database Error in model report: column "missing_col" does not exist\nLINE 1: select missing_col from raw_orders'
    raw_test_err = "Got 14 results, configured to fail if != 0"

    async def execute(plan, args, events):
        _event(events, "MainReportVersion", "A001")
        _artifacts(
            plan,
            model_result={"status": "error", "message": raw_model_err, "execution_time": 0.12},
            extra=[(
                {
                    "unique_id": test_uid,
                    "resource_type": "test",
                    "package_name": "demo",
                    "original_file_path": "models/schema.yml",
                    "compiled": True,
                    "compiled_code": test_sql,
                    "test_metadata": {"name": "not_null"},
                    "attached_node": model_uid,
                    "column_name": "id",
                },
                {
                    "status": "fail",
                    "failures": 14,
                    "message": raw_test_err,
                    "compiled": True,
                    "compiled_code": test_sql,
                    "execution_time": 0.05,
                },
            )],
        )
        return 1

    monkeypatch.setattr(dbt_run, "_execute", execute)
    state_dir = tmp_path / "state"
    app = DataPugApp(Session(dbt_root=root, data_dir=state_dir))
    async with app.run_test(size=(148, 46)) as pilot:
        await app.workers.wait_for_complete()
        settings = app.session.dbt_target_settings(str(root))
        app.runs.start(
            lambda _: dbt_run.prepare_dbt_run(str(root), "", "", settings, "build", select="*"),
            label="Build & test",
            vars_override="",
            file_guard=None,
            expected=None,
        )
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Verify raw error message was NOT written to persisted dbt-runs.json.
        runs_json = (state_dir / "dbt-runs.json").read_text(encoding="utf-8")
        assert "missing_col" not in runs_json

        # Feature 7: Plain click on failed model problem shows its exact error inline.
        err_box = app.runs_panel.query_one("#runs-error-detail")
        assert not err_box.display
        await click_run_node(app, pilot, model_uid)
        await pilot.pause()
        assert err_box.display
        err_text = str(app.runs_panel.query_one("#runs-error-text", Static).content)
        assert 'column "missing_col" does not exist' in err_text
        assert "models/report.sql" in err_text
        assert not app.runs_panel.query_one("#runs-error-query", Button).display

        # Clicking the failed test shows its failure details AND offers the Query button.
        await click_run_node(app, pilot, test_uid)
        await pilot.pause()
        assert err_box.display
        test_err_text = str(app.runs_panel.query_one("#runs-error-text", Static).content)
        assert "Got 14 results" in test_err_text
        assert app.runs_panel.query_one("#runs-error-query", Button).display

        # Copy and Close buttons work cleanly.
        assert await pilot.click("#runs-error-copy")
        assert "Got 14 results" in app.clipboard
        assert await pilot.click("#runs-error-close")
        assert not err_box.display

        # Feature 6: CTRL+Click on the failed test pulls up the SQL query it ran in a new query tab!
        await click_run_node(app, pilot, test_uid, control=True)
        await pilot.pause()
        assert app._dbt_file is None
        assert "where id is null" in app.editor.text
        assert "select id" in app.editor.text
        assert not app.session.history  # Never executed automatically!

    # After restart, BOTH clicking the problem AND Ctrl+Click on the failed test still work via invocation-matched artifacts!
    restored = DataPugApp(Session(dbt_root=root, data_dir=state_dir))
    async with restored.run_test(size=(148, 46)) as pilot:
        restored.show_runs()
        await restored.workers.wait_for_complete()
        await pilot.pause()
        await click_run_node(restored, pilot, model_uid)
        await pilot.pause()
        assert restored.runs_panel.query_one("#runs-error-detail").display
        assert 'column "missing_col" does not exist' in str(
            restored.runs_panel.query_one("#runs-error-text", Static).content
        )
        await click_run_node(restored, pilot, test_uid, control=True)
        await pilot.pause()
        assert restored._dbt_file is None and "where id is null" in restored.editor.text
