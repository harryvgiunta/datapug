"""Reviewing a dbt selection and installing packages from the actual workspace."""
import asyncio
import json
from unittest.mock import AsyncMock

from textual.widgets import Button, Input, OptionList, Static, Switch, TextArea, Tree

from datapug_dbt import dbt_run
from datapug_dbt.dbt_docs import DbtDocs
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DbtCreateScreen, DbtDepsScreen, DbtPortScreen, DbtRunOptionsForm
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_run import _event
from tests.test_dbt_workspace import open_home, select, tree_node, workspace
from tests.test_execution_destinations import sqlite_project as sqlite_project
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action


async def choose_project_item(app, pilot, key):
    menu = app.screen.query_one("#query-action-list", OptionList)
    assert not menu.get_option(key).disabled
    menu.highlighted = menu.get_option_index(key)
    await pilot.press("enter")


@async_test
async def test_readme_actions_open_project_dialogs_without_execution(sqlite_project, monkeypatch):
    execute, serve = AsyncMock(), AsyncMock()
    monkeypatch.setattr(dbt_run, "_execute", execute)
    monkeypatch.setattr(DbtDocs, "start", serve)
    app = DataPugApp(Session(dbt_root=sqlite_project))
    async with app.run_test(size=(120, 44)) as pilot:
        await app.workers.wait_for_complete()
        tree = app.query_one("#dbt-tree", Tree)
        actions = tree_node(tree.root, "actions")
        actions.expand()
        tree_labels = [node.label.plain for node in actions.children]
        assert tree_labels == sorted(tree_labels, key=str.casefold)
        await select(tree, pilot, ("file", "README.md"))
        page = app._document_identity
        assert await pilot.click("#query-actions")
        menu = app.screen.query_one("#query-action-list", OptionList)
        assert {o.id for o in menu.options}.isdisjoint({"run-statement", "import-plan", "reconnect-source", "dbt-rename-model"})
        await pilot.press("escape")

        await choose_action(app, pilot, "dbt-project-actions")
        project_labels = [str(option.prompt) for option in app.screen.query_one(OptionList).options]
        assert project_labels == sorted(project_labels, key=str.casefold)
        await choose_project_item(app, pilot, "new-model")
        assert await pilot.click("#dbt-model-manual")
        assert isinstance(app.screen, DbtCreateScreen)
        app.screen.query_one("#dbt-create-path", Input).value = "cancelled"
        assert await pilot.click("#dbt-close")
        await choose_action(app, pilot, "dbt-project-actions")
        await choose_project_item(app, pilot, "docs")
        assert isinstance(app.screen, DbtPortScreen)
        port = app.screen.query_one("#dbt-docs-port", Input)
        port.value = "65536"
        port.focus()
        await pilot.press("enter")
        assert str(app.screen.query_one("#dbt-message", Static).content) == "Choose a port between 1 and 65535."
        assert app.screen.query_one("#dbt-docs-port") is port and port.value == "65536"
        await pilot.press("escape")

        put(sqlite_project, "README.md", "Updated on disk\n")
        await choose_action(app, pilot, "dbt-reload-file")
        assert app._document_identity == page and app.editor.text == "Updated on disk\n"
        assert not (sqlite_project / "models/cancelled.sql").exists() and not app.session.history
        execute.assert_not_awaited()
        serve.assert_not_awaited()


@async_test
async def test_project_action_menu_does_not_follow_a_relinked_home(tmp_path):
    root = project(tmp_path)
    put(root, "README.md", "Original project\n")
    other = tmp_path / "other"
    other.mkdir()
    replacement = project(other)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(120, 44)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", "README.md"))
        await choose_action(app, pilot, "dbt-project-actions")
        assert app._dbt_workspace_settings(dbt_project_dir=str(replacement))
        await choose_project_item(app, pilot, "new-file")
        assert app.screen is app.screen_stack[0] and app.editor.text == "Original project\n"
        assert await pilot.click("#query-actions")
        menu = app.screen.query_one("#query-action-list", OptionList)
        assert {o.id for o in menu.options}.isdisjoint({"dbt-project-actions", "dbt-project-tools", "dbt-reload-file"})
        await pilot.press("escape")


@async_test
async def test_selection_preview_copy_approve_and_rerun(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "demo"})
    put(root, "profiles.yml", "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, dbname: analytics, schema: stage}\n")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    put(root, "selectors.yml", "selectors:\n  - name: nightly\n    definition: tag:daily\n")
    put(root, "snapshot/manifest.json", json.dumps({"metadata": {"dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"}, "nodes": {}}))
    calls = []
    delayed, listed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def execute(run, args, events):
        calls.append((events.verb, args))
        _event(events, "MainReportVersion", "A001")
        if events.verb == "list":
            _event(events, "PrintEvent", "Z052", msg=json.dumps({"unique_id": "model.demo.sales"}))
            if delayed.is_set():
                listed.set()
                await release.wait()
        return 0

    monkeypatch.setattr(dbt_run, "_execute", execute)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(134, 54)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("action", "selection"))
        screen = app.runs_panel.query_one(DbtRunOptionsForm)
        assert screen.is_on_screen and app.screen is app.screen_stack[0] and not calls
        screen.query_one("#dbt-run-options-select", Input).value = "tag:daily --full-refresh"
        assert await pilot.click("#dbt-run-options-preview")
        await app.workers.wait_for_complete()
        assert "selection tokens" in str(screen.query_one("#dbt-message", Static).content) and not calls
        screen.query_one("#dbt-run-options-select", Input).value = "state:modified+ tag:daily"
        screen.query_one("#dbt-run-options-exclude", Input).value = "tag:slow"
        screen.query_one("#dbt-run-options-state", Input).value = "snapshot"
        screen.query_one("#dbt-run-options-defer", Switch).value = True
        screen.query_one(TextArea).load_text("{private: dont-copy-me}")
        assert await pilot.click("#dbt-run-options-preview")
        await app.workers.wait_for_complete()
        await pilot.pause()  # The reviewed node list replaces the fields and repositions Copy and Run.
        assert [verb for verb, _ in calls] == ["list"], str(screen.query_one("#dbt-message", Static).content)
        assert screen.query_one("#dbt-run-options-nodes", OptionList).option_count == 1
        summary = str(screen.query_one("#dbt-run-options-summary", Static).content)
        assert "state:modified+ tag:daily" in summary and "schema stage" in summary
        assert await pilot.click("#dbt-run-options-copy")
        assert "--defer" in app.clipboard and "tag:slow" in app.clipboard and "dont-copy-me" not in app.clipboard
        assert "omitted" in str(screen.query_one("#dbt-message", Static).content)
        assert await pilot.click("#dbt-run-options-run")
        await app.workers.wait_for_complete()
        assert [verb for verb, _ in calls] == ["list", "build"]
        first = app.runs.records[0]
        assert await pilot.click("#runs-rerun")
        await app.workers.wait_for_complete()
        assert app.runs.records[0].id != first.id
        assert calls[1] == calls[2]
        await select(tree, pilot, ("action", "selection"))
        screen = app.runs_panel.query_one(DbtRunOptionsForm)
        named = screen.query_one("#dbt-run-options-selector", Input)
        assert named.value == "" and not named.disabled
        assert await pilot.click(named)
        await pilot.press(*"nightly")
        assert "dbt build --selector nightly" in str(screen.query_one("#dbt-run-options-plan", Static).content)
        assert await pilot.click("#dbt-run-options-preview")
        await app.workers.wait_for_complete()
        args = calls[-1][1]
        assert args[args.index("--selector") + 1] == "nightly" and "--select" not in args and calls[-1][0] == "list"
        assert await pilot.click("#dbt-run-options-edit")
        assert screen.reviewed is None and not screen.query_one("#dbt-run-options-run", Button).display
        named.value = ""
        screen.query_one("#dbt-run-options-select", Input).value = "+tag:daily"
        await pilot.pause()
        assert "dbt build --select +tag:daily" in str(screen.query_one("#dbt-run-options-plan", Static).content)
        delayed.set()
        assert await pilot.click("#dbt-run-options-preview")
        await asyncio.wait_for(listed.wait(), 5)
        try:
            assert await pilot.click("#dbt-close")
        finally:
            release.set()
        await app.workers.wait_for_complete()
        args = calls[-1][1]
        assert args[args.index("--select") + 1] == "+tag:daily" and "--selector" not in args
        assert not app.runs_panel.query(DbtRunOptionsForm)
        assert len(calls) == 5 and len(app.runs.records) == 2 and not app.session.history


@async_test
async def test_changed_named_selector_blocks_preview_approval_and_rerun(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "demo"})
    put(root, "profiles.yml", "demo: {target: dev, outputs: {dev: {type: postgres, dbname: analytics, schema: stage}}}\n")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    selectors = put(root, "selectors.yml", "selectors: [{name: nightly, definition: 'tag:first'}]\n")
    calls = []

    async def execute(run, args, events):
        calls.append(events.verb)
        _event(events, "MainReportVersion", "A001")
        if events.verb == "list":
            _event(events, "PrintEvent", "Z052", msg=json.dumps({"unique_id": "model.demo.sales"}))
        return 0

    monkeypatch.setattr(dbt_run, "_execute", execute)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(134, 54)) as pilot:
        await open_home(app, pilot, root)

        async def preview():
            app.action_dbt_selection()
            await pilot.pause()
            form = app.runs_panel.query_one(DbtRunOptionsForm)
            form.query_one("#dbt-run-options-selector", Input).value = "nightly"
            assert await pilot.click("#dbt-run-options-preview")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not form.query_one("#dbt-run-options-run", Button).disabled

        await preview()
        selectors.write_text("selectors: [{name: nightly, definition: 'tag:other'}]\n")
        assert await pilot.click("#dbt-run-options-run")
        await app.workers.wait_for_complete()
        assert calls == ["list"] and app.runs.records[0].status == "failed"

        await preview()
        assert await pilot.click("#dbt-run-options-run")
        await app.workers.wait_for_complete()
        assert calls == ["list", "list", "build"] and app.runs.records[0].status == "success"
        selectors.write_text("selectors: [{name: nightly, definition: 'tag:third'}]\n")
        assert await pilot.click("#runs-rerun")
        await app.workers.wait_for_complete()
        assert calls == ["list", "list", "build"] and app.runs.records[0].status == "failed"


@async_test
async def test_lineage_scope_beyond_display_limit_highlights_and_blocks_late_dirty_model(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "demo"})
    put(root, "profiles.yml", "demo: {target: dev, outputs: {dev: {type: postgres, dbname: analytics, schema: stage}}}\n")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    put(root, "models/late.sql", "select 1 as id\n")
    put(root, "models/omitted.sql", "select * from {{ ref('late') }}\n")
    put(root, "tests/indirect.sql", "select * from {{ ref('late') }} where id is null\n")
    direct = tuple(f"model.demo.m{i}" for i in range(500)) + ("model.demo.late", "test.demo.direct")
    indirect = "test.demo.indirect"
    omitted = "model.demo.omitted"
    calls = []

    async def execute(run, args, events):
        calls.append(events.verb)
        _event(events, "MainReportVersion", "A001")
        if events.verb == "list":
            ids = direct if run.indirect_selection == "empty" else (*direct, indirect)
            if not run.exclude:
                ids = (*ids, omitted)
            for uid in ids:
                _event(events, "PrintEvent", "Z052", msg=json.dumps({"unique_id": uid}))
        return 0

    monkeypatch.setattr(dbt_run, "_execute", execute)
    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "data"))
    async with app.run_test(size=(160, 54)) as pilot:
        app.open_dbt_file(str(root), "models/late.sql")
        await pilot.pause()
        # Force a real disk conflict so the idle save cannot clear this draft during dbt ls.
        late = put(root, "models/late.sql", "select 3 as id\n")
        app.editor.load_text("select 2 as id\n")
        await pilot.press("alt+l")
        await feedback_ready(app, pilot)
        graph = app.lineage.graph
        assert graph is not None
        late_key = next(k for k, n in graph.nodes.items() if n.path == "models/late.sql")
        app.lineage.canvas.focus_node(late_key)
        app.lineage.open_execution_scope()
        await pilot.pause()
        app.screen.query_one("#scope-exclude", Input).value = "omitted"
        await pilot.pause()
        assert await pilot.click("#scope-resolve")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "model.demo.late" not in app.screen.query_one("#scope-preview", TextArea).text.split("Selected (")[-1]
        assert app.editor.text == "select 2 as id\n" and late.read_text() == "select 3 as id\n"
        assert await pilot.click("#scope-run")
        await pilot.pause()
        await app.workers.wait_for_complete()
        scope = app.lineage.canvas.execution_scope
        assert scope is not None and scope.selected_unique_ids == (*direct, indirect)
        assert scope.total_selected == len(scope.selected_unique_ids) and late_key in scope.selected_keys
        assert scope.excluded_unique_ids == (omitted,) and scope.indirect_test_ids == (indirect,)
        assert {graph.node(k).path for k in scope.excluded_keys} == {"models/omitted.sql"}
        assert {graph.node(k).path for k in scope.indirect_test_keys} == {"tests/indirect.sql"}
        assert calls == ["list", "list", "list"] and not app.runs.records
        assert "Save modified drafts" in str(app.query_one("#status", Static).content)


@async_test
async def test_deps_confirmation_and_cancel_without_profiles(tmp_path, monkeypatch):
    root = project(tmp_path)
    calls = []

    async def execute(run, args, events):
        calls.append(args)
        await asyncio.Event().wait()

    monkeypatch.setattr(dbt_run, "_execute", execute)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(120, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("action", "deps"))
        assert isinstance(app.screen, DbtDepsScreen) and not calls
        assert await pilot.click("#dbt-close")
        assert not calls and not (root / "dbt_packages").exists()
        app._dispatch_command("dbt-deps")
        await pilot.pause()
        assert isinstance(app.screen, DbtDepsScreen) and not calls
        assert await pilot.click("#dbt-deps-install")
        async with asyncio.timeout(5):
            while not calls:
                await pilot.pause()
        assert "deps" in calls[0] and "--profile" not in calls[0]
        await pilot.press("f8")
        async with asyncio.timeout(5):
            while "cancelled" not in str(app.screen.query_one("#dbt-message", Static).content):
                await pilot.pause()
        assert len(calls) == 1 and not app.session.history
