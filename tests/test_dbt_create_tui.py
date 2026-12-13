"""Manual dbt creation through the Files explorer, with no SQL or dbt run."""
import asyncio
from copy import copy
from pathlib import Path
import re
from typing import Any

import pytest
import yaml
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea

from datapug.ai.client import AIConfig
from datapug.dbt_create import ArtifactFolder
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtCreateScreen, DbtModelScreen, DbtNewModelScreen
from datapug.tui.session import Session
from datapug.tui.yaml_sheet import YamlSheet
from tests.omp_test_support import ScriptedOmpTransport, install_omp
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, tree_node, workspace
from tests.test_native_tui import async_test
from tests.toolbar_support import action_available


async def choose_manual(app, pilot):
    chooser = app.screen
    assert isinstance(chooser, DbtNewModelScreen)
    assert not chooser.query(Input) and not chooser.query(TextArea)
    assert chooser.query_one("#dbt-model-manual", Button).has_focus
    await pilot.press("enter")
    form = app.screen
    assert isinstance(form, DbtCreateScreen) and form.query_one("#dbt-create-path", Input).has_focus
    assert not form.query("#dbt-create-ai") and not form.query("#dbt-create-generate")
    assert not form.query("#dbt-create-prompt") and not form.query("#dbt-create-resource")
    return form


@pytest.mark.parametrize(("action", "label", "model_dir", "destination", "relative", "body"), [
    ("new-model", "New Model", "transform/core", "payments", "transform/core/payments.sql", "select 1 as payment_id\n"),
    ("new-model", "New Model", "models", "survey/model_name", "models/survey/model_name.sql", "select 1\n"),
    ("new-model", "New Model", "models", "survey/model_name.sql", "models/survey/model_name.sql", ""),
    ("new-file", "New File", "transform/core", "checks/positive.sql", "checks/positive.sql", ""),
])
@async_test
async def test_create_opens_linked_page_and_autosaves(tmp_path, action, label, model_dir, destination, relative, body):
    root = project(tmp_path, model_path=model_dir)
    session = workspace(tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        node = tree_node(tree.root, ("action", action))
        assert node.label.plain == label and node.parent.data == "actions"
        await select(tree, pilot, node.data)
        form = await choose_manual(app, pilot) if action == "new-model" else app.screen
        assert isinstance(form, DbtCreateScreen) and not form.query("#dbt-create-ai")
        if action == "new-model":
            assert f"{model_dir}/" in str(form.query_one("#dbt-create-model-dir", Static).content)
        path = form.query_one("#dbt-create-path", Input)
        editor = form.query_one("#dbt-create-body", TextArea)
        assert not path.value and not editor.text
        path.value = destination
        editor.load_text(body)
        assert not (root / relative).exists()
        if action == "new-model":
            editor.focus()
            await pilot.press("ctrl+s")
        else:
            assert await pilot.click("#dbt-create-submit")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert not isinstance(app.screen, DbtCreateScreen)
        assert (root / relative).read_bytes() == body.encode()
        assert app._dbt_file["path"] == relative and app._dbt_file["project_dir"] == str(root)
        assert app.editor.text == body
        assert tree_node(tree.root, ("file", relative)) is not None
        edited = body + "-- a later edit\n"
        app.editor.load_text(edited)
        async with asyncio.timeout(3):
            while (root / relative).read_bytes() != edited.encode():
                await pilot.pause(0.025)
        assert not session.history


@async_test
async def test_existing_file_survives_failed_create_and_cancel(tmp_path):
    root = project(tmp_path)
    existing = put(root, "models/payments.sql", "-- authored elsewhere\r\n")
    original = existing.read_bytes()
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        active = app._document_identity
        await select(tree, pilot, ("action", "new-model"))
        form = await choose_manual(app, pilot)
        path = form.query_one("#dbt-create-path", Input)
        editor = form.query_one("#dbt-create-body", TextArea)
        path.value = "payments"
        editor.load_text("select 99")
        await pilot.press("enter")
        assert app.screen is form and form.query_one("#dbt-message", Static).content
        assert existing.read_bytes() == original and editor.text == "select 99"
        path.value = "alternate"
        assert await pilot.click("#dbt-close")
        await pilot.pause()
        assert app._document_identity == active and app.screen is not form
        assert not (root / "models/alternate.sql").exists()
        assert not any(page.get("dbt_file") for page in app.session.workspace["pages"])


@pytest.mark.parametrize("change", ["disable", "project", "replace-source"])
@async_test
async def test_stale_create_dialog_cannot_write(tmp_path, monkeypatch, change):
    root = project(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    other_root = project(other)
    session = workspace(tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("action", "new-file"))
        await pilot.pause()
        form = app.screen
        form.query_one("#dbt-create-path", Input).value = "models/stale.sql"
        state = session.workspace["source_workspaces"][session.source_key()]
        with monkeypatch.context() as changed:
            if change == "disable":
                changed.setitem(state, "dbt_enabled", False)
            elif change == "project":
                changed.setitem(state, "dbt_project_dir", str(other_root))
            else:
                changed.setitem(session.sources, session.active_id, copy(session.source))
            assert await pilot.click("#dbt-create-submit")
            assert app.screen is form and "workspace changed" in str(form.query_one("#dbt-message", Static).content)
        await pilot.press("escape")
        assert app.screen is not form
        assert not any((home / "models/stale.sql").exists() for home in (root, other_root))


async def open_folder(app, pilot, tree, kind, path):
    node = tree_node(tree.root, ArtifactFolder(kind, Path(path)))
    assert node is not None and "Add new" in node.label.plain
    parent = node.parent
    while parent is not None:
        parent.expand()
        parent = parent.parent
    await pilot.pause()
    tree.focus()
    tree.move_cursor(node)
    await pilot.press("enter")
    if kind == "test":
        assert isinstance(app.screen, DbtModelScreen)
        assert await pilot.click("#dbt-new-sql-test")
    assert isinstance(app.screen, DbtNewModelScreen if kind == "model" else DbtCreateScreen)
    return app.screen


@async_test
async def test_add_test_targets_chosen_version_in_shared_yaml(tmp_path, parquet_source):
    root = project(tmp_path, extra={"test-paths": ["checks"]})
    put(root, "models/active.sql", "select 1 as id")
    put(root, "models/orders_v2.sql", "select 1 as id")
    original = ("# keep\nmodels: [{name: active, tests: [existing]}, {name: orders, versions: "
                "[{v: 1}, {v: 2, columns: [{name: id, tests: [unique]}]}]}]\n")
    props = put(root, "models/shared.yaml", original)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(135, 44)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", "models/active.sql"))
        await select(tree, pilot, ArtifactFolder("test", Path("checks")))
        choices = app.screen.query_one("#dbt-models", OptionList)
        assert choices.has_focus
        await pilot.press("down", "enter")
        sheet = app.query_one(YamlSheet)
        assert sheet.has_focus and sheet.tests and sheet.current_field == ("models", 1, "versions", 1)
        assert app.editor.text == original
        await pilot.press("down", "insert", *"not_null", "enter")
        assert sheet.test_path == ("models", 1, "versions", 1, "columns", 0, "tests", 1)
        await select(tree, pilot, ("file", "models/active.sql"))
        assert props.read_text() == original.replace("[unique]", "[unique, not_null]")
        assert not (root / "checks").exists() and not app.session.history


@async_test
async def test_add_test_cancel_and_stale_choice_leave_no_draft_then_first_test_autosaves(tmp_path, monkeypatch):
    root = project(tmp_path)
    put(root, "models/orders.sql", "select 1 as id")
    props = root / "models/orders.yml"
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(125, 42)) as pilot:
        tree = await open_home(app, pilot, root)
        action = ArtifactFolder("test", Path("tests"))
        page = app._document_identity
        await select(tree, pilot, action)
        await pilot.press("escape")
        assert app._document_identity == page and not props.exists()
        await select(tree, pilot, action)
        with monkeypatch.context() as changed:
            changed.setitem(app.session.sources, app.session.active_id, copy(app.session.source))
            await pilot.press("enter")
        assert app._document_identity == page and not props.exists()
        await select(tree, pilot, action)
        await pilot.press("enter")
        sheet = app.query_one(YamlSheet)
        assert sheet.has_focus and sheet.tests and not props.exists()
        await pilot.press(*"non_empty", "enter")
        await select(tree, pilot, ("file", "models/orders.sql"))
        model, = yaml.safe_load(props.read_text())["models"]
        assert model["name"] == "orders" and model["data_tests"] == ["non_empty"]
        assert not app.session.history and not (root / "tests").exists()


@async_test
async def test_folder_actions_cover_empty_nested_and_multiple_roots(tmp_path, parquet_source):
    roots = {"model-paths": ["warehouse/core", "warehouse/marts"], "macro-paths": ["lib/sql", "lib/extra"],
             "test-paths": ["quality/integration", "quality/checks"], "analysis-paths": ["ad_hoc"],
             "snapshot-paths": ["history", "future"], "seed-paths": ["inputs"]}
    root = project(tmp_path, extra=roots)
    for path in ("warehouse/marts/daily/empty", "lib/extra/util", "quality/checks/daily", "warehouse/core/.hidden",
                 "ad_hoc", "history/week", "inputs/raw"):
        (root / path).mkdir(parents=True)
    note = put(root, "quality/checks/daily/note.md", "notes")
    test_file = put(root, "quality/checks/daily/prior.sql", "select 0")
    put(root, "quality/checks/vendor/dbt_project.yml", "name: separate_package\n")
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
    app = DataPugApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        actions = tree_node(tree.root, "actions")
        actions.expand()
        tests = tree_node(tree.root, ("group", "tests"))
        assert tree_node(tests, ("file", test_file.relative_to(root).as_posix())) is not None
        assert tree_node(tests, ("file", note.relative_to(root).as_posix())) is None
        assert tree_node(tree.root, ("file", note.relative_to(root).as_posix())) is not None
        for kind in ("model", "test", "macro"):
            for path in roots[f"{kind}-paths"]:
                assert tree_node(tests if kind == "test" else tree.root, ArtifactFolder(kind, Path(path))) is not None
        assert tree_node(tree.root, ArtifactFolder("model", Path("warehouse"))) is None
        assert tree_node(tree.root, ArtifactFolder("model", Path("warehouse/core/.hidden"))) is None
        assert tree_node(tree.root, ArtifactFolder("snapshot", Path("future"))) is None
        for kind, directory, suffix, body in (
            ("model", "warehouse/marts/daily/empty", "sql", "select 1"),
            ("test", "quality/integration", "sql", "select 1 where false"),
            ("test", "quality/checks/vendor", "sql", "select 2 where false"),
            ("macro", "lib/extra/util", "sql", "{% macro authored() %}1{% endmacro %}"),
            ("analysis", "ad_hoc", "sql", "select current_date"),
            ("snapshot", "history/week", "yml", "snapshots: []\n"),
            ("seed", "inputs/raw", "csv", "value\n1\n"),
        ):
            before = set(root.rglob("*"))
            form = await open_folder(app, pilot, tree, kind, directory)
            if kind == "model":
                form = await choose_manual(app, pilot)
            assert bool(form.query("#dbt-create-ai")) == (kind in {"test", "macro"})
            assert set(root.rglob("*")) == before
            form.query_one("#dbt-create-path", Input).value = f"subfolder/authored.{suffix.upper()}"
            editor = form.query_one("#dbt-create-body", TextArea)
            editor.load_text(body)
            editor.focus()
            await pilot.press("ctrl+s")
            path = f"{directory}/subfolder/authored.{suffix}"
            assert app._dbt_file["path"] == path and app.editor.text == (root / path).read_text() == body
            assert tree_node(tree.root, "actions") is actions  # Unrelated branches weren't rebuilt.
            assert actions.is_expanded and app.editor.has_focus
            assert tree_node(tests if kind == "test" else tree.root, ("file", path)) is not None
            assert tree_node(tree.root, ArtifactFolder(kind, Path(directory, "subfolder"))) is not None
            if kind == "test":
                assert await action_available(app, pilot, "dbt-test-query") == (directory == "quality/integration")
        assert not session.history


def configure_ai(session):
    session.update_settings(ai=AIConfig(base_url="http://127.0.0.1:9999/v1", model="synthetic"),
                            remember_ai_key=False, ai_auto_accept=True)


def _target_path(message: str) -> str:
    match = re.search(r"at `([^`]+)`", message)
    assert match is not None, f"missing path in task prompt: {message}"
    return match.group(1)


@async_test
async def test_folder_ai_reviews_editable_artifacts_before_create(tmp_path, parquet_source):
    root = project(tmp_path, extra={"model-paths": ["warehouse/core"], "macro-paths": ["helpers/templates"],
                                   "test-paths": ["checks/sql"]})
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
    configure_ai(session)
    calls: list[tuple[str, str]] = []

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        message = str(frame.get("message") or "")
        path = _target_path(message)
        calls.append((path, message))
        content = "{% macro proposed() %}1{% endmacro %}" if "dbt macro" in message else "select 1 as proposed"
        await transport.call_host_tool("write_file", {"path": path, "content": content})
        await transport.emit_text("Draft staged.")
        await transport.finish_turn(pid, status="completed", settled=True)

    install_omp(session, handler, config=None)
    app = DataPugApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        for index, (kind, folder) in enumerate((("test", "checks/sql"), ("macro", "helpers/templates"))):
            form = await open_folder(app, pilot, tree, kind, folder)
            form.query_one("#dbt-create-path", Input).value = "sample.SQL"
            assert await pilot.click("#dbt-create-ai")
            prompt = f"Author the requested {kind}"
            form.query_one("#dbt-create-prompt", TextArea).load_text(prompt)
            await pilot.press("ctrl+s")
            assert len(calls) == index and not (root / folder).exists()
            assert not form.query_one("#dbt-create-body").display and not form.query_one("#dbt-create-submit").display
            assert await pilot.click("#dbt-create-generate")
            await app.workers.wait_for_complete()
            path = folder + "/sample.sql"
            assert calls[-1][0] == path and prompt in calls[-1][1]
            body = form.query_one("#dbt-create-body", TextArea)
            assert body.display and "proposed" in body.text and not (root / folder).exists()
            assert session.ai_usage()["utility"]["accepts"] == index
            edited = body.text.replace("proposed", "reviewed") + "\n"
            body.load_text(edited)
            await pilot.pause()
            assert await pilot.click("#dbt-create-submit")
            await pilot.pause()
            assert app._dbt_file["path"] == path and app.editor.text == edited == (root / path).read_text()
            assert session.ai_usage()["utility"]["accepts"] == session.ai_usage()["utility"]["requests"] == index + 1
            assert prompt not in app.editor.text and not session.history


@pytest.mark.parametrize("change", ["cancel", "filename", "prompt", "provider", "source", "project"])
@async_test
async def test_late_folder_ai_response_cannot_publish(tmp_path, monkeypatch, change):
    root = project(tmp_path)
    session = workspace(tmp_path)
    configure_ai(session)
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        path = _target_path(str(frame.get("message") or ""))
        started.set()
        try:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass  # An already dispatched provider may ignore cancellation.
            if not transport.closed:
                try:
                    await transport.call_host_tool("write_file", {"path": path, "content": "{% macro obsolete() %}1{% endmacro %}"})
                except Exception:
                    pass
                await transport.finish_turn(pid, status="completed", settled=True)
        finally:
            finished.set()

    install_omp(session, handler, config=None)
    app = DataPugApp(session)
    async with app.run_test(size=(125, 45)) as pilot:
        tree = await open_home(app, pilot, root)
        before = set(root.rglob("*"))
        form = await open_folder(app, pilot, tree, "macro", "macros")
        filename = form.query_one("#dbt-create-path", Input)
        filename.value = "first"
        assert await pilot.click("#dbt-create-ai")
        prompt = form.query_one("#dbt-create-prompt", TextArea)
        prompt.load_text("original")
        assert await pilot.click("#dbt-create-generate")
        try:
            await asyncio.wait_for(started.wait(), 3)
            with monkeypatch.context() as changed:
                if change == "cancel":
                    await pilot.press("escape")
                    await open_folder(app, pilot, tree, "model", "models")
                    form = await choose_manual(app, pilot)
                    form.query_one("#dbt-create-path", Input).value = "different"
                elif change == "filename":
                    filename.value = "other"
                    await pilot.pause()
                    filename.value = "first"
                elif change == "prompt":
                    prompt.load_text("different")
                    await pilot.pause()
                    prompt.load_text("original")
                elif change == "provider":
                    changed.setattr(session, "ai_provider_revision", session.ai_provider_revision + 1)
                elif change == "source":
                    changed.setitem(session.sources, session.active_id, copy(session.source))
                else:
                    state = session.workspace["source_workspaces"][session.source_key()]
                    changed.setitem(state, "dbt_project_dir", str(tmp_path / "other"))
                release.set()
                await asyncio.wait_for(finished.wait(), 3)
                await pilot.pause()
                assert not form.query_one("#dbt-create-body", TextArea).text
                if change != "cancel":
                    assert not form.query_one("#dbt-create-submit").display
                    await pilot.press("ctrl+s")
            await pilot.press("escape")
        finally:
            release.set()
        assert set(root.rglob("*")) == before and not session.ai_usage()["utility"]["accepts"]


@async_test
async def test_folder_ai_rechecks_destination_before_generate_and_create(tmp_path):
    root = project(tmp_path, extra={"macro-paths": ["helpers", "lib/macros"]})
    existing = put(root, "lib/macros/existing.sql", "-- existing\r\n")
    session = workspace(tmp_path)
    configure_ai(session)
    calls: list[str] = []

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        path = _target_path(str(frame.get("message") or ""))
        calls.append(path)
        await transport.call_host_tool("write_file", {"path": path, "content": "{% macro picked() %}1{% endmacro %}"})
        await transport.finish_turn(pid, status="completed", settled=True)

    install_omp(session, handler, config=None)
    app = DataPugApp(session)
    async with app.run_test(size=(125, 45)) as pilot:
        tree = await open_home(app, pilot, root)
        form = await open_folder(app, pilot, tree, "macro", "lib/macros")
        filename = form.query_one("#dbt-create-path", Input)
        assert await pilot.click("#dbt-create-ai")
        form.query_one("#dbt-create-prompt", TextArea).load_text("Return an expression")
        for invalid in ("../outside", "bad.csv", "existing.SQL"):
            filename.value = invalid
            assert await pilot.click("#dbt-create-generate")
            await app.workers.wait_for_complete()
            assert not calls and form.query_one("#dbt-message", Static).content
            assert existing.read_bytes() == b"-- existing\r\n"
        filename.value = "picked"
        assert await pilot.click("#dbt-create-generate")
        await app.workers.wait_for_complete()
        assert calls == ["lib/macros/picked.sql"] and form.query_one("#dbt-create-submit").display
        raced = put(root, calls[0], "-- another writer\r\n")
        assert await pilot.click("#dbt-create-submit")
        assert app.screen is form and raced.read_bytes() == b"-- another writer\r\n"
        filename.value = "elsewhere"
        await pilot.pause()
        assert not form.query_one("#dbt-create-submit").display
        await pilot.press("ctrl+s", "escape")
        assert not (root / "lib/macros/elsewhere.sql").exists() and not session.ai_usage()["utility"]["accepts"]
        form = await open_folder(app, pilot, tree, "macro", "lib/macros")
        form.query_one("#dbt-create-path", Input).value = "stranded"
        put(root, "dbt_project.yml", "name: demo\nmacro-paths: [helpers]\n")
        assert await pilot.click("#dbt-create-submit")
        assert app.screen is form and not (root / "lib/macros/stranded.sql").exists()
        assert "configured macro path" in str(form.query_one("#dbt-message", Static).content)


@async_test
async def test_folder_ai_errors_preserve_manual_draft(tmp_path):
    root = project(tmp_path)
    session = workspace(tmp_path)
    app = DataPugApp(session)
    modes = ["not_a_macro", "crash"]

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get("id") or "")
        path = _target_path(str(frame.get("message") or ""))
        await transport.call_host_tool("write_file", {"path": path, "content": "select 1 as not_a_macro"})
        await transport.finish_turn(pid, status="completed", settled=True)

    def factory(_argv, _env, _cwd):
        mode = modes.pop(0)
        if mode == "crash":
            raise RuntimeError("private provider details")
        return ScriptedOmpTransport(handler)

    session.omp_transport_factory = factory
    async with app.run_test(size=(125, 45)) as pilot:
        tree = await open_home(app, pilot, root)
        form = await open_folder(app, pilot, tree, "macro", "macros")
        name = form.query_one("#dbt-create-path", Input)
        name.value = "keep"
        body = form.query_one("#dbt-create-body", TextArea)
        body.load_text("{% macro keep() %}1{% endmacro %}")
        assert await pilot.click("#dbt-create-ai")
        form.query_one("#dbt-create-prompt", TextArea).load_text("Revise the macro")
        assert await pilot.click("#dbt-create-generate")
        status = form.query_one("#dbt-message", Static)
        assert "provider" in str(status.content) and len(modes) == 2
        assert await pilot.click("#dbt-create-ai")
        assert name.value == "keep" and body.display and body.text == "{% macro keep() %}1{% endmacro %}"
        assert await pilot.click("#dbt-create-ai")
        configure_ai(session)
        assert await pilot.click("#dbt-create-generate")
        await app.workers.wait_for_complete()
        assert "does not define a dbt macro" in str(status.content)
        assert await pilot.click("#dbt-create-generate")
        await app.workers.wait_for_complete()
        assert not modes and status.content and "private provider details" not in str(status.content)
        assert await pilot.click("#dbt-create-ai")
        assert not (root / "macros").exists()
        assert await pilot.click("#dbt-create-submit")
        assert (root / "macros/keep.sql").read_text() == "{% macro keep() %}1{% endmacro %}"
        assert session.ai_usage()["utility"]["accepts"] == 0


@pytest.mark.parametrize("entry", ["global", "folder"])
@async_test
async def test_new_model_ai_opens_fresh_chat_without_prompt_or_file(tmp_path, monkeypatch, entry):
    root = project(tmp_path, extra={"model-paths": ["warehouse/core", "warehouse/marts"]})
    original = put(root, "warehouse/marts/daily/existing.sql", "select 1 as keep\n")
    session = workspace(tmp_path)
    configure_ai(session)
    monkeypatch.setattr("datapug.ai.client.create_client", lambda *_: pytest.fail("Unexpected AI request"))
    app = DataPugApp(session)
    async with app.run_test(size=(145, 55)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", original.relative_to(root).as_posix()))
        before = set(root.rglob("*"))
        prior_chat = app.ai_panel.chat
        if entry == "global":
            await select(tree, pilot, ("action", "new-model"))
        else:
            await open_folder(app, pilot, tree, "model", "warehouse/marts/daily")
        chooser = app.screen
        assert isinstance(chooser, DbtNewModelScreen)
        assert not chooser.query(Input) and not chooser.query(TextArea) and not chooser.query(Select)
        await pilot.press("tab", "enter")
        panel = app.ai_panel
        composer = panel.query_one("#ai-input", TextArea)
        assert app.screen is not chooser and panel.display and composer.has_focus and not composer.text
        assert panel.chat is not prior_chat and not panel.chat.messages and not panel.chat.worker
        assert original.read_text() == "select 1 as keep\n" and set(root.rglob("*")) == before
        assert not session.history


@pytest.mark.parametrize("choice", ["escape", "manual", "ai"])
@async_test
async def test_new_model_chooser_cancel_or_replaced_source_opens_nothing(tmp_path, monkeypatch, choice):
    root = project(tmp_path)
    session = workspace(tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(125, 45)) as pilot:
        tree = await open_home(app, pilot, root)
        screen, chat, page = app.screen, app.ai_panel.chat, app._document_identity
        await select(tree, pilot, ("action", "new-model"))
        if choice == "escape":
            await pilot.press("escape")
        else:
            with monkeypatch.context() as changed:
                changed.setitem(session.sources, session.active_id, copy(session.source))
                assert await pilot.click(f"#dbt-model-{choice}")
        assert app.screen is screen and app.ai_panel.chat is chat and app._document_identity == page
        assert not list(root.rglob("*.sql")) and not session.history


@async_test
async def test_reserved_test_tree_and_manual_unit_fixture_editor(tmp_path):
    root = project(tmp_path, extra={'test-paths': ['custom/checks']})
    put(root, 'models/raw.sql', 'select 1 as id')
    put(root, 'models/report.sql', "select * from {{ ref('raw') }}")
    for group in ('fixtures', 'generic', 'sub/fixtures'):
        put(root, f'custom/checks/{group}/note.md', 'authored')
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(130, 50)) as pilot:
        tree = await open_home(app, pilot, root)
        for group in ('generic', 'fixtures'):
            assert tree_node(tree.root, ArtifactFolder('test', Path('custom/checks') / group)) is None
        assert tree_node(tree.root, ArtifactFolder('test', Path('custom/checks/sub/fixtures'))) is not None
        await select(tree, pilot, ('file', 'models/report.sql'))
        await select(tree, pilot, ('action', 'unit-test'))
        form = app.screen
        form.query_one('#unit-name', Input).value = 'copies'
        given = form.query_one('#unit-given', TextArea)
        assert "ref('raw')" in given.text
        given.load_text("- input: ref('raw')\n  rows: [{id: 7}]")
        form.query_one('#unit-expect', TextArea).load_text('rows: [{id: 7}]')
        assert await pilot.click('#unit-create')
        await pilot.pause()
        assert app._dbt_file['path'] == 'models/report__copies.yml'
        assert 'name: copies' in app.editor.text.splitlines()[app.editor.cursor_location[0]]
        assert app.editor.text == (root / 'models/report__copies.yml').read_text()
        assert not (root / 'target').exists()


@async_test
async def test_ai_attachment_revalidates_target_and_edited_literal_refs(tmp_path):
    root = project(tmp_path)
    put(root, 'models/orders.sql', 'select 1 as id')
    props = put(root, 'models/orders.yml', 'models: [{name: orders, columns: [{name: id, data_type: int}]}]')
    session = workspace(tmp_path)
    configure_ai(session)
    seen: list[str] = []

    async def handler(transport: ScriptedOmpTransport, frame: dict[str, Any]) -> None:
        pid = str(frame.get('id') or '')
        message = str(frame.get('message') or '')
        seen.append(message)
        path = _target_path(message)
        await transport.call_host_tool('write_file', {
            'path': path,
            'content': "select id from {{ ref('missing') }} where id is null",
        })
        await transport.finish_turn(pid, status='completed', settled=True)

    install_omp(session, handler, config=None)
    app = DataPugApp(session)
    async with app.run_test(size=(130, 50)) as pilot:
        tree = await open_home(app, pilot, root)
        form = await open_folder(app, pilot, tree, 'test', 'tests')
        form.query_one('#dbt-create-path', Input).value = 'check_id'
        assert await pilot.click('#dbt-create-ai')
        await app.workers.wait_for_complete()
        target = form._choices.resolve('ref', ('orders',), {})
        form.query_one('#dbt-create-resource', Select).value = target.key
        form.query_one('#dbt-create-prompt', TextArea).load_text('Check missing ids')
        assert await pilot.click('#dbt-create-generate')
        await app.workers.wait_for_complete()
        assert 'model.demo.orders' in seen[0]
        create = form.query_one('#dbt-create-submit', Button)
        assert create.display and create.disabled
        assert 'missing or ambiguous' in str(form.query_one('#dbt-message', Static).content)
        form.query_one('#dbt-create-body', TextArea).load_text("select id from {{ ref('demo', 'orders') }} where id is null")
        await pilot.pause()
        assert not create.disabled
        props.write_text('models: [{name: orders, columns: [{name: new_id}]}]')
        assert await pilot.click(create)
        assert not (root / 'tests/check_id.sql').exists()
        assert 'resource changed' in str(form.query_one('#dbt-message', Static).content)
