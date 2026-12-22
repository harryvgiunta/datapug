"""Reviewed model moves through the dbt Files explorer."""

import asyncio
import pytest
from textual.widgets import Button, Input, OptionList, Select, Static

from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_move import apply_file_move, plan_file_move
from datapug_dbt.dbt_run import DbtNodeResult, DbtRun, DbtRunResult, DbtRuntime
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put, source
from tests.test_dbt_investigation import click_run_node, completed_run
from tests.test_dbt_workspace import open_home, select, tree_node, workspace
from tests.test_native_tui import async_test


@async_test
async def test_move_open_python_model_retargets_autosave_and_saved_page(tmp_path):
    root = project(tmp_path)
    old, new = "models/file.py", "models/survey/file.py"
    text = "def model(dbt, session):\r\n    return dbt.ref('responses')\r\n"
    original = put(root, old, "\ufeff" + text)
    session = workspace(tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", old))
        page = app._document_identity
        app.editor.move_cursor((1, 4))
        await select(tree, pilot, ("action", "dbt-move-model"))
        form = app.screen
        assert form.query_one(Select).value == old
        folder = form.query_one(Input)
        folder.value = "models/survey/remove-me"
        folder.cursor_position = len("models/survey")
        folder.focus()
        await pilot.press("ctrl+k")
        assert folder.value == "models/survey"
        await pilot.press("enter")
        preview = str(form.query_one("#dbt-message", Static).content)
        assert old in preview and new in preview
        assert original.is_file() and not (root / "models/survey").exists()
        await pilot.press("enter")  # Apply Move is focused after preview.
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert app.screen is not form
        assert not original.exists() and (root / new).read_bytes() == ("\ufeff" + text).encode()
        assert app._document_identity == page and app.editor.cursor_location == (1, 4)
        assert app._dbt_file is not None and app._dbt_file["path"] == new and app.editor.text == text
        assert tree_node(tree.root, ("file", new)) is not None and tree_node(tree.root, ("file", old)) is None
        app.editor.insert("# moved\r\n", (0, 0))
        changed = "# moved\r\n" + text
        expected = ("\ufeff" + changed).encode()
        async with asyncio.timeout(5):
            while (root / new).read_bytes() != expected:
                await pilot.pause(.02)
        assert not original.exists()
        assert not session.history
    restored = next(item for item in workspace(tmp_path).workspace["pages"] if item["id"] == page)
    assert restored["dbt_file"]["path"] == new and restored["document"] == changed


@async_test
async def test_move_from_query_refuses_late_collision_and_leaves_query_alone(tmp_path):
    root = project(tmp_path, model_path="transform/core")
    old = "transform/core/votes.sql"
    new = "transform/core/review/votes.sql"
    original = put(root, old, "select 1 as votes\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(125, 45)) as pilot:
        tree = await open_home(app, pilot, root)
        page = app._document_identity
        app.editor.load_text("select 'unrelated draft'")
        await select(tree, pilot, ("action", "dbt-move-model"))
        form = app.screen
        picker = form.query_one(Select)
        picker.focus()
        await pilot.press("enter", "end", "enter")
        assert picker.value == old
        folder = form.query_one(Input)
        folder.value = new
        folder.focus()
        await pilot.press("enter")
        assert new in str(form.query_one("#dbt-message", Static).content) and folder.disabled
        collision = put(root, new, "-- created after preview\n")
        assert await pilot.click("#dbt-move-submit")
        assert app.screen is form and not folder.disabled
        assert original.read_bytes() == b"select 1 as votes\n" and collision.read_bytes() == b"-- created after preview\n"
        folder.value = "transform/core/marts"
        folder.focus()
        await pilot.press("enter", "escape")
        assert app.screen is not form and not (root / "transform/core/marts").exists()
        assert original.exists() and app._document_identity == page and app._dbt_file is None
        assert app.editor.text == "select 'unrelated draft'"


@pytest.mark.parametrize("round_trip", [False, True], ids=["from-sql", "back-to-jinja"])
@async_test
async def test_move_discards_converted_view_without_writing_it(tmp_path, round_trip):
    root = project(tmp_path)
    source(root)
    old, new = "models/orders.sql", "models/survey/orders.sql"
    template = "select * from {{ source('landing', 'orders') }}\n"
    original = put(root, old, template)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", old))
        assert await pilot.click("#view-sql")
        assert app.editor.text != template and app._active_page().get("dbt_views")
        if round_trip:
            assert await pilot.click("#view-dbt")
            assert app.editor.text == template
        await select(tree, pilot, ("action", "dbt-move-model"))
        folder = app.screen.query_one(Input)
        folder.value = "models/survey/"
        folder.focus()
        await pilot.press("enter", "enter")
        app.editor.focus()
        await pilot.press("ctrl+z")
        await pilot.pause(app._WORKSPACE_SAVE_INTERVAL + 0.1)
        assert not original.exists() and (root / new).read_bytes() == template.encode()
        assert app.editor.text == template and not app._active_page().get("dbt_views")
        assert app._dbt_file is not None and app._dbt_file["path"] == new


@pytest.mark.parametrize("native_undo", [False, True], ids=["untouched", "undo-conversion"])
@async_test
async def test_move_preserves_mixed_file_bytes_and_clean_native_undo(tmp_path, native_undo):
    root = project(tmp_path)
    source(root)
    path = "models/activity.sql"
    original = put(root, path, "\ufeff-- original\r\nselect * from raw.orders\n")
    content = original.read_bytes()
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        loaded = app.editor.text
        if native_undo:
            assert await pilot.click("#view-dbt")
            assert "source(" in app.editor.text
            app.editor.focus()
            await pilot.press("ctrl+z")
            assert app.editor.text == loaded
        assert not app._dbt_project_drafts(str(root))
        await select(tree, pilot, ("action", "dbt-move-model"))
        folder = app.screen.query_one(Input)
        folder.value = "models/moved"
        folder.focus()
        await pilot.press("enter", "enter")
        assert not original.exists()
        assert (root / "models/moved/activity.sql").read_bytes() == content


@async_test
async def test_move_refuses_edited_sql_preview_and_keeps_template_as_project_input(tmp_path):
    root = project(tmp_path)
    source(root)
    path = "models/activity.sql"
    template = "select * from {{ source('landing', 'orders') }}\n"
    original = put(root, path, template)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        assert await pilot.click("#view-sql")
        app.editor.insert("-- preview edit\n", (0, 0))
        edited = app.editor.text
        await pilot.pause(app._WORKSPACE_SAVE_INTERVAL + 0.1)
        assert app._dbt_draft_reader(str(root))[0](DbtFiles(root), path).text == template
        await select(tree, pilot, ("action", "dbt-move-model"))
        folder = app.screen.query_one(Input)
        folder.value = "models/moved"
        folder.focus()
        await pilot.press("enter")
        assert "unsaved" in str(app.screen.query_one("#dbt-message", Static).content)
        assert not folder.disabled and not (root / "models/moved").exists()
        assert app.editor.text == edited and original.read_bytes() == template.encode()


@async_test
async def test_moving_source_yaml_keeps_consumer_preview_stale_and_reversible(tmp_path, parquet_source):
    root = project(tmp_path)
    source(root)
    path = "models/activity.sql"
    template = "select * from {{ source('landing', 'orders') }}\n"
    original = put(root, path, template)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        assert await pilot.click("#view-sql")
        preview = app.editor.text
        assert preview != template
        move = plan_file_move(DbtFiles(root), "models/sources.yml", "archive")
        app.apply_dbt_file_move(str(root), move)
        app.editor.focus()
        await pilot.press("ctrl+k")
        assert "stale" in str(app.query_one("#status", Static).content)
        await pilot.press("ctrl+enter")
        await app.workers.wait_for_complete()
        assert "stale" in app._main_outcome.error and not app.session.history
        assert app.editor.text == preview
        assert await pilot.click("#view-dbt")
        assert app.editor.text == template and original.read_bytes() == template.encode()


@async_test
async def test_moved_project_retains_report_without_jump_or_rerun(tmp_path, monkeypatch):
    root = project(tmp_path)
    path = "models/activity.sql"
    put(root, path, "select 1\n")
    calls = []

    def prepare(home, model, revision, settings, command, **kwargs):
        return DbtRun(root, command, model, None, root / "target", root / "logs", DbtRuntime("test", ("dbt",)),
                      model_path=model, source_revision=revision)

    async def execute(self, progress=None, *, node_progress=None):
        calls.append((self.selector, self.verb))
        return DbtRunResult(0, (DbtNodeResult("model.demo.activity", "success", "", path,
                                              source_revision=self.source_revision),))

    monkeypatch.setattr("datapug.tui.app.prepare_dbt_run", prepare)
    monkeypatch.setattr(DbtRun, "execute", execute)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        app._run_dbt_model("run")
        record = await completed_run(app, pilot)
        assert app.runs.can_repeat(record.id)
        assert record.nodes["model.demo.activity"].path == path
        move = plan_file_move(DbtFiles(root), path, "models/moved")
        app.apply_dbt_file_move(str(root), move)
        await select(tree, pilot, ("action", "results"))
        report = app.runs_panel
        assert app.screen is app.screen_stack[0] and report.is_on_screen
        assert app.runs.records[0].id == record.id and not app.runs.can_repeat(record.id)
        repeat = report.query_one("#runs-rerun", Button)
        assert repeat.disabled or not repeat.display
        await click_run_node(app, pilot, "model.demo.activity", control=True)
        report.query_one("#runs-nodes", OptionList).focus()
        await pilot.press("enter")
        assert app.screen is app.screen_stack[0] and app._dbt_file["path"] == move.destination
        assert calls == [(path, "run")]


@async_test
async def test_move_picker_prunes_ignored_subtree_before_entry_limit(tmp_path, monkeypatch):
    root = project(tmp_path)
    visible = "models/activity.sql"
    put(root, visible, "select 1\n")
    put(root, ".gitignore", "models/generated/\n")
    for i in range(12):
        put(root, f"models/generated/model{i}.sql", "select 2\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", visible))
        monkeypatch.setattr("datapug_dbt.dbt_files._TREE_LIMIT", 8)
        await select(tree, pilot, ("action", "dbt-move-model"))
        assert app.screen.query_one(Select).value == visible


@async_test
async def test_move_refuses_stale_link_from_another_source_workspace(tmp_path, parquet_source, d1_source):
    root = project(tmp_path)
    path = "models/activity.sql"
    put(root, path, "select 1\n")
    sources = {src.id: src for src in (parquet_source, d1_source)}
    app = DataPugApp(Session(sources, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        assert app.select_source(d1_source.id)
        await pilot.pause()
        put(root, path, "select 2\n")
        assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
        app.open_dbt_file(str(root), path)
        assert app.editor.text == "select 2\n"
        app.action_dbt_move_model()
        await pilot.pause()
        folder = app.screen.query_one(Input)
        folder.value = "models/moved"
        folder.focus()
        await pilot.press("enter")
        assert "stale" in str(app.screen.query_one("#dbt-message", Static).content)
        assert not folder.disabled and not (root / "models/moved").exists()


@async_test
async def test_typing_after_another_session_moves_the_open_file_stays_unlinked(tmp_path):
    root = project(tmp_path)
    old, new = "models/activity.sql", "models/moved/activity.sql"
    put(root, old, "select 1\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", old))
        page = app._document_identity
        mover = workspace(tmp_path)
        project_files = DbtFiles(root)
        move = plan_file_move(project_files, old, new)
        with mover.guard_dbt_files(str(root), old, new):
            saved = apply_file_move(project_files, move)
            mover.save_workspace(dbt_file={"project_dir": str(root), "path": new, "revision": saved.revision})
        app.editor.insert("-- kept\n", (0, 0))
        app._flush_workspace()
        assert app._document_identity != page and app._dbt_file is None
        app.editor.insert("-- more typing\n", (0, 0))
        app._flush_workspace()
        recovery = app._document_identity
    pages = {item["id"]: item for item in workspace(tmp_path).workspace["pages"]}
    assert pages[page]["dbt_file"]["path"] == new
    assert "dbt_file" not in pages[recovery] and pages[recovery]["document"] == "-- more typing\n-- kept\nselect 1\n"
    assert not (root / old).exists() and (root / new).read_bytes() == b"select 1\n"


@async_test
async def test_move_reports_failure_to_publish_workspace_links(tmp_path, monkeypatch):
    root = project(tmp_path)
    old, new = "models/activity.sql", "models/moved/activity.sql"
    put(root, old, "select 1\n")
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(140, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", old))
        await select(tree, pilot, ("action", "dbt-move-model"))
        form = app.screen
        folder = form.query_one(Input)
        folder.value = "models/moved"
        folder.focus()
        await pilot.press("enter")
        with monkeypatch.context() as patch:
            def unavailable(document):
                raise ValueError("Workspace storage is unavailable")

            patch.setattr(app.session._workspace, "save", unavailable)
            await pilot.press("enter")
            assert app.screen is form
            message = str(form.query_one("#dbt-message", Static).content)
            assert "Workspace links could not be saved" in message and "Workspace storage is unavailable" in message
            assert not (root / old).exists() and (root / new).read_bytes() == b"select 1\n"
        await pilot.press("escape")
        assert app._dbt_file["path"] == new
