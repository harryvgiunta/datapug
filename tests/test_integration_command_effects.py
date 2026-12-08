"""Editor commands must reach real project, conversation and result workflows."""
import asyncio

import pytest
import yaml
from textual import events
from textual.widgets import Button, Input, OptionList, Static, TextArea

from datapug.ai import client
from datapug.tui.app import DataPugApp
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test


async def command(app, pilot, name):
    editor = app.editor
    editor.focus()
    editor.move_cursor(editor.document.end)
    before = editor.text
    app.post_message(events.Paste("\\" + name))
    await pilot.press("ctrl+space")
    palette = app.palette
    assert palette.suggestions_visible, name
    palette.highlighted = next(i for i, entry in enumerate(palette.view.entries) if entry.action == name)
    await pilot.press(app.session.completion_keys["completion_accept"])
    assert editor.text == before


@async_test
async def test_settings_command_validates_then_pages_real_query(sources):
    session = Session(sources)
    app = DataPugApp(session)
    sql = "SELECT id, label FROM data ORDER BY id"
    async with app.run_test(size=(120, 42)) as pilot:
        app.editor.load_text(sql)
        await command(app, pilot, "settings")
        settings = app.screen
        await pilot.press("right")
        menu = settings.query_one("#settings-menu", OptionList)
        assert menu.has_focus
        # PostgreSQL's timeout setting must not open a writable form for DuckDB.
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.label == "Max query timeout")
        await pilot.press("enter")
        assert app.screen is settings and menu.has_focus
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.label == "Default rows returned")
        await pilot.press("enter")
        field = app.screen.query_one("#default-rows", Input)
        original = session.default_rows
        field.value = "1000001"
        assert await pilot.click("#rows-settings-save")
        assert field.has_focus and "1,000,000" in str(app.screen.query_one("#rows-settings-error", Static).content)
        field.value = "1"
        await pilot.press("escape")
        assert app.screen is settings and menu.has_focus and Session().default_rows == original
        await pilot.press("enter")
        app.screen.query_one("#default-rows", Input).value = "2"
        assert await pilot.click("#rows-settings-save")
        await pilot.press("escape", "escape")
        assert Session().default_rows == 2 and app.editor.text == sql
        await pilot.press("ctrl+enter")
        await app.workers.wait_for_complete()
        grid = app.query_one("#results-table", ResultsTable)
        assert grid.raw_rows == ((1, "alpha"), (2, "beta"))
        assert await pilot.click("#result-next")
        await app.workers.wait_for_complete()
        assert grid.raw_rows == ((3, None),) and app.query_one("#result-next", Button).disabled
        assert [entry.doc for entry in session.history] == [sql]


@async_test
async def test_ai_command_rejected_send_preserves_drafts(sources, monkeypatch):
    def no_request(*args, **kwargs):
        pytest.fail("unconfigured provider received a chat request")

    monkeypatch.setattr(client, "create_client", no_request)
    session = Session(sources)
    app = DataPugApp(session)
    sql = "SELECT 71 "
    async with app.run_test(size=(150, 55)) as pilot:
        app.editor.load_text(sql)
        await command(app, pilot, "ai")
        composer = app.query_one("#ai-input", TextArea)
        assert composer.has_focus and composer.is_on_screen
        await pilot.press(*"explain", "enter")
        assert "Configure Settings" in str(app.query_one("#ai-status", Static).content)
        assert composer.text == "explain" and app.editor.text == sql
        assert app.query_one("#ai-apply", Button).disabled and not app.query_one("#ai-proposal").display
        assert await pilot.click("#assistant-close")
        await command(app, pilot, "ai")
        assert composer.has_focus and composer.text == "explain"
        assert not session.history and not app.ai_panel.messages


@async_test
async def test_dbt_vars_command_rejects_bad_mapping_then_saves_only_owner(tmp_path):
    root = project(tmp_path)
    manifest = root / "dbt_project.yml"
    project_bytes = manifest.read_bytes()
    variables = put(root, "vars.yml", "# team defaults\nvars: {days: 2}\n")
    original = variables.read_bytes()
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.press("ctrl+n")
        app.editor.load_text("SELECT 11 ")
        await command(app, pilot, "dbt-vars")
        field = app.screen.query_one("#dbt-project-vars", TextArea)
        assert field.has_focus and yaml.safe_load(field.text) == {"days": 2}
        field.load_text("- not-a-mapping")
        await pilot.press("ctrl+s")
        assert "mapping" in str(app.screen.query_one("#dbt-message", Static).content).lower()
        assert field.has_focus and field.text == "- not-a-mapping" and variables.read_bytes() == original
        field.load_text("days: 4")
        await pilot.press("ctrl+s")
        assert yaml.safe_load(variables.read_text()) == {"vars": {"days": 4}}
        assert "# team defaults" in variables.read_text() and manifest.read_bytes() == project_bytes
        assert app.editor.text == "SELECT 11 " and not app.session.history and not (root / "target").exists()


@async_test
async def test_dbt_commands_distinguish_missing_home_from_missing_model(sources):
    app = DataPugApp(Session(sources))
    async with app.run_test(size=(120, 42)) as pilot:
        app.editor.load_text("SELECT 19 ")
        app.editor.move_cursor(app.editor.document.end)
        app.editor.focus()
        await pilot.press("backslash", *"dbt")
        assert not app.palette.suggestions_visible
        await pilot.press("backspace", "backspace", "backspace", "backspace")
        assert app.editor.text == "SELECT 19 "
        assert app.set_dbt_enabled(True)
        for action, notice in (
            ("dbt-new-file", "Open a dbt project home first"),
            ("dbt-new-model", "Open a dbt project home first"),
            ("dbt-vars", "Open a dbt project home first"),
            ("dbt-move-model", "Open a dbt project home first"),
            ("dbt-compile-project", "Open a dbt project home first"),
            ("dbt-compile", "No indexed SQL models"),
            ("dbt-preview", "No indexed SQL models"),
            ("dbt-preview-cte", "Open a model from this workspace"),
            ("dbt-run", "No indexed models"),
            ("dbt-run-with-deps", "No indexed models"),
            ("dbt-build", "No indexed models"),
            ("dbt-test", "No indexed models"),
        ):
            await command(app, pilot, action)
            assert notice in str(app.query_one("#status", Static).content), action
            assert app.editor.has_focus and not app.runs.records and not app.session.history


@async_test
async def test_dbt_palette_reviews_model_scope_without_starting_on_highlight(tmp_path):
    root = project(tmp_path)
    models = ["models/a.sql", "models/b.sql"]
    for path in models:
        put(root, path, "select 1\n")
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(140, 48)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.press("ctrl+n")
        app.editor.load_text("SELECT 43")
        for action, scope in (
            ("dbt-run", "This model only"), ("dbt-test", "Test model"),
            ("dbt-build", "Build model and tests"), ("dbt-run-with-deps", "Model + predecessors (ancestors)"),
        ):
            await command(app, pilot, action)
            choices = app.query_one("#dbt-run-models", OptionList)
            assert choices.has_focus and [str(option.prompt) for option in choices.options] == models
            assert scope in str(choices.parent.query_one(Static).content)
            await pilot.press("down", "escape")
            assert not list(app.query("#dbt-run-models"))
        for action in ("dbt-preview", "dbt-compile"):
            await command(app, pilot, action)
            choices = app.screen.query_one("#dbt-models", OptionList)
            assert [str(option.prompt) for option in choices.options] == models
            await pilot.press("down", "escape")
        assert app.editor.text == "SELECT 43" and not app.session.history and not app.runs.records
        assert not (root / "target").exists() and not (root / "logs").exists()


@async_test
async def test_dbt_deps_command_installs_only_after_review_without_network(tmp_path):
    root = project(tmp_path, extra={"version": "1.0.0", "config-version": 2})
    put(root, "packages.yml", "packages:\n  - local: vendor/local_demo\n")
    package = put(root, "vendor/local_demo/dbt_project.yml", "name: local_demo\nversion: '1.0.0'\nconfig-version: 2\n")
    installed = root / "dbt_packages/local_demo/dbt_project.yml"
    lock = root / "package-lock.yml"
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(120, 46)) as pilot:
        await pilot.press("ctrl+n")
        app.editor.load_text("SELECT 73")
        await command(app, pilot, "dbt-deps")
        await pilot.press("escape")
        assert not installed.exists() and not lock.exists()
        await command(app, pilot, "dbt-deps")
        assert await pilot.click("#dbt-deps-install")
        dismiss = app.screen.query_one("#dbt-run-dismiss", Button)
        async with asyncio.timeout(30):
            while str(dismiss.label) != "Close":
                await pilot.pause()
        message = str(app.screen.query_one("#dbt-message", Static).content)
        assert "Exit 0" in message, message
        assert installed.read_bytes() == package.read_bytes()
        assert yaml.safe_load(lock.read_text())["packages"] == [{"local": "vendor/local_demo", "name": "local_demo"}]
        await pilot.wait_for_scheduled_animations()
        assert await pilot.click(dismiss)
        assert app.screen is app.screen_stack[0]
        assert app.editor.text == "SELECT 73" and not app.session.history


@async_test
async def test_compiled_counterpart_command_returns_to_the_same_authored_position(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "demo", "version": "1.0.0", "config-version": 2})
    # This project has no macros or warehouse reads; dbt compiles literal SQL offline.
    put(root, "profiles.yml", "demo:\n  target: dev\n  outputs:\n"
        "    dev: {type: postgres, host: 127.0.0.1, port: 1, user: nobody, pass: unused, "
        "dbname: demo, schema: local, threads: 1}\n")
    monkeypatch.setenv("DBT_POPULATE_CACHE", "false")
    text = "select 37 as answer"
    model = put(root, "models/answer.sql", text)
    app = DataPugApp(Session(dbt_root=root))
    async with app.run_test(size=(150, 50)) as pilot:
        app.open_dbt_file(str(root), "models/answer.sql")
        await app.workers.wait_for_complete()
        await command(app, pilot, "dbt-compile")
        assert await pilot.click("#dbt-run-start")
        compiled = app.query_one("#dbt-compiled-sql", TextArea)
        async with asyncio.timeout(30):
            while not compiled.is_on_screen:
                await pilot.pause()
        assert compiled.read_only and compiled.text == model.read_text() == text
        app.editor.focus()
        app.editor.move_cursor((0, 7))
        await pilot.press("alt+f12")
        await app.workers.wait_for_complete()
        assert compiled.has_focus and compiled.cursor_location == (0, 7)
        await pilot.press("alt+f12")
        await app.workers.wait_for_complete()
        assert app.editor.has_focus and app.editor.cursor_location == (0, 7)

        app.editor.move_cursor(app.editor.document.end)
        app.post_message(events.Paste("\\dbt-compiled-counterpart"))
        await pilot.press("ctrl+space")
        assert app.palette.suggestions_visible and app.palette.view.labels == ["dbt compiled counterpart"]
        # Exercise the same idle-save boundary as a user pausing to read the command.
        app._flush_workspace(background=True)
        assert model.read_text() == text
        await pilot.press(app.session.completion_keys["completion_accept"])
        await app.workers.wait_for_complete()
        assert compiled.has_focus and compiled.cursor_location == compiled.document.end
        await pilot.press("alt+f12")
        await app.workers.wait_for_complete()
        assert app.editor.has_focus and model.read_text() == app.editor.text == text
        await pilot.press("space", "alt+f12")
        await app.workers.wait_for_complete()
        assert app.editor.has_focus and "stale" in str(app.query_one("#dbt-compiled-status", Static).content)
        assert not app.session.history
