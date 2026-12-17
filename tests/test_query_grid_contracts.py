"""Real submitted statements and late driver responses, exercised through Pilot."""
from __future__ import annotations

import asyncio
import csv
import io
from threading import Event

import pytest
from textual.widgets import Button, Input, RadioButton, Select, Static, Tab, TabbedContent

from datapug.tui.app import DataPugApp
from datapug.tui.results import ExportModal, ResultsTable
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test
from tests.toolbar_support import action_available, choose_action


async def finish(app, pilot):
    await app.workers.wait_for_complete()
    await pilot.pause()


def content(app, selector):
    return str(app.query_one(selector, Static).content)


class SqlGate:
    """Hold exactly the SQLite statement the test arms, not Textual's event loop."""

    def __init__(self, harness):
        self.entered = Event()
        self.release = Event()
        self.release.set()
        harness.connection.create_function("query_gate", 1, self)

    def __call__(self, value):
        if not self.release.is_set():
            self.entered.set()
            if not self.release.wait(15):
                raise TimeoutError("Pilot never released the SQLite statement")
        return value

    def __enter__(self):
        self.release.clear()
        return self

    def __exit__(self, *args):
        self.release.set()

    async def wait(self):
        assert await asyncio.to_thread(self.entered.wait, 5), "No SQLite statement reached the gate"


@pytest.fixture
def driver_cancelled(d1_source, monkeypatch):
    # Keep the real interrupt; observe its return so a saturated thread pool
    # cannot release the SQLite response before the cancellation takes effect.
    completed = Event()
    cancel = d1_source.con.cancel

    def interrupt():
        cancel()
        completed.set()

    monkeypatch.setattr(d1_source.con, "cancel", interrupt)
    return completed


@pytest.mark.parametrize("size", [(130, 42), (80, 24)])
@async_test
async def test_running_query_follows_its_tab_without_replacing_focus_or_buffer(d1_source, d1_harness, size):
    gate = SqlGate(d1_harness)
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    async with app.run_test(size=size) as pilot:
        grid = app.query_one("#results-table", ResultsTable)
        saved = app._document_identity
        app.editor.load_text("SELECT 17 AS previous")
        await pilot.press("f5")
        await finish(app, pilot)
        assert grid.raw_rows == ((17,),)
        await pilot.press("ctrl+n")
        owner = app._document_identity
        app.editor.load_text("SELECT query_gate(23) AS current_value")
        await pilot.pause()
        status = app.query_one("#status", Static)
        button = app.query_one("#run-query", Button)
        mark = app.query_one("#file-mark", Static)
        with gate:
            await pilot.press("ctrl+shift+f5")
            await gate.wait()
            assert "Running query" in status.render_line(0).text and "F8" in status.render_line(0).text
            assert mark.render_line(0).text.strip() != "▤" and button.disabled
            await pilot.press("ctrl+pageup")
            assert app._document_identity == saved and app.editor.text == "SELECT 17 AS previous"
            assert mark.render_line(0).text.strip() == "▤" and grid.raw_rows == ((17,),)
            owner_tab, = app.query(".pinned-page").results(Button)
            assert owner_tab.name == owner
            if size == (80, 24):
                await pilot.press("ctrl+pagedown")
            else:
                assert await pilot.click(owner_tab)
            assert app._document_identity == owner and mark.render_line(0).text.strip() != "▤"
            await pilot.press("ctrl+pageup")
            app.delete_page(owner)
            assert any(p["id"] == owner for p in session.workspace["pages"])
            assert len(session.history) == 1 and grid.raw_rows == ((17,),)
        await finish(app, pilot)
        assert grid.raw_rows == ((23,),) and app._document_identity == saved
        assert app.editor.has_focus and app.editor.is_on_screen and not button.disabled
        owner_tab, = app.query(".pinned-page").results(Button)
        assert owner_tab.name == owner and not owner_tab.parent.query_one(".tab-orbit").display
        assert mark.render_line(0).text.strip() == "▤"
        assert "Running query" not in status.render_line(0).text
        assert not next(p for p in session.workspace["pages"] if p["id"] == owner).get("pinned")


@async_test
async def test_catalog_refresh_does_not_mark_the_editor_query_as_running(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(130, 40)) as pilot:
        with parquet_source._lock:
            assert await pilot.click("#refresh-schema")
            assert app.query_one("#run-query", Button).disabled
            status = app.query_one("#status", Static).render_line(0).text
            assert "Schema refresh" in status and "Running query" not in status
            assert app.query_one("#file-mark", Static).render_line(0).text.strip() == "▤"
            assert app.query_one("#output-controls .pane-title", Static).render_line(0).text.strip().startswith("Output")
        await finish(app, pilot)
        assert "Schema refreshed" in content(app, "#status")


@async_test
async def test_busy_submission_refuses_competing_draft_page_and_source_then_recovers(d1_source, d1_harness, parquet_source):
    gate = SqlGate(d1_harness)
    session = Session({d1_source.id: d1_source, parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(130, 45)) as pilot:
        grid = app.query_one("#results-table", ResultsTable)
        picker = app.query_one("#source-select", Select)
        first, second = "SELECT query_gate('first') AS v", "SELECT 'second' AS v"
        app.editor.load_text(first)
        with gate:
            await pilot.press("ctrl+shift+f5")
            await gate.wait()
            app.editor.load_text(second)
            await pilot.press("f5")
            assert "Query unavailable" in content(app, "#status")
            await pilot.press("ctrl+n")
            assert "New query page unavailable" in content(app, "#status")
            picker.value = parquet_source.id
            await pilot.pause()
            assert "Change data source unavailable" in content(app, "#status")
            assert picker.value == d1_source.id and app.editor.text == second
            assert grid.row_count == 0 and not session.history
        await finish(app, pilot)
        assert grid.raw_rows == (("first",),) and app.editor.text == second
        assert [entry.doc for entry in session.history] == [first]
        await pilot.press("f5")
        await finish(app, pilot)
        assert grid.raw_rows == (("second",),)
        assert [entry.doc for entry in session.history] == [second, first]
        await pilot.press("ctrl+n")
        assert app.editor.text == ""
        picker.value = parquet_source.id
        await pilot.pause()
        assert session.source is parquet_source and grid.row_count == 0


@async_test
async def test_f8_during_sqlite_write_preserves_known_effects_and_skips_tail(d1_source, d1_harness, driver_cancelled):
    gate = SqlGate(d1_harness)
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    first = "INSERT INTO records VALUES(4, 'first')"
    pending = "INSERT INTO records VALUES(5, query_gate('in flight'))"
    skipped = "DELETE FROM records"
    async with app.run_test(size=(130, 45)) as pilot:
        app.editor.load_text(f"{first}; {pending}; {skipped}")
        with gate:
            await pilot.press("ctrl+shift+f5")
            await gate.wait()
            await pilot.press("f8")
            assert "cancellation requested" in content(app, "#status")
            assert "Cancelling" in app.query_one("#status", Static).render_line(0).text
            app.editor.load_text("SELECT id, label FROM records ORDER BY id")
            await pilot.press("f5")
            assert "Query unavailable" in content(app, "#status")
            assert await asyncio.to_thread(driver_cancelled.wait, 5)
        await finish(app, pilot)
        assert "may have completed" in content(app, "#status")
        assert [entry.doc for entry in session.history] == [first]
        await pilot.press("f5")
        await finish(app, pilot)
        assert app.query_one("#results-table", ResultsTable).raw_rows == (
            (1, "alpha"), (2, "beta"), (3, None), (4, "first"), (5, "in flight"),
        )


@pytest.mark.parametrize("mutation", ["close", "pin"])
@async_test
async def test_late_page_cannot_replace_closed_or_frozen_result(d1_source, d1_harness, mutation):
    # Put the pageable rows in an extra tab; unlike pinning the live grid, this
    # freezes the existing tab in place instead of creating a separate snapshot.
    gate = SqlGate(d1_harness)
    session = Session({d1_source.id: d1_source})
    session.update_settings(default_rows=1)
    app = DataPugApp(session)
    async with app.run_test(size=(135, 46)) as pilot:
        app.editor.load_text("SELECT 'keep'; SELECT query_gate(id) AS n FROM records ORDER BY id")
        await pilot.press("f5")
        await finish(app, pilot)
        tabs = app.query_one("#result-tabs", TabbedContent)
        second = next(tab for tab in tabs.query(Tab) if tab.label_text == "Results 2")
        await pilot.click(second)
        table = tabs.get_pane(tabs.active).query_one(ResultsTable)
        assert table.raw_rows == ((1,),)
        with gate:
            await pilot.click("#result-next")
            await gate.wait()
            await pilot.click("#results-" + mutation)
        await finish(app, pilot)
        assert "Page discarded" in content(app, "#status")
        if mutation == "pin":
            assert tabs.get_tab(tabs.active).label_text == "Results 2 ◆"
            assert table.raw_rows == ((1,),) and not app.query_one("#result-pager").display
            await pilot.click("#results-export")
            assert not list(app.screen.query("#export-full"))
            await pilot.press("escape")
        else:
            assert table not in tabs.query(ResultsTable)
            assert [tab.label_text for tab in tabs.query(Tab) if tab.display and tab.label_text.startswith("Results")] == ["Results 1"]
        assert app.query_one("#results-table", ResultsTable).raw_rows == (("keep",),)
        assert len(session.history) == 2


@async_test
async def test_copy_live_result_error_then_clear_without_reusing_old_diagnostic(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(130, 45)) as pilot:
        # DuckDB's native conversion exception quotes this rejected input.
        rejected = "test-only-private-value"
        app.editor.load_text(f"SELECT CAST('{rejected}' AS INTEGER)")
        await pilot.press("f5")
        await finish(app, pilot)
        grid = app.query_one("#results-table", ResultsTable)
        error = content(app, "#results-error")
        assert not grid.row_count and "Invalid input" in error and rejected not in error
        assert not app.query_one("#results-pin").is_on_screen and not app.query_one("#results-export").is_on_screen
        await pilot.click("#results-copy")
        assert app.clipboard == error

        # Successful preview clears the displayed error but does not rerun the SQL.
        app.editor.load_text("SELECT 41")
        app.editor.focus()
        await pilot.press("ctrl+k")
        tabs = app.query_one("#result-tabs", TabbedContent)
        await pilot.click(tabs.get_tab("tab-results"))
        assert not content(app, "#results-error") and not grid.row_count
        app.copy_to_clipboard("keep clipboard")
        grid.focus()
        await pilot.press("ctrl+c")
        assert app.clipboard == "keep clipboard"

        app.editor.load_text("SELECT 41 AS n WHERE false")
        await pilot.press("f5")
        await finish(app, pilot)
        assert grid.raw_columns == ("n",) and not grid.row_count
        assert app.query_one("#results-export").is_on_screen and not app.query_one("#results-copy").is_on_screen
        assert not app.query_one("#result-pager").is_on_screen
        grid.focus()
        await pilot.press("ctrl+c")
        assert app.clipboard == "keep clipboard"


@async_test
async def test_statement_error_copy_is_tab_local_and_only_rows_can_be_pinned(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(130, 45)) as pilot:
        app.editor.load_text("SELECT 41; SELECT missing_column FROM data")
        await pilot.press("f5")
        await finish(app, pilot)
        tabs = app.query_one("#result-tabs", TabbedContent)
        failed = tabs.active
        pane = tabs.get_pane(failed)
        grid = pane.query_one(ResultsTable)
        error = content(pane, ".data-error")
        assert not grid.row_count and "statement 2" in error.lower() and "Column does not exist" in error
        grid.focus()
        await pilot.press("ctrl+c")
        assert app.clipboard == error
        assert not app.query_one("#results-pin").is_on_screen and not app.query_one("#results-export").is_on_screen
        await pilot.click(tabs.get_tab("tab-results"))
        await pilot.click("#results-copy")
        assert app.clipboard == "41"
        await pilot.click(tabs.get_tab(failed))
        grid.focus()
        await pilot.press("super+c")
        assert app.clipboard == error
        app.copy_to_clipboard("replace me")
        await pilot.click("#results-copy")
        assert app.clipboard == error
        await pilot.click(tabs.get_tab("tab-results"))
        await pilot.click("#results-pin")
        pinned = tabs.active

        app.editor.load_text("SELECT 42")
        await pilot.press("f5")
        await finish(app, pilot)
        assert tabs.active == "tab-results" and not content(app, "#results-error")
        await pilot.click("#results-copy")
        assert app.clipboard == "42"
        await pilot.click(tabs.get_tab(pinned))
        await pilot.click("#results-copy")
        assert app.clipboard == "41"


@async_test
async def test_duckdb_typed_cells_survive_clipboard_and_csv_without_display_coercion(tmp_path, parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    query = """SELECT '🧪界,"quoted"' || chr(9) || chr(10) AS label,
        NULL::VARCHAR AS missing, '' AS empty,
        170141183460469231731687303715884105727::HUGEINT AS big,
        '9999999999999999999999999999.0000000001'::DECIMAL(38,10) AS amount,
        TIMESTAMP '2000-02-29 23:59:59.123456' AS stamp,
        {'items': [1, NULL, 2]} AS nested, '{"a":[null,true]}'::JSON AS document"""
    expected = [["label", "missing", "empty", "big", "amount", "stamp", "nested", "document"],
                ['🧪界,"quoted"\t\n', "", "", "170141183460469231731687303715884105727",
                 "9999999999999999999999999999.0000000001", "2000-02-29 23:59:59.123456",
                 "{'items': [1, None, 2]}", '{"a":[null,true]}']]
    async with app.run_test(size=(130, 44)) as pilot:
        app.editor.load_text(query)
        await pilot.press("f5")
        await finish(app, pilot)
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.row_count == 1, content(app, "#results-status")
        assert grid.get_cell_at((0, 1)).plain == "NULL" and grid.get_cell_at((0, 2)).plain == ""
        grid.focus()
        await pilot.press("ctrl+a")
        await pilot.click("#results-copy")
        assert list(csv.reader(io.StringIO(app.clipboard, newline=""), delimiter="\t")) == expected
        await pilot.click("#results-export")
        assert isinstance(app.screen, ExportModal)
        target = tmp_path / "edge-values.csv"
        app.screen.query_one("#export-path", Input).value = str(target)
        await pilot.click("#export-save")
        await finish(app, pilot)
        with target.open(encoding="utf-8", newline="") as stream:
            assert list(csv.reader(stream)) == expected


@async_test
async def test_wide_paged_result_scrolls_to_last_cell_and_does_not_replay_draft(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    session.update_settings(default_rows=48)
    app = DataPugApp(session)
    fields = ", ".join(f"n * 100 + {i} AS field_{i}" for i in range(24))
    sql = f"SELECT {fields} FROM range(10000) t(n) ORDER BY n"
    async with app.run_test(size=(100, 36)) as pilot:
        app.editor.load_text(sql)
        await pilot.press("f5")
        await finish(app, pilot)
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.row_count == 48
        grid.move_cursor(row=47, column=23, animate=False)
        grid.focus()
        await pilot.press("ctrl+c")
        assert app.clipboard == "4723" and grid.scroll_x > 0 and grid.scroll_y > 0
        assert "4723" in "".join(grid.render_line(y).text for y in range(grid.size.height))
        app.editor.load_text("SELECT 99999")
        await pilot.press("ctrl+right")
        await finish(app, pilot)
        assert grid.row_count == 48 and grid.page_offset == 48
        assert grid.cursor_coordinate == (0, 0) and grid.raw_rows[0][0] == 4800
        assert content(app, "#result-page-number") == "Page 2"
        assert app.editor.text == "SELECT 99999" and [entry.doc for entry in session.history] == [sql]


@async_test
async def test_failed_page_keeps_copyable_selection_and_modal_cannot_dispatch_draft(tmp_path, d1_source, d1_harness):
    session = Session({d1_source.id: d1_source})
    session.update_settings(default_rows=1)
    app = DataPugApp(session)
    sql = "SELECT id, CASE WHEN id=3 THEN abs(-9223372036854775808) ELSE label END AS v FROM records ORDER BY id"
    async with app.run_test(size=(132, 45)) as pilot:
        app.editor.load_text(sql)
        await pilot.press("f5")
        await finish(app, pilot)
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.raw_rows == ((1, "alpha"),)
        grid.focus()
        await pilot.press("shift+space", "ctrl+right")
        await finish(app, pilot)
        status = content(app, "#status")
        assert status.startswith("Cloudflare D1 rejected the request.") and "Do not retry writes automatically" in status
        assert "overflow" not in status.lower()  # The UI must not echo unclassified remote diagnostics.
        assert grid.page_offset == 0 and content(app, "#result-page-number") == "Page 1"
        await pilot.press("ctrl+c")
        expected = [["id", "v"], ["1", "alpha"]]
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == expected
        app.editor.load_text("DELETE FROM records")
        await pilot.click("#results-export")
        modal = app.screen
        target = tmp_path / "last-good.csv"
        modal.query_one("#export-path", Input).value = str(target)
        await pilot.click("#export-selected")
        before = len(d1_harness.requests)
        await pilot.press("f5", "shift+f5", "ctrl+shift+f5", "ctrl+shift+enter", "ctrl+enter")
        assert app.screen is modal and not target.exists()
        await pilot.click("#export-save")
        await finish(app, pilot)
        with target.open(encoding="utf-8", newline="") as stream:
            assert list(csv.reader(stream)) == expected
        assert d1_harness.connection.execute("SELECT count(*) FROM records").fetchone() == (3,)
        assert len(d1_harness.requests) == before and [entry.doc for entry in session.history] == [sql]


@async_test
async def test_cancel_action_available_only_while_sql_is_running(d1_source, d1_harness, driver_cancelled):
    gate = SqlGate(d1_harness)
    app = DataPugApp(Session({d1_source.id: d1_source}))
    async with app.run_test(size=(130, 45)) as pilot:
        assert not await action_available(app, pilot, "cancel-query")
        app.editor.load_text("SELECT query_gate(14)")
        with gate:
            await pilot.press("ctrl+shift+f5")
            await gate.wait()
            await choose_action(app, pilot, "cancel-query")
            assert "cancellation requested" in content(app, "#status")
            assert not await action_available(app, pilot, "cancel-query")
            assert await asyncio.to_thread(driver_cancelled.wait, 5)
        await finish(app, pilot)
        assert "may have completed" in content(app, "#results-status") and not app.session.history
        assert not await action_available(app, pilot, "cancel-query")


@async_test
async def test_postgres_zero_column_one_row_is_not_the_previous_buffer(postgres_source):
    app = DataPugApp(Session({postgres_source.id: postgres_source}))
    async with app.run_test(size=(130, 45)) as pilot:
        app.editor.load_text("SELECT 'previous' AS n")
        await pilot.press("ctrl+shift+f5")
        await finish(app, pilot)
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.raw_rows == (("previous",),)
        app.editor.load_text("SELECT FROM (VALUES (73)) AS t(id)")
        await pilot.press("shift+f5")
        await finish(app, pilot)
        assert "FETCH 1" in content(app, "#results-status")
        assert not grid.ordered_columns and not grid.raw_rows
        app.copy_to_clipboard("keep clipboard")
        assert not any(app.query_one("#results-" + key).is_on_screen for key in ("copy", "pin", "export"))
        grid.action_copy_selection()
        grid.action_export()
        assert app.clipboard == "keep clipboard" and not isinstance(app.screen, ExportModal)


@async_test
async def test_export_command_requires_a_result_and_never_runs_editor_text(tmp_path, d1_source, d1_harness):
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    async with app.run_test(size=(130, 45)) as pilot:
        workspace = app.screen
        assert not any(app.query_one("#results-" + key).is_on_screen for key in ("copy", "pin", "export"))
        accept = session.completion_keys["completion_accept"]
        await pilot.press("backslash", *"export", accept)
        assert app.screen is workspace and app.editor.text == "" and not session.history
        sql = "SELECT label FROM records WHERE id=2"
        app.editor.load_text(sql)
        await pilot.press("f5")
        await finish(app, pilot)
        draft = "DELETE FROM records;\n"
        app.editor.load_text(draft)
        app.editor.move_cursor(app.editor.document.end)
        app.editor.focus()
        await pilot.press("backslash", *"export", accept)
        assert isinstance(app.screen, ExportModal) and app.editor.text == draft
        target = tmp_path / "command.csv"
        await pilot.click("#export-save")
        assert str(app.screen.query_one("#export-message", Static).content) == "Enter an explicit destination path."
        app.screen.query_one("#export-path", Input).value = str(target)
        # Fresh user gesture without waiting on the same button's cosmetic timer.
        await pilot.press("escape")
        assert app.screen is workspace and not target.exists()
        app.editor.focus()
        await pilot.press("backslash", *"export", accept)
        app.screen.query_one("#export-path", Input).value = str(target)
        await pilot.click("#export-save")
        await finish(app, pilot)
        with target.open(encoding="utf-8", newline="") as stream:
            assert list(csv.reader(stream)) == [["label"], ["beta"]]
        assert app.editor.text == draft and [entry.doc for entry in session.history] == [sql]
        assert d1_harness.connection.execute("SELECT count(*) FROM records").fetchone() == (3,)


@async_test
async def test_full_export_rejected_while_another_query_owns_the_connection(tmp_path, d1_source, d1_harness):
    gate = SqlGate(d1_harness)
    session = Session({d1_source.id: d1_source})
    session.update_settings(default_rows=1)
    app = DataPugApp(session)
    async with app.run_test(size=(130, 45)) as pilot:
        sql = "SELECT id, label FROM records ORDER BY id"
        app.editor.load_text(sql)
        await pilot.press("f5")
        await finish(app, pilot)
        grid = app.query_one("#results-table", ResultsTable)
        grid.focus()
        await pilot.press("right", "ctrl+space")
        app.editor.focus()
        pending = "SELECT query_gate(55) AS n"
        app.editor.load_text(pending)
        with gate:
            await pilot.press("ctrl+shift+f5")
            await gate.wait()
            await pilot.click("#results-copy")
            assert app.clipboard == "alpha"
            await pilot.click("#results-export")
            modal = app.screen
            target = tmp_path / "busy.csv"
            modal.query_one("#export-path", Input).value = str(target)
            assert modal.query_one("#export-cells", RadioButton).value
            assert not list(modal.query("#export-full"))
            requests = len(d1_harness.requests)
            await pilot.click("#export-save")
            # Wait only for export; the query must still own its connection.
            await app.workers.wait_for_complete(w for w in app.workers if w.name == "Export CSV")
            await pilot.pause()
            assert app.screen is not modal and session.busy
            with target.open(encoding="utf-8", newline="") as stream:
                assert list(csv.reader(stream)) == [["label"], ["alpha"]]
            assert len(d1_harness.requests) == requests
            assert [entry.doc for entry in session.history] == [sql]
        await finish(app, pilot)
        assert app.query_one("#results-table", ResultsTable).raw_rows == ((55,),)
        assert [entry.doc for entry in session.history] == [pending, sql]


@async_test
async def test_transaction_opened_after_full_scope_selection_blocks_rerun(tmp_path, postgres_source):
    app = DataPugApp(Session({postgres_source.id: postgres_source}))
    async with app.run_test(size=(120, 40)) as pilot:
        app.editor.load_text("SELECT 17 AS n")
        await pilot.press("f5")
        await finish(app, pilot)
        await pilot.click("#results-export")
        destination = tmp_path / "transaction.csv"
        app.screen.query_one("#export-path", Input).value = str(destination)
        await pilot.click("#export-full")
        postgres_source.con.execute("BEGIN")
        try:
            await pilot.click("#export-save")
            await finish(app, pilot)
            assert "outside a transaction" in content(app.screen, "#export-message")
            assert app.session.tx_state().open and not destination.exists()
            await pilot.press("escape")
            await pilot.click("#results-export")
            assert not list(app.screen.query("#export-full"))
            assert app.screen.query_one("#export-all", RadioButton).value
            await pilot.press("escape")
        finally:
            postgres_source.con.execute("ROLLBACK")
