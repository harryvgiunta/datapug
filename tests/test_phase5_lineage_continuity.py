"""Phase 5 & 6 tests: Lineage Graph Action Continuity, Coherent dbt ls Selection, Evidence & Influence UI."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static

from datapug_dbt import dbt_run
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.workspace_runs import RunNode, RunRecord
from datapug_dbt.tui.dbt import (
    DbtColumnTestScreen,
    DbtDeleteFileScreen,
    DbtMoveScreen,
    DbtRenameScreen,
)
from datapug_dbt.tui.dbt_exposures import ExposureEditorScreen
from datapug_dbt.tui.dbt_unit_tests import UnitTestEditor
from datapug_dbt.tui.lineage_canvas import LineageCanvas
from datapug_dbt.tui.lineage_dispatch import build_graph_action_target
from datapug_dbt.tui.lineage_workspace import (
    GraphExecutionScopeScreen,
    LineageActions,
    LineageEvidenceScreen,
)
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_run import _event
from tests.test_lineage_canvas import choose_view
from tests.test_lineage_workspace import choose_lineage_action
from tests.test_native_tui import async_test


def _continuity_project(tmp_path: Path) -> Path:
    root = project(tmp_path, extra={"profile": "demo"})
    put(
        root,
        "profiles.yml",
        "demo:\n  target: dev\n  outputs:\n    dev:\n      type: postgres\n      dbname: analytics\n      schema: marts\n",
    )
    put(
        root,
        "models/staging/stg_orders.sql",
        "select id, amount, status from {{ source('raw', 'orders') }}\n",
    )
    put(
        root,
        "models/marts/fct_orders.sql",
        "select\n  o.id,\n  o.amount,\n  o.status\nfrom {{ ref('stg_orders') }} o\nwhere o.status = 'paid'\n",
    )
    put(
        root,
        "models/marts/dynamic_union.sql",
        "{% for tbl in ['stg_orders'] %}\nselect id, amount from {{ ref(tbl) }}\n{% endfor %}\n",
    )
    put(
        root,
        "tests/assert_positive_orders.sql",
        "select * from {{ ref('fct_orders') }} where amount < 0\n",
    )
    put(
        root,
        "models/schema.yml",
        "# Keep model schema comment\n"
        "version: 2\n"
        "sources:\n"
        "  - name: raw\n"
        "    schema: raw\n"
        "    tables:\n"
        "      - name: orders\n"
        "        columns:\n"
        "          - name: id\n"
        "          - name: amount\n"
        "          - name: status\n"
        "models:\n"
        "  - name: fct_orders\n"
        "    description: Core orders fact table\n"
        "    columns:\n"
        "      - name: id\n"
        "        tests:\n"
        "          - unique\n"
        "      - name: amount\n"
        "exposures:\n"
        "  - name: revenue_dashboard\n"
        "    type: dashboard\n"
        "    maturity: high\n"
        "    owner:\n"
        "      name: Analytics\n"
        "      email: data@example.com\n"
        "    depends_on:\n"
        "      - ref('fct_orders')\n",
    )
    put(
        root,
        "selectors.yml",
        "selectors:\n  - name: nightly_marts\n    definition:\n      method: path\n      value: models/marts\n",
    )
    put(
        root,
        "target/dev/manifest.json",
        json.dumps(
            {
                "metadata": {
                    "project_name": "demo",
                    "adapter_type": "postgres",
                    "invocation_id": "inv-manifest-1",
                },
                "nodes": {
                    "model.demo.fct_orders": {
                        "unique_id": "model.demo.fct_orders",
                        "resource_type": "model",
                        "package_name": "demo",
                        "name": "fct_orders",
                        "original_file_path": "models/marts/fct_orders.sql",
                        "relation_name": '"analytics"."marts"."fct_orders"',
                        "schema": "marts",
                        "database": "analytics",
                    },
                },
            }
        ),
    )
    put(
        root,
        "target/dev/run_results.json",
        json.dumps(
            {
                "metadata": {"invocation_id": "inv-manifest-1"},
                "args": {
                    "target": "dev",
                    "profile": "demo",
                    "profiles_dir": str(root.resolve()),
                },
                "results": [],
            }
        ),
    )
    return root


@async_test
async def test_phase5_graph_actions_rename_move_delete_yaml_coltest_unittest_and_exposure(tmp_path, monkeypatch):
    root = _continuity_project(tmp_path)
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))

    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "data"))
    async with app.run_test(size=(160, 54)) as pilot:
        app.open_dbt_file(str(root), "models/marts/fct_orders.sql")
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        graph = app.lineage.graph
        assert graph is not None
        fct_key = next(k for k, n in graph.nodes.items() if n.display_name == "fct_orders")
        stg_key = next(k for k, n in graph.nodes.items() if n.display_name == "stg_orders")

        # 1. Context menu exposes all expected Phase 5 actions.
        target = build_graph_action_target(app, app.lineage, fct_key)
        assert target is not None
        app.lineage.menu(fct_key)
        await pilot.pause()
        assert isinstance(app.screen, LineageActions)
        menu = app.screen.query_one(OptionList)
        root_ids = {option.id for option in menu.options}
        assert {"preview", "compile-preview-draft", "toggle-select"} <= root_ids
        for group, expected in (
            ("group-manage", {"rename-model", "move-model", "delete-model"}),
            ("group-inspect", {"open-yaml", "document-model", "explain-evidence"}),
            ("group-create", {"add-column-test", "create-data-test", "create-unit-test", "create-exposure"}),
            ("group-build", {"execution-scope"}),
        ):
            assert not expected & root_ids
            menu.highlighted = menu.get_option_index(group)
            await pilot.press("enter")
            assert expected <= {option.id for option in menu.options if not option.disabled}
            await pilot.press("left")
            assert menu.has_focus and menu.highlighted == menu.get_option_index(group)
        await pilot.press("escape")

        # 2. Rename / Move / Delete / Unit Test modals open cleanly from graph dispatch.
        for group, action_id, expected_screen in (
            ("group-manage", "rename-model", DbtRenameScreen),
            ("group-manage", "move-model", DbtMoveScreen),
            ("group-manage", "delete-model", DbtDeleteFileScreen),
            ("group-create", "create-unit-test", UnitTestEditor),
        ):
            await choose_lineage_action(app, pilot, fct_key, group, action_id)
            assert isinstance(app.screen, expected_screen), f"{action_id} opened {type(app.screen).__name__}"
            await pilot.press("escape")
            await pilot.pause()

        # 3. Add Column Test workflow previews and applies lossless YAML edit preserving comments.
        await choose_lineage_action(app, pilot, fct_key, "group-create", "add-column-test")
        assert isinstance(app.screen, DbtColumnTestScreen)
        app.screen.query_one("#dbt-coltest-column", Input).value = "amount"
        app.screen.query_one("#dbt-coltest-type", Select).value = "not_null"
        await pilot.pause()
        await pilot.click("#dbt-coltest-preview")
        await pilot.pause()
        assert not app.screen.query_one("#dbt-coltest-apply", Button).disabled
        await pilot.click("#dbt-coltest-apply")
        await feedback_ready(app, pilot)
        schema_text = (root / "models/schema.yml").read_text(encoding="utf-8")
        assert "# Keep model schema comment" in schema_text
        assert "not_null" in schema_text

        # 4. Multi-select two models -> Create Exposure pre-populates both dependencies!
        app.lineage.canvas.toggle_multi_select(stg_key)
        app.lineage.canvas.toggle_multi_select(fct_key)
        await pilot.pause()
        await choose_lineage_action(app, pilot, fct_key, "group-create", "create-exposure")
        assert isinstance(app.screen, ExposureEditorScreen)
        assert "ref('fct_orders')" in app.screen._deps and "ref('stg_orders')" in app.screen._deps
        await pilot.press("escape")
        await pilot.pause()

        # 5. Jump to YAML Properties opens schema.yml cleanly.
        await choose_lineage_action(app, pilot, fct_key, "group-inspect", "open-yaml")
        assert app._dbt_file is not None and app._dbt_file["path"] == "models/schema.yml"


@async_test
async def test_phase5_split_preview_built_vs_compile_draft_and_test_node_run_and_failure_jump(tmp_path, monkeypatch):
    root = _continuity_project(tmp_path)
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))

    calls: list[tuple[str, tuple[str, ...]]] = []

    async def fake_execute(run, args, events):
        calls.append((events.verb, tuple(args)))
        _event(events, "MainReportVersion", "A001")
        return 0

    monkeypatch.setattr(dbt_run, "_execute", fake_execute)

    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "data"))
    async with app.run_test(size=(160, 54)) as pilot:
        app.open_dbt_file(str(root), "models/marts/fct_orders.sql")
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        graph = app.lineage.graph
        assert graph is not None
        fct_key = next(k for k, n in graph.nodes.items() if n.display_name == "fct_orders")
        exp_key = next(k for k, n in graph.nodes.items() if n.kind == "exposure")
        singular_test_key = next(k for k, n in graph.test_nodes.items() if "assert_positive_orders" in n.display_name or "assert_positive_orders" in k)

        # 1. "Query Built Relation" (preview) opens native SELECT without running dbt.
        before = len(calls)
        await choose_lineage_action(app, pilot, fct_key, "preview")
        assert "SELECT * FROM" in app.editor.text and "LIMIT 100" in app.editor.text
        assert len(calls) == before

        # 2. "Compile & Preview Current Draft" routes through _preview_dbt_model (separate from built relation query).
        preview_calls: list[bool] = []
        monkeypatch.setattr(app, "_preview_dbt_model", lambda live=False: preview_calls.append(live))
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        await choose_lineage_action(app, pilot, fct_key, "compile-preview-draft")
        assert preview_calls == [False]
        assert app._dbt_file is not None and app._dbt_file["path"] == "models/marts/fct_orders.sql"

        # 3. Direct single-test execution passes literal selector and --indirect-selection empty.
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        before = len(calls)
        await choose_lineage_action(app, pilot, singular_test_key, "run-test-node")
        await app.workers.wait_for_complete()
        await pilot.pause()
        test_calls = [args for verb, args in calls[before:] if verb == "test"]
        assert len(test_calls) == 1
        assert "--indirect-selection" in test_calls[0]
        assert test_calls[0][test_calls[0].index("--indirect-selection") + 1] == "empty"
        await feedback_ready(app, pilot)

        # 4. Exposure upstream build dispatches dbt build --select +exposure:revenue_dashboard.
        before = len(calls)
        await choose_lineage_action(app, pilot, exp_key, "build-exposure-upstream")
        await app.workers.wait_for_complete()
        await pilot.pause()
        build_calls = [args for verb, args in calls[before:] if verb == "build"]
        assert len(build_calls) == 1
        assert build_calls[0][build_calls[0].index("--select") + 1] == "+exposure:revenue_dashboard"
        await feedback_ready(app, pilot)

        # 5. Failure badge -> jump to investigation evidence / Runs entry.
        fail_rec = RunRecord(
            id="run-fail-1",
            workspace=app._workspace_key,
            project=str(root),
            label="Build fct_orders",
            file="models/marts/fct_orders.sql",
            target="demo / dev",
            status="failed",
            exit_code=1,
            started=100.0,
            finished=101.0,
            nodes={
                "model.demo.fct_orders": RunNode(
                    "model.demo.fct_orders",
                    "error",
                    "division by zero",
                    "models/marts/fct_orders.sql",
                    0,
                    "",
                )
            },
        )
        app.runs.records.insert(0, fail_rec)
        target = build_graph_action_target(app, app.lineage, fct_key)
        assert target is not None and target.failed_run is not None
        await choose_lineage_action(app, pilot, fct_key, "investigate-failure")
        assert "Focused failure evidence in Runs" in str(app.query_one("#status", Static).content)


@async_test
async def test_phase5_and_6_execution_scope_modal_evidence_inspector_and_influence_toggle(tmp_path, monkeypatch):
    root = _continuity_project(tmp_path)
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))

    ls_invocations: list[tuple[str, ...]] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def fake_execute(run, args, events):
        if events.verb == "list":
            ls_invocations.append(tuple(args))
            if len(ls_invocations) == 1:
                started.set()
                await release.wait()
            events.invocation = "inv-scope-ls"
            has_exclude = "--exclude" in args
            ind = args[args.index("--indirect-selection") + 1] if "--indirect-selection" in args else "eager"
            rows = ["model.demo.stg_orders"]
            if not has_exclude:
                rows.append("model.demo.fct_orders")
            if ind != "empty":
                rows.append("test.demo.unique_fct_orders_id.0123456789")
            for uid in rows:
                events.listed.append(uid)
                events.list_count += 1
            return 0
        _event(events, "MainReportVersion", "A001")
        return 0

    monkeypatch.setattr(dbt_run, "_execute", fake_execute)

    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "data"))
    async with app.run_test(size=(160, 54)) as pilot:
        app.open_dbt_file(str(root), "models/marts/fct_orders.sql")
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        canvas = app.query_one(LineageCanvas)
        graph = app.lineage.graph
        assert graph is not None
        stg_key = next(k for k, n in graph.nodes.items() if n.display_name == "stg_orders")
        fct_key = next(k for k, n in graph.nodes.items() if n.display_name == "fct_orders")
        dyn_key = next(k for k, n in graph.nodes.items() if n.display_name == "dynamic_union")

        # Multi-select via Space + open GraphExecutionScopeScreen -> Resolve via dbt ls -> Highlight.
        canvas.focus_node(stg_key)
        await pilot.press("space")
        canvas.focus_node(fct_key)
        await pilot.press("space")
        await pilot.pause()
        assert canvas.multi_selected == {stg_key, fct_key}
        assert len(ls_invocations) == 0  # Zero dbt ls calls until explicit user click!

        app.lineage.open_execution_scope()
        await pilot.pause()
        assert isinstance(app.screen, GraphExecutionScopeScreen)
        # A late result for an earlier exclusion must not enable either action.
        await pilot.click('#scope-resolve')
        await asyncio.wait_for(started.wait(), timeout=10)
        app.screen.query_one("#scope-exclude", Input).value = "fct_orders"
        await pilot.pause()
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen.query_one('#scope-highlight', Button).disabled
        assert app.screen.query_one('#scope-run', Button).disabled
        assert 'Resolve again' in str(app.screen.query_one('#scope-message', Static).content)
        assert canvas.execution_scope is None
        app.screen.query_one("#scope-indirect", Select).value = "cautious"
        await pilot.pause()
        await pilot.click("#scope-resolve")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(ls_invocations) >= 1
        assert any("--indirect-selection" in argv and "cautious" in argv for argv in ls_invocations)
        assert not app.screen.query_one("#scope-highlight", Button).disabled
        await pilot.click("#scope-highlight")
        await pilot.pause()
        assert canvas.execution_scope is not None
        assert stg_key in canvas.execution_scope.selected_keys
        assert fct_key in canvas.execution_scope.excluded_keys
        assert len(canvas.execution_scope.indirect_test_ids) == 1

        # Phase 6: Explain Evidence modal explains dynamic Jinja gaps on dynamic_union.
        app.lineage.perform(dyn_key, "explain-evidence")
        await pilot.pause()
        assert isinstance(app.screen, LineageEvidenceScreen)
        evidence_text = app.screen.query_one("#evidence-body").text
        assert "dynamic" in evidence_text.lower() or "jinja" in evidence_text.lower()
        assert "{% for" in evidence_text
        await pilot.press("escape")
        await pilot.pause()

        # Influence is an opt-in display mode independent of the resolved scope.
        assert canvas.influence_mode is False
        await choose_view(app, pilot, 'influence')
        await pilot.pause()
        assert canvas.influence_mode is True
        await choose_view(app, pilot, 'influence')
        await pilot.pause()
        assert canvas.influence_mode is False
        assert canvas.execution_scope is not None and stg_key in canvas.execution_scope.selected_keys


@async_test
async def test_create_uses_clicked_node_or_its_explicit_selection_including_hidden(tmp_path):
    from textual.widgets import TextArea
    from datapug_dbt.tui.dbt import DbtCreateScreen

    root = _continuity_project(tmp_path)
    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / 'data'))
    async with app.run_test(size=(160, 54)) as pilot:
        app.open_dbt_file(str(root), 'models/marts/fct_orders.sql')
        await pilot.press('alt+l')
        await feedback_ready(app, pilot)
        canvas = app.lineage.canvas
        graph = canvas.graph
        fact = next(k for k, n in graph.nodes.items() if n.display_name == 'fct_orders')
        staging = next(k for k, n in graph.nodes.items() if n.display_name == 'stg_orders')
        source = next(k for k, r in graph.index.resources.items() if r.source == 'raw' and r.name == 'orders')
        canvas.focus_node(staging)
        await pilot.press('space')
        assert canvas.apply_selector('fct_orders')
        assert staging not in canvas.visible_keys and fact in canvas.visible_keys
        canvas.focus_node(fact)
        await feedback_ready(app, pilot)

        async def check_create(expected, hidden=0):
            before = canvas.multi_selected.copy()
            for command in ('create-downstream-model', 'create-exposure'):
                canvas.focus_view()
                await pilot.press('m')
                assert isinstance(app.screen, LineageActions)
                menu = app.screen.query_one(OptionList)
                menu.highlighted = menu.get_option_index('group-create')
                await pilot.press('enter')
                label = str(menu.get_option(command).prompt)
                if len(expected) > 1:
                    assert f'{len(expected)} selected' in label
                    if hidden:
                        assert f'{hidden} hidden' in label
                    else:
                        assert 'hidden' not in label
                else:
                    assert 'Selection' not in label
                menu.highlighted = menu.get_option_index(command)
                await pilot.press('enter')
                await pilot.pause()
                if command == 'create-downstream-model':
                    assert isinstance(app.screen, DbtCreateScreen)
                    body = app.screen.query_one('#dbt-create-body', TextArea).text
                    assert body.count('{{') == len(expected)
                    assert all('{{ ' + expr + ' }}' in body for expr in expected)
                else:
                    assert isinstance(app.screen, ExposureEditorScreen)
                    assert sorted(app.screen._deps) == sorted(expected)
                await pilot.press('escape')
                assert canvas.multi_selected == before and canvas.focused_key == fact

        # One hidden node, then multiple unrelated nodes, must not hijack Create.
        await check_create(["ref('fct_orders')"])
        canvas.toggle_multi_select(source)
        await check_create(["ref('fct_orders')"])
        canvas.toggle_multi_select(fact)
        deps = ["ref('fct_orders')", "ref('stg_orders')", "source('raw', 'orders')"]
        await check_create(deps, hidden=2)
        assert canvas.apply_selector('All')
        await check_create(deps)
        canvas.clear_multi_select()
        await check_create(["ref('fct_orders')"])
        canvas.toggle_multi_select(fact)
        await check_create(["ref('fct_orders')"])


@async_test
async def test_phase8_lineage_contextual_actions_rename_column_freshness_and_downstream_model(tmp_path, monkeypatch):
    from textual.widgets import TextArea
    from datapug_dbt.tui.dbt import DbtCreateScreen

    root = _continuity_project(tmp_path)
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))

    freshness_calls: list[str] = []

    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "data"))
    monkeypatch.setattr(app, "action_dbt_source_freshness", lambda *, select="": freshness_calls.append(select))

    async with app.run_test(size=(160, 54)) as pilot:
        app.open_dbt_file(str(root), "models/marts/fct_orders.sql")
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        graph = app.lineage.graph
        canvas = app.lineage.canvas
        assert graph is not None

        fct_key = next(k for k, n in graph.nodes.items() if n.display_name == "fct_orders")
        stg_key = next(k for k, n in graph.nodes.items() if n.display_name == "stg_orders")
        src_key = next(k for k, n in graph.nodes.items() if n.kind == "source")

        # 1. Source node offers Check Source Freshness scoped to exact source selector.
        src_target = build_graph_action_target(app, app.lineage, src_key)
        assert src_target is not None
        await choose_lineage_action(app, pilot, src_key, "source-freshness")
        assert freshness_calls == ["source:raw.orders"]

        # 2. Multi-selected upstream resources offer Create Downstream Model prefilled with exact refs;
        # actually create the file on disk and verify its generated SQL (plus reserved-keyword CTE quoting & stale-key filtering).
        canvas.focus_node(stg_key)
        await pilot.press("space")
        canvas.focus_node(fct_key)
        await pilot.press("space")
        canvas.multi_selected.add("model.demo.deleted_stale_node")
        await pilot.pause()
        await choose_lineage_action(app, pilot, fct_key, "group-create", "create-downstream-model")
        assert isinstance(app.screen, DbtCreateScreen)
        body = app.screen.query_one("#dbt-create-body", TextArea).text
        assert "{{ ref('stg_orders') }}" in body and "{{ ref('fct_orders') }}" in body
        app.screen.query_one("#dbt-create-path", Input).value = "models/marts/order_summary.sql"
        await pilot.pause()
        assert await pilot.click("#dbt-create-submit")
        await app.workers.wait_for_complete()
        await pilot.pause()
        created_path = root / "models/marts/order_summary.sql"
        assert created_path.is_file()
        created_sql = created_path.read_text(encoding="utf-8")
        assert "{{ ref('stg_orders') }}" in created_sql and "{{ ref('fct_orders') }}" in created_sql

        # Reserved SQL keyword model name gets a quoted CTE identifier.
        from datapug_dbt.tui.lineage_dispatch import _format_cte_alias
        assert _format_cte_alias("order") == '"order"'
        assert _format_cte_alias("select") == '"select"'
        assert _format_cte_alias("stg_orders") == "stg_orders"

        # 3. Focused column on SQL model offers Rename Column; remove dynamic_union so bindings are verifiable,
        # then preview AND apply reviewed column rename directly from Lineage!
        (root / "models/marts/dynamic_union.sql").unlink()
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        assert app.lineage.graph is not None
        canvas.focus_node(fct_key)
        canvas.selected_column = "amount"
        col_target = build_graph_action_target(app, app.lineage, fct_key)
        assert col_target is not None and col_target.column == "amount"
        await choose_lineage_action(app, pilot, fct_key, "group-manage", "rename-column")
        assert isinstance(app.screen, DbtRenameScreen)
        assert app.screen.column_name == "amount"
        app.screen.query_one("#dbt-rename-name", Input).value = "gross_amount"
        assert await pilot.click("#dbt-rename-submit")
        await app.screen.workers.wait_for_complete()
        await pilot.pause()
        diff_text = app.screen.query_one("#dbt-rename-diff", TextArea).text
        assert "gross_amount" in diff_text, str(app.screen.query_one("#dbt-message", Static).content)
        submit_btn = app.screen.query_one("#dbt-rename-submit", Button)
        assert str(submit_btn.label) == "Apply Rename" and not submit_btn.disabled
        assert await pilot.click("#dbt-rename-submit")
        await app.workers.wait_for_complete()
        await feedback_ready(app, pilot)
        assert "gross_amount" in (root / "models/marts/fct_orders.sql").read_text(encoding="utf-8")
        assert "gross_amount" in (root / "models/schema.yml").read_text(encoding="utf-8")
        assert "gross_amount" in (root / "tests/assert_positive_orders.sql").read_text(encoding="utf-8")
