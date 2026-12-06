"""Generated project/explorer actions on the current workspace and file revision."""
from textual.widgets import Button, OptionList, Static, TabbedContent, TextArea, Tree

from datapug.tui.app import DataPugApp
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.test_dbt_commands_tui import choose_project_item
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import tree_node
from tests.test_native_tui import async_test
from tests.test_query_grid_contracts import SqlGate
from tests.toolbar_support import choose_action


@async_test
async def test_project_menu_disables_workspace_commands_but_reads_runs_during_query(tmp_path, d1_source, d1_harness):
    root = project(tmp_path)
    app = DataPugApp(Session({d1_source.id: d1_source}))
    sql = "SELECT query_gate(17) AS result"
    gate = SqlGate(d1_harness)
    async with app.run_test(size=(145, 50)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
        await app.workers.wait_for_complete()
        app.editor.load_text(sql)
        with gate:
            await pilot.press("ctrl+shift+f5")
            await gate.wait()
            await choose_action(app, pilot, "dbt-project-actions")
            menu = app.screen.query_one("#query-action-list", OptionList)
            assert {o.id for o in menu.options if o.disabled} == {
                "dbt-home", "new-file", "new-model", "test", "dbt-move-model", "vars", "format-project",
                "document-project", "lineage", "compile-project", "debug", "deps", "docs", "stop-docs",
            }
            assert menu.get_option("results").disabled is False
            await choose_project_item(app, pilot, "results")
            assert app.runs_panel.is_on_screen and str(app.query_one("#runs-summary", Static).content) == "No runs in this project."
        await app.workers.wait_for_complete()
        assert app.query_one("#results-table", ResultsTable).raw_rows == ((17,),)
        assert [e.doc for e in app.session.history] == [sql] and not app.runs.records


@async_test
async def test_yaml_tree_removal_refuses_root_and_requires_explicit_commit(tmp_path):
    root = project(tmp_path)
    original = "# preserve header\nkeep: retained\nremove_me:\n  - first\n  - second\n"
    path = "models/metadata.yml"
    file = put(root, path, original)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 50)) as pilot:
        app.open_dbt_file(str(root), path)
        await choose_action(app, pilot, "yaml-toggle")
        tree = app.query_one("#yaml-tree", Tree)
        tree.move_cursor(tree.root)
        tree.focus()
        await pilot.press("delete")
        assert app.query_one("#yaml-remove", Button).disabled and not app.query_one("#yaml-removal").display
        tree.move_cursor(tree_node(tree.root, ("remove_me",)))
        await pilot.press("delete")
        assert app.query_one("#yaml-keep", Button).has_focus
        await pilot.press("escape")
        assert tree.has_focus and app.editor.text == file.read_text() == original
        await pilot.press("delete")
        assert await pilot.click("#yaml-confirm")
        await choose_action(app, pilot, "yaml-toggle")
        assert app.editor.text == "# preserve header\nkeep: retained\n"
        await choose_action(app, pilot, "dbt-close-file")
        assert file.read_text() == "# preserve header\nkeep: retained\n" and not app.session.history


@async_test
async def test_git_actions_preview_stays_metadata_only_for_private_file(tmp_path, repo):
    directory, git = repo
    root = project(directory)
    path = put(root, "models/keep.sql", "select 31")
    marker = "private-marker-not-for-diff"
    private = put(root, "profiles.yml", "# previous local config\n")
    git("add", ".")
    git("commit", "-qm", "base")
    private.write_text("# " + marker + "\n")
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 50)) as pilot:
        app.open_dbt_file(str(root), "models/keep.sql")
        await app.workers.wait_for_complete()
        await choose_action(app, pilot, "git-status")
        await app.workers.wait_for_complete()
        changes = app.screen.query_one("#git-changes", OptionList)
        row, = changes.options
        assert str(row.prompt) == "Working tree: modified  project/profiles.yml"
        changes.highlighted = 0
        changes.focus()
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        diff = app.screen.query_one("#dbt-diff-text", TextArea)
        assert diff.read_only and "Metadata only" in diff.text and marker not in diff.text
        await pilot.press("escape", "escape")
        assert app.editor.text == path.read_text() == "select 31" and not app.session.history
        assert git("branch", "--show-current").strip() == b"trunk"


@async_test
async def test_schema_column_selection_cannot_edit_linked_read_only_draft(tmp_path, sources):
    root = project(tmp_path)
    model = put(root, "models/keep.sql", "select 32")
    app = DataPugApp(Session(sources))
    async with app.run_test(size=(135, 46)) as pilot:
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
        app.open_dbt_file(str(root), "models/keep.sql")
        await app.workers.wait_for_complete()
        assert app.set_dbt_enabled(False) and app.editor.read_only
        tab = app.query_one("#explorer-tabs", TabbedContent).get_tab("tab-schema")
        assert await pilot.click(tab)
        tree = app.query_one("#schema-tree", Tree)
        data = next(n for n in tree.root.children if n.label.plain.startswith("data"))
        tree.focus()
        tree.move_cursor(data)
        await pilot.press("enter")
        field = next(n for n in data.children if n.label.plain.startswith("label"))
        tree.move_cursor(field)
        await pilot.press("enter")
        assert tree.has_focus and app.editor.text == model.read_text() == "select 32"
        await pilot.press("space")
        await app.workers.wait_for_complete()
        note = field.children[-1]
        assert "distinct values" in note.label.plain
        tree.move_cursor(note)
        await pilot.press("enter")
        assert tree.has_focus and app.editor.text == "select 32" and not app.session.history


@async_test
async def test_tree_only_actions_preserve_unlinked_draft_and_refresh_external_file(tmp_path):
    root = project(tmp_path)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(145, 50)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.press("ctrl+n")
        draft = "select 998"
        app.editor.load_text(draft)
        app.show_dbt_explorer()
        await pilot.pause()
        workspace = app.screen
        tree = app.query_one("#dbt-tree", Tree)
        actions = tree_node(tree.root, "actions")
        actions.expand()
        await pilot.pause()

        async def pick(key):
            node = tree_node(actions, ("action", key))
            tree.focus()
            tree.move_cursor(node)
            await pilot.pause()
            assert tree.has_focus and tree.cursor_node is node
            await pilot.press("enter")

        for key, refusal in (("test", "No dbt models found"), ("unit-test", "Open a SQL model"),
                             ("run-unit-test", "Open a model from this workspace"), ("rename", None), ("reload", None)):
            await pick(key)
            assert app.screen is workspace and app.editor.text == draft and not app.runs.records, key
            if refusal:
                assert refusal in str(app.query_one("#status", Static).content)
        await pick("selection")
        assert app.query_one("#dbt-run-options-select").has_focus
        await pilot.press("escape")
        assert not app.query("#dbt-run-options") and not app.runs.records
        await choose_action(app, pilot, "dbt-project-actions")
        await choose_project_item(app, pilot, "stop-docs")
        await app.workers.wait_for_complete()
        assert str(app.query_one("#status", Static).content) == "dbt documentation stopped"
        path = "models/later.sql"
        put(root, path, "select 83 as later")
        assert tree_node(tree.root, ("file", path)) is None
        assert await pilot.click("#dbt-refresh")
        await app.workers.wait_for_complete()
        later = tree_node(tree.root, ("file", path))
        assert later is not None and tree_node(tree.root, "actions").is_expanded
        later.parent.expand()
        await pilot.pause()
        tree.focus()
        tree.move_cursor(later)
        await pilot.press("enter")
        assert app.editor.text == "select 83 as later" and not app.session.history


@async_test
async def test_manifest_recovery_compile_needs_approval_and_refresh_rereads_files(tmp_path, monkeypatch):
    import asyncio

    from datapug.dbt_run import prepare_dbt_run
    from tests.test_problems_workflow import click_problem

    root = project(tmp_path, extra={"profile": "demo", "config-version": 2, "version": "1.0.0"})
    put(root, "profiles.yml", "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, dbname: warehouse, "
        "host: 127.0.0.1, port: 1, user: unused, password: unused, threads: 1, schema: dev_schema}\n")
    monkeypatch.setenv("DBT_POPULATE_CACHE", "false")
    artifact = put(root, "target/manifest.json", "{broken")
    path = "models/base.sql"
    sql = "select 42 as n"
    model = put(root, path, sql)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(130, 48)) as pilot:
        app.open_dbt_file(str(root), path)
        await choose_action(app, pilot, "problems")
        listing = app.query_one("#problems-output-list", OptionList)
        async with asyncio.timeout(5):
            while not any("manifest.json" in str(row.prompt) for row in listing.options):
                await pilot.pause()
        await click_problem(pilot, listing, "manifest.json")
        assert await pilot.click("#problem-compile")
        approval = app.screen.query_one("#dbt-approve-compile", Button)
        async with asyncio.timeout(5):
            while not approval.is_on_screen:
                await pilot.pause()
        assert str(approval.label) == "Compile Project" and artifact.read_text() == "{broken"
        await pilot.press("escape")
        assert not (root / "target/dev/manifest.json").exists()
        await choose_action(app, pilot, "problems")
        await click_problem(pilot, listing, "manifest.json")
        # Simulate a developer repairing the project from another terminal before choosing Refresh.
        external = prepare_dbt_run(str(root), "", "", app.session.dbt_target_settings(str(root)), "compile-project")
        result = await external.execute()
        assert result.exit_code == 0, result.message
        assert await pilot.click("#problem-refresh")
        async with asyncio.timeout(5):
            while not app.dbt_authoring.current:
                await pilot.pause()
        assert all("manifest.json" not in str(row.prompt) for row in listing.options)
        assert model.read_text() == app.editor.text == sql and not app.session.history
