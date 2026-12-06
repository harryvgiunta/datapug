"""Captured PostgreSQL plans and rows are local data, not execution requests."""
from __future__ import annotations

import asyncio
import csv
import io
import json

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Input, TextArea

from datapug.engine import postgres_definition
from datapug.tui.plans import IMPORT_LIMIT, ImportActualPlan, PlanComparison, PlanSnapshot, import_actual_plan
from datapug.tui.results import PlanTree
from datapug.tui.session import RunOutcome
from tests.test_native_engine import postgres_source
from tests.test_results import run_grid


def actual_document():
    return [{"Execution Time": 2.125, "Plan": {
        "Node Type": "Aggregate", "Actual Rows": 0, "Actual Loops": 1, "Actual Total Time": 1.1,
        "Group Key": ["t.a", "t.b"], "Plans": [
            {"Node Type": "Sort", "Actual Rows": 0, "Actual Loops": 0, "Sort Key": ["t.b DESC", "t.a"]},
            {"Node Type": "Result", "Actual Rows": 4, "Actual Loops": 3},
        ],
    }}]


@pytest.mark.parametrize("text", [
    "EXPLAIN ANALYZE SELECT 1", '{}', '[]', '[{"Plan": {"Node Type":"Sort"}}]',
    '[{"Plan":{"Node Type":"Sort","Actual Rows":true,"Actual Loops":0}}]',
    '[{"Plan":{"Node Type":"Sort","Actual Rows":0,"Actual Loops":1,"Sort Key":"x"}}]',
    '[{"Plan":{"Node Type":"Sort","Actual Rows":0,"Actual Loops":1,"Plans":[null]}}]',
    '[{"Plan":{"Node Type":"Sort","Actual Rows":0,"Actual Loops":1,"Actual Total Time":1e500}}]',
    '[{"Plan":{"Node Type":"Sort","Actual Rows":0,"Actual Rows":1,"Actual Loops":1}}]',
    pytest.param(' ' * (IMPORT_LIMIT + 1), id='oversized-plan'),
])
def test_import_rejects_non_actual_or_malformed_documents_without_echo(text):
    with pytest.raises(ValueError) as error:
        import_actual_plan(text)
    assert 'SELECT 1' not in str(error.value)


class PlanApp(App):
    def compose(self) -> ComposeResult:
        yield PlanTree("Plan")


def test_import_actual_rendering_and_explicit_raw_copy():
    async def scenario():
        app = PlanApp()
        text = json.dumps(actual_document(), indent=4) + "\n"
        async with app.run_test(size=(112, 32)) as pilot:
            tree = app.query_one(PlanTree)
            app.push_screen(ImportActualPlan(), lambda result: tree.show_plan(
                result, source_key="test-key", source_label="test-db") if result else None)
            await pilot.pause()
            app.screen.query_one(TextArea).load_text(text)
            await pilot.press("ctrl+enter")
            await pilot.pause()
            assert "origin unverified" in tree.root.label.plain
            assert "test-db" in tree.root.label.plain
            timing, aggregate = tree.root.children
            assert "2.125 ms" in timing.label.plain
            assert "actual rows/loop=0  loops=1" in aggregate.label.plain and "1.1 ms" in aggregate.label.plain
            keys, sort, result = aggregate.children
            assert keys.label.plain == "Group Key: t.a, t.b"
            assert "never executed (loops=0)" in sort.label.plain
            assert sort.children[0].label.plain == "Sort Key: t.b DESC, t.a"
            assert "actual rows/loop=4  loops=3" in result.label.plain and "ms" not in result.label.plain
            tree.focus()
            assert not app.clipboard
            await pilot.press("ctrl+c", "p", "c")
            assert app.clipboard == text and not isinstance(app.screen, PlanComparison)
    asyncio.run(scenario())


def test_estimate_pin_comparison_withheld_and_source_switch():
    async def scenario():
        app = PlanApp()
        def estimate(rows):
            plan = [{"Plan": {"Node Type": "Result", "Plan Rows": rows, "Plan Width": 4,
                              "Startup Cost": 0.0, "Total Cost": 0.01}, "Settings": {"work_mem": "4MB"}}]
            return {"truncated": False, "plan": plan, "raw_json": json.dumps(plan, indent=4) + "\n"}
        async with app.run_test() as pilot:
            tree = app.query_one(PlanTree)
            scope = {"source_key": "workspace-A", "source_label": "local"}
            tree.show_plan(estimate(1), **scope)
            tree.focus()
            await pilot.press("ctrl+c", "p")
            assert app.clipboard == estimate(1)["raw_json"]
            tree.show_plan(estimate(2), **scope)
            await pilot.press("c")
            diff = app.screen.query_one(TextArea).text
            assert "Pinned: local" in diff and "Current: local" in diff
            assert any(line.startswith("-") and '"Plan Rows": 1' in line for line in diff.splitlines())
            assert any(line.startswith("+") and '"Plan Rows": 2' in line for line in diff.splitlines())
            await pilot.press("escape")
            tree.show_plan({"truncated": True, "plan_limit": 100, "plan": None}, **scope)
            app.copy_to_clipboard("unchanged")
            await pilot.press("ctrl+c", "c")
            assert not tree.root.children and app.clipboard == "unchanged" and not isinstance(app.screen, PlanComparison)
            tree.show_plan(estimate(3), **scope)
            await pilot.press("c")
            comparison = app.screen
            assert isinstance(comparison, PlanComparison)
            tree.show_plan(estimate(2), source_key="workspace-B", source_label="local")
            await pilot.pause()
            assert not comparison.changes and app.screen is not comparison
            await pilot.press("c")
            assert not isinstance(app.screen, PlanComparison)
            tree.clear_plans()
            assert not tree.root.children and tree.root.label.plain == "No plan"
    asyncio.run(scenario())


def test_compare_refuses_actual_and_uses_identity_not_display_name():
    pinned = PlanSnapshot("source-A", "local", "[]", False)
    with pytest.raises(ValueError, match="same source"):
        pinned.compare(PlanSnapshot("source-B", "local", "[]", False))
    with pytest.raises(ValueError, match="estimates"):
        pinned.compare(PlanSnapshot("source-A", "local", "[]", True))


def test_search_captured_cells_wraps_without_changing_raw_arrays_or_selection():
    captured = RunOutcome(ok=True, columns=["list", "value"], rows=[[["Straße"], None], [[2], "STRASSE"]], total=101)
    async def scenario(app, pilot, table):
        await pilot.press("space", "ctrl+f")
        app.screen.query_one(Input).value = "strasse"
        await pilot.press("enter")
        assert (table.cursor_row, table.cursor_column) == (0, 0)
        await pilot.press("f3")
        assert (table.cursor_row, table.cursor_column) == (1, 1)
        await pilot.press("shift+f3")
        assert (table.cursor_row, table.cursor_column) == (0, 0)
        assert table.raw_rows == ((["Straße"], None), ([2], "STRASSE")) and table.selected_rows == {0}
        await pilot.press("escape", "shift+down", "ctrl+f")
        app.screen.query_one(Input).value = "null"
        await pilot.press("enter")
        assert (table.cursor_row, table.cursor_column) == (0, 1)
        await pilot.press("ctrl+c")
        assert list(csv.reader(io.StringIO(app.clipboard), delimiter="\t")) == [["list"], ["['Straße']"], ["[2]"]]
        # A pending search must not target a newer result, even on the same table.
        await pilot.press("ctrl+f")
        app.screen.query_one(Input).value = "new"
        table.show_result(RunOutcome(ok=True, columns=["col"], rows=[[0], ["new"]], total=2))
        await pilot.press("enter")
        assert (table.cursor_row, table.cursor_column) == (0, 0)
        await pilot.press("f3")
        assert app.screen.query_one(Input).value == ""
        await pilot.press("escape")
    run_grid(scenario, captured)


@pytest.mark.postgres
def test_pg18_named_not_null_keeps_native_validation_state(postgres_source):
    con = postgres_source.con
    if con.info.server_version < 180000:
        pytest.skip("Named NOT NULL constraints require PostgreSQL 18")
    con.execute('CREATE TEMP TABLE plan_constraint_test (id integer)')
    con.execute('INSERT INTO plan_constraint_test VALUES (1)')
    con.execute('ALTER TABLE plan_constraint_test ADD CONSTRAINT "named nn" NOT NULL id NOT VALID')
    schema, = con.execute("SELECT nspname FROM pg_catalog.pg_namespace WHERE oid = pg_catalog.pg_my_temp_schema()").fetchone()
    def definition():
        return postgres_definition(postgres_source, "table", f'"{schema}"."plan_constraint_test"').splitlines()
    pending = definition()
    assert 'id integer' in pending and 'CONSTRAINT "named nn" NOT NULL id NOT VALID' in pending
    assert sum('NOT NULL' in line for line in pending) == 1
    con.execute('ALTER TABLE plan_constraint_test VALIDATE CONSTRAINT "named nn"')
    assert 'CONSTRAINT "named nn" NOT NULL id' in definition()
