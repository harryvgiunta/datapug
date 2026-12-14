"""Tests for model status badges across Schema Explorer, dbt Explorer, and Lineage,
plus custom non-HEAD working-tree baseline management."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import httpx
import yaml
from textual.widgets import Button, Checkbox, Input, Static, TabbedContent, TextArea, Tree

from datapug import dbt_run
from datapug.ai import client
from datapug.dbt_files import DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.diff_state import DiffMode, DiffStateManager
from datapug.lineage_diff import NodeDiffStatus, analyze_lineage_diff
from datapug.run_history import RunNode, RunRecord
from datapug.tui.app import DataPugApp
from datapug.tui.diff_view import BranchCompareScreen, UnifiedDiffBar
from datapug.tui.lineage_inspector import DbtLineage, LineageRow
from datapug.tui.session import Session
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_run import _artifacts, _event
from tests.test_dbt_workspace import tree_node
from tests.test_lineage_diff_and_selector import _git, _make_dbt_repo
from tests.test_native_tui import async_test
from tests.omp_test_support import finish_chat as finish, install_omp, script_steps
from tests.test_shadow_git import _snapshot_real_git
from tests.test_sqlite_project_schema import settle_catalog


def _make_sqlite_dbt_repo(root: Path) -> Path:
    """Real Git dbt repo backed by a real SQLite catalog with materialized tables."""
    repo = _make_dbt_repo(root)
    (repo / "dbt_project.yml").write_text(
        "name: shop\nversion: 1.0\nconfig-version: 2\nprofile: shop\n"
        "model-paths: [models]\nseed-paths: [seeds]\nsnapshot-paths: [snapshots]\n"
        "macro-paths: [macros]\ntest-paths: [tests]\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "profiles.yml").write_text(
        yaml.safe_dump({
            "shop": {
                "target": "dev",
                "outputs": {
                    "dev": {
                        "type": "sqlite",
                        "database": "shop",
                        "schema": "main",
                        "threads": 1,
                        "schemas_and_paths": {"main": "shop.sqlite3"},
                        "schema_directory": ".",
                    }
                },
            }
        }),
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text("shop.sqlite3\ntarget/\nlogs/\n", encoding="utf-8", newline="\n")
    with closing(sqlite3.connect(repo / "shop.sqlite3")) as con:
        con.execute("create table stg_orders (order_id integer, amount numeric, legacy_flag integer)")
        con.execute("create table fct_revenue (order_id integer, amount numeric)")
        con.execute("create table dim_rollup (order_id integer)")
        con.execute("create table stg_legacy (old_id integer)")
        con.commit()
    _git(repo, "add", "dbt_project.yml", "profiles.yml", ".gitignore")
    _git(repo, "commit", "-m", "configure sqlite catalog")
    return repo


def _app_for_repo(tmp_path: Path, repo: Path, *, auto_accept: bool = False) -> DataPugApp:
    session = Session(data_dir=tmp_path / "workspace", dbt_root=repo)
    session.update_settings(
        ai=client.AIConfig(base_url="http://localhost:9999/v1", model="test"),
        remember_ai_key=False,
        ai_auto_accept=auto_accept,
    )
    return DataPugApp(session)


def _schema_label(app: DataPugApp, table_name: str) -> str:
    from datapug.sql import relation_parts

    tree = app.query_one("#schema-tree", Tree)
    for node in tree.root.children:
        if isinstance(node.data, dict) and node.data.get("kind") == "dataset":
            name = str(node.data.get("name", ""))
            parts = relation_parts(name, dialect=app.session.dialect) or (name,)
            if parts[-1].casefold() == table_name.casefold():
                return node.label.plain
    raise AssertionError(f"Dataset {table_name!r} not found in #schema-tree")


def _dbt_file_label(app: DataPugApp, rel_path: str) -> str:
    tree = app.query_one("#dbt-tree", Tree)
    node = tree_node(tree.root, ("file", rel_path))
    assert node is not None, f"File {rel_path!r} not found in #dbt-tree"
    return node.label.plain


async def _wait_for_condition(pilot, predicate, *, timeout: float = 4.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for condition")
        await pilot.pause(0.05)


def test_shadow_git_and_diff_state_custom_working_tree_baseline(tmp_path):
    """Setting a custom non-HEAD working-tree baseline (e.g. main) keeps editing unlocked
    and diffs all branch + uncommitted working-tree changes against that baseline."""
    repo = _make_dbt_repo(tmp_path / "shop")
    cache = tmp_path / "cache"

    # Branch off main and commit modified, added, and deleted models on feature.
    _git(repo, "checkout", "-b", "feature")
    (repo / "models" / "staging" / "stg_orders.sql").write_text(
        "select\n  order_id,\n  amount,\n  'feat' as tag\nfrom {{ source('raw', 'orders') }}\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "models" / "staging" / "stg_payments.sql").write_text(
        "select 1 as payment_id from {{ source('raw', 'payments') }}\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "models" / "staging" / "stg_legacy.sql").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feature changes")

    # Add one uncommitted working-tree edit on feature.
    (repo / "models" / "marts" / "fct_revenue.sql").write_text(
        "select order_id, amount * 2 as amount from {{ ref('stg_orders') }}\n",
        encoding="utf-8",
        newline="\n",
    )

    before_git = _snapshot_real_git(repo)
    state = DiffStateManager(repo, cache_dir=cache)
    index = DbtIndex(DbtFiles(repo), {}, include_artifact=False)

    # Default HEAD baseline sees only the uncommitted edit.
    head_diffs = state.refresh()
    assert state.mode == DiffMode.GIT_DIFF
    assert state.mode_badge() == "GIT DIFF · HEAD → working tree"
    assert state.baseline_label() == ("HEAD", "working tree")
    assert set(head_diffs) == {"models/marts/fct_revenue.sql"}

    # Switching working-tree baseline to `main` stays editable and reveals all feature + uncommitted changes!
    label = state.set_working_baseline("main", three_dot=True)
    assert label == "main...working tree"
    assert state.mode == DiffMode.GIT_DIFF
    assert state.is_editable("models/staging/stg_orders.sql")
    assert state.mode_badge() == "GIT DIFF · main...working tree"
    assert state.baseline_label() == ("main", "working tree")
    assert state.short_baseline_label() == "Base: main"

    diffs = state.all_diffs()
    assert diffs["models/staging/stg_orders.sql"].status == "modified"
    assert diffs["models/staging/stg_payments.sql"].status == "added"
    assert diffs["models/staging/stg_legacy.sql"].status == "deleted"
    assert diffs["models/marts/fct_revenue.sql"].status == "modified"

    # Lineage impact also respects the custom baseline!
    report = analyze_lineage_diff(state, index=index)
    assert report.label == "main...working tree"
    assert report.base_ref == "main"
    by_name = {n.name: n for n in (*report.node_impacts.values(), *report.deleted_nodes)}
    assert by_name["stg_orders"].status == NodeDiffStatus.MODIFIED
    assert by_name["stg_payments"].status == NodeDiffStatus.ADDED
    assert by_name["stg_legacy"].status == NodeDiffStatus.DELETED
    assert by_name["dim_rollup"].status == NodeDiffStatus.DOWNSTREAM_IMPACTED

    # 2-dot direct baseline mode works too.
    label_2dot = state.set_working_baseline("main", three_dot=False)
    assert label_2dot == "main..working tree"
    assert state.mode_badge() == "GIT DIFF · main..working tree"

    # Resetting baseline back to HEAD restores default diff scope cleanly.
    state.reset_working_baseline()
    after_reset = state.refresh()
    assert state.mode_badge() == "GIT DIFF · HEAD → working tree"
    assert set(after_reset) == {"models/marts/fct_revenue.sql"}
    # Real git index & HEAD stayed completely untouched!
    assert _snapshot_real_git(repo) == before_git


@async_test
async def test_failed_run_badge_in_schema_dbt_explorer_and_lineage_clears_on_pass(tmp_path, monkeypatch):
    repo = _make_sqlite_dbt_repo(tmp_path / "shop")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(repo))

    def mock_run(node_specs, exit_code):
        async def execute(plan, args, events):
            _event(events, "MainReportVersion", "A001")
            _event(events, "AdapterRegistered", "E034")
            plan.artifact_dir.mkdir(parents=True, exist_ok=True)
            nodes = {}
            rows = []
            for spec, row in node_specs:
                nodes[spec["unique_id"]] = spec
                rows.append({"unique_id": spec["unique_id"], **row})
            manifest = {
                "metadata": {
                    "invocation_id": "00d8a188-2308-48cb-934a-59246a07bea7",
                    "dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json",
                    "project_name": "shop",
                    "adapter_type": "sqlite",
                },
                "nodes": nodes,
            }
            results = {
                "metadata": {
                    "invocation_id": "00d8a188-2308-48cb-934a-59246a07bea7",
                    "dbt_schema_version": "https://schemas.getdbt.com/dbt/run-results/v6.json",
                },
                "args": {
                    "profile": "shop",
                    "target": "dev",
                    "profiles_dir": str(plan.target.profiles_dir),
                    "which": plan.verb,
                },
                "results": rows,
            }
            (plan.artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (plan.artifact_dir / "run_results.json").write_text(json.dumps(results), encoding="utf-8")
            return exit_code

        monkeypatch.setattr(dbt_run, "_execute", execute)

    async def run_build(app):
        settings = app.session.dbt_target_settings(str(repo))
        app.runs.start(
            lambda _: dbt_run.prepare_dbt_run(str(repo), "", "", settings, "build", select="*"),
            label="Build selection",
            vars_override="",
            file_guard=None,
            expected=None,
        )
        await _wait_for_condition(pilot, lambda: not app.runs.busy, timeout=8.0)
        await settle_catalog(app, pilot)  # SQLite builds reload the schema even on failure.

    stg_spec = {
        "unique_id": "model.shop.stg_orders",
        "name": "stg_orders",
        "resource_type": "model",
        "package_name": "shop",
        "original_file_path": "models/staging/stg_orders.sql",
    }
    fct_spec = {
        "unique_id": "model.shop.fct_revenue",
        "name": "fct_revenue",
        "resource_type": "model",
        "package_name": "shop",
        "original_file_path": "models/marts/fct_revenue.sql",
    }

    app = _app_for_repo(tmp_path, repo)
    async with app.run_test(size=(155, 48)) as pilot:
        await settle_catalog(app, pilot)
        app.open_dbt_file(str(repo), "models/marts/fct_revenue.sql")
        await pilot.pause(0.4)
        await app.workers.wait_for_complete()
        await pilot.pause(0.2)

        # 1) Run fails on stg_orders, succeeds on fct_revenue.
        mock_run([(stg_spec, {"status": "error", "message": 'column "bad" does not exist'}),
                  (fct_spec, {"status": "success"})], exit_code=1)
        await run_build(app)

        # Schema Explorer shows [FAIL] on stg_orders and NOT on fct_revenue!
        assert "[FAIL]" in _schema_label(app, "stg_orders")
        assert "[FAIL]" not in _schema_label(app, "fct_revenue")

        # dbt Files Explorer shows [FAIL] on stg_orders.sql and NOT on fct_revenue.sql!
        assert "[FAIL]" in _dbt_file_label(app, "models/staging/stg_orders.sql")
        assert "[FAIL]" not in _dbt_file_label(app, "models/marts/fct_revenue.sql")

        # Lineage Canvas + Sidebar Inspector show [FAIL] / FAIL on stg_orders!
        app.lineage.open_graph()
        await pilot.pause(0.35)
        await app.workers.wait_for_complete()
        await pilot.pause(0.2)
        stg_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "stg_orders")
        assert app.lineage.canvas.model_badges.for_node(stg_key).failed
        inspector = app.query_one(DbtLineage)
        stg_rows = [r for r in inspector.query(LineageRow) if r.kind == "model" and "stg_orders" in r.label]
        assert stg_rows and "[FAIL]" in str(stg_rows[0].badges)
        frame = app.export_screenshot().replace("&#160;", " ")
        assert "FAIL" in frame

        # 2) A subsequent passing run that ONLY ran fct_revenue keeps [FAIL] on stg_orders!
        mock_run([(fct_spec, {"status": "success"})], exit_code=0)
        await run_build(app)
        assert "[FAIL]" in _schema_label(app, "stg_orders")
        assert app.lineage.canvas.model_badges.for_node(stg_key).failed

        # 3) A subsequent passing run of stg_orders clears [FAIL] everywhere!
        mock_run([(stg_spec, {"status": "success"})], exit_code=0)
        await run_build(app)
        assert "[FAIL]" not in _schema_label(app, "stg_orders")
        assert "[FAIL]" not in _dbt_file_label(app, "models/staging/stg_orders.sql")
        assert not app.lineage.canvas.model_badges.for_node(stg_key).failed


@async_test
async def test_pending_ai_review_badge_pre_apply_and_post_apply_across_views(tmp_path, monkeypatch):
    repo = _make_sqlite_dbt_repo(tmp_path / "shop")
    app = _app_for_repo(tmp_path, repo, auto_accept=False)

    ai_sql = (
        "select\n"
        "  order_id,\n"
        "  amount * 100 as amount_cents,\n"
        "  legacy_flag\n"
        "from {{ source('raw', 'orders') }}\n"
    )

    install_omp(
        app.session,
        script_steps([("write_file", {"path": "models/staging/stg_orders.sql", "content": ai_sql})], reply="Updated stg_orders."),
        config=None,
    )
    async with app.run_test(size=(155, 50)) as pilot:
        await settle_catalog(app, pilot)
        app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
        await pilot.pause(0.4)
        await app.workers.wait_for_complete()
        await pilot.pause(0.15)

        # Open Lineage once so graph is indexed, then switch back to SQL to run AI.
        app.lineage.open_graph()
        await _wait_for_condition(pilot, lambda: app.lineage.graph is not None)
        stg_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "stg_orders")
        app.lineage.show_sql()
        await pilot.pause()

        # Ask AI with auto_accept=False -> creates PRE-APPLY pending proposal.
        app.action_ai()
        await pilot.pause()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Convert amount to cents")
        app.ai_panel.action_send()
        await finish(app, pilot)

        # 1) Pre-Apply pending AI edit shows [AI] in Schema Explorer, dbt Files Explorer, Lineage Inspector & Canvas!
        assert "[AI]" in _schema_label(app, "stg_orders")
        assert "[AI]" not in _schema_label(app, "fct_revenue")
        assert "[AI]" in _dbt_file_label(app, "models/staging/stg_orders.sql")
        assert app.lineage.canvas.model_badges.for_node(stg_key).ai_pending
        title_text = str(app.query_one("#lineage-title", Static).content)
        assert "[AI]" in title_text

        # 2) Clicking manual Apply writes unlocked directly to GIT_DIFF -> [AI] clears and [GIT~] appears!
        assert await pilot.click(app.ai_panel.query_one("#ai-apply", Button))
        await pilot.pause(0.3)
        await app.workers.wait_for_complete()
        await pilot.pause(0.15)
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.GIT_DIFF
        assert "[AI]" not in _schema_label(app, "stg_orders") and "[GIT~]" in _schema_label(app, "stg_orders")
        assert "[AI]" not in _dbt_file_label(app, "models/staging/stg_orders.sql") and "[GIT~]" in _dbt_file_label(app, "models/staging/stg_orders.sql")

        # 3) Auto-accept writes automatically and enters post-Apply shadow-git AI_REVIEW -> [AI] badge active!
        app.session.update_settings(ai_auto_accept=True)
        ai_sql_v2 = ai_sql + "-- auto-accepted edit\n"
        install_omp(
            app.session,
            script_steps([("write_file", {"path": "models/staging/stg_orders.sql", "content": ai_sql_v2})], reply="Auto-updated stg_orders."),
            config=None,
        )
        app.ai_chats.providers_changed()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Annotate stg_orders")
        app.ai_panel.action_send()
        await finish(app, pilot)
        await pilot.pause(0.3)
        await app.workers.wait_for_complete()
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW
        assert "[AI]" in _schema_label(app, "stg_orders")
        assert "[AI]" in _dbt_file_label(app, "models/staging/stg_orders.sql")
        assert app.lineage.canvas.model_badges.for_node(stg_key).ai_pending

        # Check Lineage Canvas renders AI badge visibly.
        app.lineage.open_graph()
        await pilot.pause(0.35)
        frame = app.export_screenshot().replace("&#160;", " ")
        assert "[AI]" in frame or "AI" in frame
        app.lineage.show_sql()
        await pilot.pause()

        # 4) Accepting all AI edits transitions to GIT_DIFF -> [AI] clears and [GIT~] appears!
        assert await pilot.click("#diff-bulk")
        assert await pilot.click("#diff-accept-all")
        await pilot.pause(0.3)
        await app.workers.wait_for_complete()
        await pilot.pause(0.15)
        assert mgr.mode == DiffMode.GIT_DIFF
        schema_stg = _schema_label(app, "stg_orders")
        assert "[AI]" not in schema_stg and "[GIT~]" in schema_stg
        dbt_stg = _dbt_file_label(app, "models/staging/stg_orders.sql")
        assert "[AI]" not in dbt_stg and "[GIT~]" in dbt_stg
        assert not app.lineage.canvas.model_badges.for_node(stg_key).ai_pending
        assert app.lineage.canvas.model_badges.for_node(stg_key).git_status == "modified"


@async_test
async def test_lineage_accept_clears_only_published_model_with_companion_still_staged(tmp_path):
    repo = _make_sqlite_dbt_repo(tmp_path / "shop")
    app = _app_for_repo(tmp_path, repo)
    orders = "models/staging/stg_orders.sql"
    revenue = "models/marts/fct_revenue.sql"
    original = (repo / revenue).read_text()
    updated = (repo / orders).read_text() + "-- reviewed\n"
    install_omp(app.session, script_steps([
        ("write_file", {"path": orders, "content": updated}),
    ]), config=None)
    app.session.update_settings(ai_auto_accept=True)

    async with app.run_test(size=(160, 56)) as pilot:
        await settle_catalog(app, pilot)
        app.open_dbt_file(str(repo), orders)
        app.action_ai()
        await pilot.pause()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Annotate staging")
        app.ai_panel.action_send()
        await finish(app, pilot)
        assert (repo / orders).read_text() == updated
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.AI_REVIEW and mgr.is_locked(orders)

        app.session.update_settings(ai_auto_accept=False)
        install_omp(app.session, script_steps([
            ("write_file", {"path": revenue, "content": original + "-- staged\n"}),
        ]), config=None)
        app.ai_chats.providers_changed()
        app.ai_panel.query_one("#ai-input", TextArea).load_text("Annotate revenue")
        app.ai_panel.action_send()
        await finish(app, pilot)
        chat = app.ai_panel.chat
        assert chat is not None and set(chat.file_patches()) == {revenue}
        assert not mgr.is_locked(revenue)

        app.ai_panel.action_close()
        app.lineage.open_graph()
        await _wait_for_condition(pilot, lambda: app.lineage.current and app.lineage.graph is not None)
        keys = {node.path: key for key, node in app.lineage.graph.nodes.items()}
        await _wait_for_condition(pilot, lambda: app.lineage.ai_file_diff(keys[orders]) is not None)
        canvas = app.lineage.canvas
        for path in (orders, revenue):
            assert canvas.model_badges.for_node(keys[path]).ai_pending
            assert "[AI]" in _dbt_file_label(app, path)
            assert "[AI]" in _schema_label(app, Path(path).stem)

        app.lineage.show_node(keys[orders])
        await pilot.pause()
        assert await pilot.click("#lineage-show-apply")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert not mgr.is_locked(orders) and set(app.pending_edits.lineage_patches()) == {revenue}
        assert not canvas.model_badges.for_node(keys[orders]).ai_pending
        assert "[AI]" not in _dbt_file_label(app, orders)
        assert "[AI]" not in _schema_label(app, "stg_orders")
        assert canvas.model_badges.for_node(keys[revenue]).ai_pending
        assert "[AI]" in _dbt_file_label(app, revenue)
        assert "[AI]" in _schema_label(app, "fct_revenue")
        assert (repo / revenue).read_text() == original and not app.session.history


@async_test
async def test_git_diff_custom_baseline_and_branch_compare_badges_and_ui_management(tmp_path):
    repo = _make_sqlite_dbt_repo(tmp_path / "shop")
    # Create feature branch with committed edit to stg_orders.sql (clean working tree vs HEAD!).
    _git(repo, "checkout", "-b", "feature")
    (repo / "models" / "staging" / "stg_orders.sql").write_text(
        "select\n  order_id,\n  amount * 1.1 as amount_gross\nfrom {{ source('raw', 'orders') }}\n",
        encoding="utf-8",
        newline="\n",
    )
    _git(repo, "add", "models/staging/stg_orders.sql")
    _git(repo, "commit", "-m", "update stg_orders on feature")

    app = _app_for_repo(tmp_path, repo, auto_accept=False)
    # Seed a historical failure on stg_orders to also test simultaneous badges ([FAIL] + [GIT~]/[BR~])!
    rev = DbtFiles(repo).read("models/staging/stg_orders.sql").revision
    app.runs.store.save(RunRecord(
        "fail-hist",
        app.session.source_key(),
        str(repo),
        "Build",
        "shop / dev",
        1700000000.0,
        status="failed",
        finished=1700000002.0,
        exit_code=1,
        nodes={
            "model.shop.stg_orders": RunNode(
                "model.shop.stg_orders", "error", "Column not found.", "models/staging/stg_orders.sql", 0, rev,
            )
        },
        file="models/staging/stg_orders.sql",
    ))

    async with app.run_test(size=(155, 50)) as pilot:
        await settle_catalog(app, pilot)
        app.open_dbt_file(str(repo), "models/staging/stg_orders.sql")
        await pilot.pause(0.4)
        await app.workers.wait_for_complete()
        await pilot.pause(0.2)

        # Ensure Schema tab is active and baseline controls are visible.
        schema_btn = app.query_one("#schema-diff-baseline", Button)
        dbt_btn = app.query_one("#dbt-diff-baseline", Button)
        assert schema_btn.display and str(schema_btn.label) == "Base: HEAD"
        assert dbt_btn.display and str(dbt_btn.label) == "Base: HEAD"

        # Clean vs HEAD -> stg_orders has [FAIL] from saved run history, but NO git diff badge yet.
        assert "[FAIL]" in _schema_label(app, "stg_orders")
        assert "[GIT" not in _schema_label(app, "stg_orders")
        assert "[BR" not in _schema_label(app, "stg_orders")

        # 1) Click #schema-diff-baseline -> set editable working-tree baseline to `main`!
        app.query_one("#explorer-tabs", TabbedContent).active = "tab-schema"
        await pilot.pause()
        assert await pilot.click(schema_btn)
        await pilot.pause()
        assert isinstance(app.screen, BranchCompareScreen)
        app.screen.query_one("#compare-base", Input).value = "main"
        assert await pilot.click("#compare-set-baseline")
        await pilot.pause(0.35)
        await app.workers.wait_for_complete()
        await pilot.pause(0.2)

        # Editable GIT_DIFF mode against `main`: both [FAIL] AND [GIT~] appear simultaneously!
        mgr = app.diff_controller.active_manager()
        assert mgr is not None and mgr.mode == DiffMode.GIT_DIFF and mgr.base_ref == "main"
        assert not app.editor.diff_lock_reason
        assert str(schema_btn.label) == "Base: main"
        assert str(dbt_btn.label) == "Base: main"
        bar = app.query_one(UnifiedDiffBar)
        assert bar.display
        assert "main...working tree" in str(bar.query_one("#diff-mode-badge", Static).content)
        assert bar.query_one("#diff-switch-refs", Button).display

        stg_schema = _schema_label(app, "stg_orders")
        assert "[FAIL]" in stg_schema and "[GIT~]" in stg_schema
        assert "[GIT!]" in _schema_label(app, "fct_revenue")
        stg_dbt = _dbt_file_label(app, "models/staging/stg_orders.sql")
        assert "[FAIL]" in stg_dbt and "[GIT~]" in stg_dbt

        # Open Lineage Canvas and verify custom baseline + simultaneous badges!
        app.lineage.open_graph()
        await pilot.pause(0.35)
        await app.workers.wait_for_complete()
        await pilot.pause(0.2)
        lineage_badge = str(app.query_one("#lineage-diff-badge", Static).content)
        assert "GIT DIFF · main...working tree" in lineage_badge
        stg_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "stg_orders")
        fct_key = next(k for k, n in app.lineage.graph.nodes.items() if n.display_name == "fct_revenue")
        stg_b = app.lineage.canvas.model_badges.for_node(stg_key)
        assert stg_b.failed and stg_b.git_status == "modified" and stg_b.git_baseline == "main"
        assert app.lineage.canvas.model_badges.for_node(fct_key).git_status == "impacted"
        frame = app.export_screenshot().replace("&#160;", " ")
        assert "FAIL" in frame and ("MODIFIED" in frame or "[~]" in frame)

        # 2) Switch to Branch / Tree Compare (`main...feature`) -> distinct [BR~] / [BR!] badges!
        assert await pilot.click("#lineage-compare-switch")
        await pilot.pause()
        assert isinstance(app.screen, BranchCompareScreen)
        app.screen.query_one("#compare-base", Input).value = "main"
        app.screen.query_one("#compare-target", Input).value = "feature"
        assert await pilot.click("#compare-submit")
        await pilot.pause(0.35)
        await app.workers.wait_for_complete()
        await pilot.pause(0.2)

        assert mgr.mode == DiffMode.BRANCH_COMPARE
        assert str(schema_btn.label) == "Compare: main...feature"
        assert str(dbt_btn.label) == "Compare: main...feature"
        stg_schema_br = _schema_label(app, "stg_orders")
        assert "[FAIL]" in stg_schema_br and "[BR~]" in stg_schema_br
        assert "[BR!]" in _schema_label(app, "fct_revenue")
        assert "[BR~]" in _dbt_file_label(app, "models/staging/stg_orders.sql")
        assert app.lineage.canvas.model_badges.for_node(stg_key).branch_status == "modified"
        assert app.lineage.canvas.model_badges.for_node(fct_key).branch_status == "impacted"
        br_frame = app.export_screenshot().replace("&#160;", " ")
        assert "BR MODIFIED" in br_frame or "[BR~]" in br_frame

        # 3) Reset back to Local (HEAD) -> clears custom baseline & branch badges!
        app.lineage.show_sql()
        await pilot.pause()
        assert await pilot.click(schema_btn)
        await pilot.pause()
        assert isinstance(app.screen, BranchCompareScreen)
        assert await pilot.click("#compare-local")
        await pilot.pause(0.35)
        await app.workers.wait_for_complete()
        await pilot.pause(0.2)

        assert mgr.mode == DiffMode.GIT_DIFF and mgr.base_ref == "HEAD"
        assert str(schema_btn.label) == "Base: HEAD"
        assert "[BR" not in _schema_label(app, "stg_orders")
        assert "[GIT" not in _schema_label(app, "stg_orders")
        assert "[FAIL]" in _schema_label(app, "stg_orders")

        # 4) Disabling dbt hides baseline controls and clears model badges!
        app.set_dbt_enabled(False)
        await pilot.pause(0.2)
        assert not schema_btn.display
        assert not app.model_badges.enabled
        assert all(
            "[FAIL]" not in node.label.plain and "[GIT" not in node.label.plain and "[BR" not in node.label.plain
            for node in app.query_one("#schema-tree", Tree).root.children
        )


@async_test
async def test_native_source_schema_badges_strip_cleanly_when_dbt_disabled_and_base_pick_works(
    tmp_path, d1_source, d1_harness
):
    repo = _make_dbt_repo(tmp_path / "shop")
    # Add a model matching D1's existing `records` table, commit it, then modify it locally.
    records_sql = repo / "models" / "staging" / "records.sql"
    records_sql.write_text("select id, label from raw_records\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "models/staging/records.sql")
    _git(repo, "commit", "-m", "add records model")
    records_sql.write_text("select id, upper(label) as label from raw_records\n", encoding="utf-8", newline="\n")

    session = Session({d1_source.id: d1_source}, data_dir=tmp_path / "workspace")
    app = DataPugApp(session)
    async with app.run_test(size=(150, 48)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(repo))
        await _wait_for_condition(pilot, lambda: "[GIT~]" in _schema_label(app, "records"))

        schema_btn = app.query_one("#schema-diff-baseline", Button)
        assert schema_btn.display
        assert "[GIT~]" in _schema_label(app, "records")

        # Quick-pick base ref populates #compare-base in BranchCompareScreen.
        assert await pilot.click(schema_btn)
        await pilot.pause()
        assert isinstance(app.screen, BranchCompareScreen)
        from textual.widgets import Select

        base_picker = app.screen.query_one("#compare-pick-base", Select)
        base_picker.value = "main"
        await pilot.pause()
        assert app.screen.query_one("#compare-base", Input).value == "main"
        await pilot.press("escape")
        await pilot.pause()

        # Disabling dbt keeps D1's records table in Schema Explorer, hides baseline button, and strips [GIT~]!
        assert app.set_dbt_enabled(False)
        await pilot.pause(0.2)
        assert not schema_btn.display
        assert "[GIT" not in _schema_label(app, "records")

