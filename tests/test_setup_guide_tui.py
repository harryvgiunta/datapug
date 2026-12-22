"""Drive first launch and replay through the real forms without live credentials."""
import asyncio
from threading import Event

import pytest
from textual import events
from textual.containers import VerticalScroll
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, Switch

from datapug.engine import close_source
from datapug.storage import SettingsStore
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt import DBTScreen
from datapug_dbt.tui.dbt_setup import DbtSetupScreen, OpenDbtProject
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen, DefaultRowsScreen, SettingsScreen
from datapug.tui.setup_guide import ExampleProject, SetupGuide
from datapug.tui.setup_soundcheck import KeyRehearsal
from datapug.tui.splash import PugSplash
from tests.test_dbt_exchange import project


async def activate(app, pilot, selector):
    button = app.screen.query_one(selector, Button)
    assert not button.disabled and button.display, selector
    async with asyncio.timeout(3):
        while button.has_class("-active"):
            await pilot.pause(.03)
    button.focus()
    await pilot.press("enter")
    await pilot.pause()


def test_small_terminal_skip_restart_and_settings_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(PugSplash, "DURATION", 60)

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path), show_opening=True)
        async with app.run_test(size=(40, 16)) as pilot:
            assert isinstance(app.get_widget_at(0, 0)[0], PugSplash)
            await pilot.press("escape")  # Dismiss the portrait, not the guide underneath it.
            guide = app.screen
            assert isinstance(guide, SetupGuide) and guide.welcome
            trial = guide.query_one("#guide-try", Button)
            assert trial.has_focus and str(trial.label) == "Try DataPug"
            assert not guide.query_one("#guide-progress").display
            assert app.get_widget_at(*trial.content_region.center)[0] is trial
            assert not list(app.query(PugSplash))
            await pilot.press("f5", "ctrl+o")
            assert app.screen is guide and not app.session.history
            assert await pilot.click("#guide-next") and not guide.welcome and guide.step == 0
            assert await pilot.click("#guide-next") and guide.step == 1
            assert await pilot.click("#guide-back") and guide.step == 0
            assert await pilot.click("#guide-back") and guide.welcome and trial.has_focus
            assert await pilot.click("#guide-skip")
            assert app.editor.has_focus and not app.editor.text
            assert not app.session.source_connected() and not app.session.dbt_enabled and not app.session.ai_providers
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            status = app.query_one("#results-status", Static)
            assert app.editor.is_on_screen and app.screen.get_widget_at(*status.region.center)[0] is status
            assert 'Run SQL' in status.render_line(0).text and not app.session.history
        assert SettingsStore(tmp_path).document["setup_guide"] == "skipped"

        app = DataPugApp(Session(data_dir=tmp_path), show_opening=True)
        async with app.run_test(size=(100, 35)) as pilot:
            await pilot.press("escape")  # Dismiss the returning-user splash, not the Settings shortcut.
            assert not isinstance(app.screen, SetupGuide) and app.editor.has_focus
            app.editor.load_text("my existing draft")
            await pilot.press("ctrl+comma")
            settings = app.screen
            assert isinstance(settings, SettingsScreen)
            menu = settings.query_one("#settings-menu", OptionList)
            menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.label == "Setup guide")
            menu.focus()
            await pilot.press("enter")
            assert isinstance(app.screen, SetupGuide) and not app.screen.welcome
            await pilot.press("escape")
            assert app.editor.has_focus and app.editor.text == "my existing draft" and not app.session.history

    asyncio.run(scenario())


def test_welcome_connect_cancel_and_use_parquet(tmp_path, parquet_source):
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session, show_opening=True)

    async def scenario():
        async with app.run_test(size=(100, 36)) as pilot:
            await pilot.press("escape")
            welcome = app.screen
            assert isinstance(welcome, SetupGuide) and welcome.welcome
            await pilot.press("down")  # Project
            for backend in ("postgres", "d1"):
                await pilot.press("down", "enter")
                assert isinstance(app.screen, AddSourceModal)
                assert app.screen.query_one("#source-backend", Select).value == backend
                await pilot.press("escape")
                assert app.screen is welcome and not session.source_connected() and not session.setup_guide
            await pilot.press("down", "enter")
            app.screen.query_one("#parquet-path", Input).value = parquet_source.connection_key
            await activate(app, pilot, "#add")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen is app.screen_stack[0] and app.editor.has_focus
            assert session.source_connected() and session.source_key() == parquet_source.connection_key
            assert session.setup_guide == "completed" and not session.history
        close_source(session.source)

    asyncio.run(scenario())


@pytest.mark.parametrize("replay", [False, True])
def test_welcome_project_invalid_cancel_then_open_subdirectory(tmp_path, replay):
    root = project(tmp_path)
    config = (root / "dbt_project.yml").read_bytes()
    state = tmp_path / "state"
    session = Session(data_dir=state)
    app = DataPugApp(session, show_opening=not replay, start_setup=replay)

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            if not replay:
                await pilot.press("escape")
            welcome = app.screen
            assert await pilot.click("#guide-project")
            form = app.screen
            assert isinstance(form, OpenDbtProject)
            field = form.query_one("#dbt-project-dir", Input)
            assert field.has_focus
            field.value = str(tmp_path / "missing")
            await pilot.press("enter")
            assert app.screen is form and str(form.query_one("#dbt-message", Static).content)
            await pilot.press("escape")
            assert app.screen is welcome and not session.dbt_enabled and not session.setup_guide
            await pilot.press("enter")
            app.screen.query_one("#dbt-project-dir", Input).value = str(root / "models")
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen is app.screen_stack[0] and app.editor.has_focus
            assert session.source_key().startswith("dbt:") and session.dbt_project_dir == str(root)
            assert not session.source_connected() and not session.history and not app.runs.records
            assert (root / "dbt_project.yml").read_bytes() == config and not (root / "target").exists()
        restored = Session(data_dir=state)
        assert restored.dbt_project_dir == str(root) and restored.setup_guide == "completed"
        assert not restored.offer_setup_guide

    asyncio.run(scenario())


def test_real_source_settings_and_dbt_project_survive_finish(tmp_path, parquet_source, credential_backend):
    root = project(tmp_path)
    project_config = (root / "dbt_project.yml").read_bytes()
    directory = tmp_path / "app-state"

    async def scenario():
        session = Session(data_dir=directory)
        app = DataPugApp(session, start_setup=True)
        async with app.run_test(size=(112, 42)) as pilot:
            guide = app.screen
            assert isinstance(guide, SetupGuide)
            for backend in ("postgres", "d1"):
                await activate(app, pilot, "#guide-" + backend)
                form = app.screen
                assert isinstance(form, AddSourceModal) and form.query_one("#source-backend", Select).value == backend
                await pilot.press("escape")
                assert app.screen is guide and guide.step == 0 and not session.source_connected()
            await activate(app, pilot, "#guide-parquet")
            app.screen.query_one("#parquet-path", Input).value = parquet_source.connection_key
            await activate(app, pilot, "#add")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen is guide and session.source_connected() and session.dialect == "duckdb"
            source_key = session.source_key()

            await activate(app, pilot, "#guide-next")
            await activate(app, pilot, "#guide-page-name")
            app.screen.query_one("#guide-name-input", Input).value = "Inventory"
            await activate(app, pilot, "#guide-name-save")
            assert any(page["title"] == "Inventory" and page["source"] == source_key for page in session.workspace["pages"])
            await activate(app, pilot, "#guide-rows")
            assert isinstance(app.screen, DefaultRowsScreen)
            app.screen.query_one("#default-rows", Input).value = "17"
            await activate(app, pilot, "#rows-settings-save")
            assert app.screen is guide and guide.step == 1 and session.default_rows == 17
            await activate(app, pilot, "#guide-panes")
            assert isinstance(app.screen, SettingsScreen) and app.screen.menu == "menus"
            settings = app.screen
            sidebar = settings.query_one("#settings-sidebar", OptionList)
            sidebar.highlighted = sidebar.get_option_index("workspace")
            await pilot.pause()
            choices = settings.query_one("#settings-menu", OptionList)
            choices.highlighted = next(i for i, row in enumerate(settings.rows) if row.action == "dbt-setup")
            choices.focus()
            await pilot.press("enter")
            assert isinstance(app.screen, DbtSetupScreen)
            await pilot.press("escape")
            assert app.screen is guide and guide.step == 1

            await activate(app, pilot, "#guide-next")
            assert not session.dbt_enabled and guide.query_one("#guide-dbt-home", Button).disabled
            await activate(app, pilot, "#guide-dbt-new")
            assert isinstance(app.screen, DbtSetupScreen)
            await pilot.press("escape")
            assert app.screen is guide and not session.dbt_enabled
            guide.query_one("#guide-dbt-enable", Switch).focus()
            await pilot.press("space")
            assert session.dbt_enabled
            await activate(app, pilot, "#guide-dbt-home")
            assert isinstance(app.screen, DBTScreen)
            app.screen.query_one("#dbt-project-dir", Input).value = str(root)
            await activate(app, pilot, "#dbt-open")
            assert app.screen is guide and guide.step == 2 and session.dbt_project_dir == str(root)
            assert (root / "dbt_project.yml").read_bytes() == project_config

            await activate(app, pilot, "#guide-next")
            await activate(app, pilot, "#guide-keys")
            assert isinstance(app.screen, SettingsScreen) and app.screen.menu == "keys"
            await pilot.press("escape")
            assert app.screen is guide and guide.step == 3
            await activate(app, pilot, "#guide-next")
            await activate(app, pilot, "#guide-provider")
            assert isinstance(app.screen, AIProviderScreen)
            await pilot.press("escape")
            assert app.screen is guide and not session.ai_providers
            await activate(app, pilot, "#guide-next")
            assert guide.step == 5
            await activate(app, pilot, "#guide-next")
            assert not isinstance(app.screen, SetupGuide) and app.editor.has_focus
            assert not session.history and not app.editor.text and not credential_backend.values
        restored = Session(data_dir=directory)
        assert not restored.offer_setup_guide and restored.source_key() == source_key
        assert restored.default_rows == 17 and restored.dbt_enabled and restored.dbt_project_dir == str(root)
        assert SettingsStore(directory).document["setup_guide"] == "completed"

    asyncio.run(scenario())


def test_replay_uses_manually_added_live_source_and_its_draft(tmp_path, parquet_source, d1_source, d1_harness):
    session = Session({d1_source.id: d1_source}, data_dir=tmp_path)
    app = DataPugApp(session)

    async def scenario():
        async with app.run_test(size=(92, 32)) as pilot:
            app.action_add_source()
            await pilot.pause()
            form = app.screen
            form.query_one("#source-backend", Select).value = "parquet"
            form.query_one("#parquet-path", Input).value = parquet_source.connection_key
            form.query_one("#display-name", Input).value = "Inventory [local]"
            await activate(app, pilot, "#add")
            await app.workers.wait_for_complete()
            await pilot.pause()
            inventory = session.source
            assert inventory.kind == "parquet"
            app.editor.load_text("SELECT label FROM data")
            assert app.select_source(d1_source.id)
            app.editor.load_text("DELETE FROM records")
            requests = len(d1_harness.requests)
            app.action_setup_guide()
            await pilot.pause()
            guide = app.screen

            for key in ("escape", "enter"):
                await activate(app, pilot, "#guide-existing-source")
                picker = app.screen.query_one(OptionList)
                assert picker.has_focus and picker.option_count == 2
                picker.highlighted = picker.get_option_index(inventory.id)
                await pilot.press(key)
                assert app.screen is guide and guide.step == 0
                if key == "escape":
                    assert session.source is d1_source and app.editor.text == "DELETE FROM records"

            assert session.source is inventory and app.editor.text == "SELECT label FROM data"
            assert inventory.display in str(guide.query_one("#guide-state", Static).content)
            for _ in range(6):
                await activate(app, pilot, "#guide-next")
            assert app.screen is app.screen_stack[0] and session.source is inventory
            assert not session.history and len(d1_harness.requests) == requests
        close_source(inventory)
        reopened = Session(data_dir=tmp_path)
        assert reopened.setup_guide == "completed" and reopened.source_key() == parquet_source.connection_key
        assert reopened.workspace["document"] == "SELECT label FROM data"

    asyncio.run(scenario())


def test_setup_cannot_hide_a_run_waiting_for_reconnect(tmp_path, parquet_source, monkeypatch):
    saved = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    saved.update_settings(source=parquet_source.id)
    saved.save_workspace(document="select 37", source=saved.source_key(), dialect="duckdb")
    session = Session(data_dir=tmp_path)
    started, release = Event(), Event()
    build = session.build_parquet_source

    def delayed(*args, **kwargs):
        started.set()
        if not release.wait(15):
            raise TimeoutError
        return build(*args, **kwargs)

    monkeypatch.setattr(session, "build_parquet_source", delayed)
    app = DataPugApp(session)

    async def scenario():
        try:
            async with app.run_test(size=(110, 40)) as pilot:
                assert await asyncio.to_thread(started.wait, 5)
                await pilot.press("f5")
                app.action_setup_guide()
                assert not isinstance(app.screen, SetupGuide)
                await pilot.press("f8")
                release.set()
                await app.workers.wait_for_complete()
                assert not session.history and app._main_outcome is None
        finally:
            release.set()

    asyncio.run(scenario())


def test_palette_replay_rehearses_live_bindings_without_dispatching(tmp_path):
    session = Session(data_dir=tmp_path)
    session.update_settings(completion_keys={"completion_accept": "ctrl+g"})
    app = DataPugApp(session)

    async def scenario():
        async with app.run_test(size=(86, 28)) as pilot:
            await pilot.press("backslash", "s", "e", "t", "u", "p", "ctrl+g")
            guide = app.screen
            assert isinstance(guide, SetupGuide)
            # From the first choice of each step, move through the footer to Next.
            for choices in (6, 5, 3):
                await pilot.press(*(["down"] * choices), "enter")
            rehearsal = guide.query_one(KeyRehearsal)
            assert rehearsal.has_focus
            page_ids = [p["id"] for p in session.workspace["pages"]]
            await pilot.press("enter")
            for key, meaning in (("down", "Next suggestion"), ("f5", "Run"), ("ctrl+g", "Accept suggestion"),
                                 ("f4", "AI completion"), ("ctrl+n", "New query"), ("shift+f7", "Toggle section at caret"),
                                 ("alt+enter", "Add missing source")):
                await pilot.press(key)
                assert meaning in str(rehearsal.content) and app.screen is guide
            await pilot.press("escape")
            assert app.editor.has_focus and not app.editor.text and not session.history
            assert [p["id"] for p in session.workspace["pages"]] == page_ids
            assert not session.source_connected() and not session.ai_completion and not session.ai_providers

    asyncio.run(scenario())


@pytest.mark.parametrize(("gesture", "size"), [("click", (40, 16)), ("ctrl+q", (90, 26))])
def test_timed_first_launch_exits_without_skipping_setup(tmp_path, monkeypatch, gesture, size):
    monkeypatch.setattr(PugSplash, "DURATION", 0.1)
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session, show_opening=True)

    async def scenario():
        async with app.run_test(size=size) as pilot:
            async with asyncio.timeout(3):
                while not isinstance(app.screen, SetupGuide):
                    await pilot.pause(0.02)
            await pilot.pause()
            guide = app.screen
            assert guide.welcome and guide.query_one("#guide-try").has_focus
            last = guide.query_one("#guide-parquet")
            assert app.get_widget_at(*last.region.center)[0] is last
            assert 0 <= guide.query_one("#guide-nav").region.y - last.region.bottom <= 2
            button = guide.query_one("#guide-exit", Button)
            point = button.content_region.offset
            assert app.get_widget_at(*point)[0] is button
            if gesture == "click":
                for event in (events.MouseDown, events.MouseUp):
                    app.post_message(event(None, *point, 0, 0, 1, False, False, False))
            else:
                app.post_message(events.Key("ctrl+q", None))
            async with asyncio.timeout(3):
                while app.is_running:
                    await asyncio.sleep(0.01)
            assert app.return_code == 0 and not session.history and not session.source_connected()
        assert SettingsStore(tmp_path).document["setup_guide"] == ""

    asyncio.run(scenario())


def test_example_picker_cancels_without_changing_workspace(tmp_path):
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session, start_setup=True)

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            guide = app.screen
            assert await pilot.click("#guide-example") and isinstance(app.screen, ExampleProject)
            checkbox = app.screen.query_one("#example-dbt", Checkbox)
            assert str(checkbox.label) == "make with example dbt project" and not checkbox.value
            assert checkbox.region.bottom <= app.screen.query_one("#example-postgres").region.y
            assert await pilot.click("#example-dbt")
            assert await pilot.click("#example-back") and app.screen is guide
            assert await pilot.click("#guide-example")
            assert not app.screen.query_one("#example-dbt", Checkbox).value
            assert await pilot.click("#example-postgres") and isinstance(app.screen, AddSourceModal)
            assert app.screen.query_one("#postgres-database", Input).value == "pagila"
            await pilot.press("escape")
            assert app.screen is guide and not session.source_connected() and not session.dbt_enabled
            assert not session.postgres_profiles and not session.history

    asyncio.run(scenario())


def test_compact_guide_keyboard_choices_and_back(tmp_path):
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session, start_setup=True)

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            guide = app.screen
            trial = guide.query_one("#guide-try", Button)
            assert trial.has_focus and str(trial.label) == "Try DataPug" and not guide.welcome
            await pilot.press("enter")
            assert isinstance(app.screen, DbtSetupScreen) and app.screen.example == "sqlite"
            await pilot.press("escape", "down", "enter")
            assert isinstance(app.screen, OpenDbtProject)
            await pilot.press("escape", "down")
            assert guide.query_one("#guide-postgres").has_focus
            await pilot.press("down", "enter")
            assert app.screen.query_one("#source-backend", Select).value == "d1"
            await pilot.press("escape", "right", "down", "enter")
            picker = app.screen
            assert isinstance(picker, ExampleProject) and picker.query_one("#example-dbt").has_focus
            await pilot.press("space")
            assert picker.query_one("#example-dbt", Checkbox).value
            await pilot.press("left", "enter")
            assert app.screen is guide and guide.query_one("#guide-example").has_focus
            await pilot.press("enter", "left", "enter")
            assert app.screen is guide and not session.dbt_enabled and not session.source_connected()
            await pilot.press("down", "enter")
            assert guide.step == 1 and guide.query_one("#guide-page-name").has_focus
            await pilot.press("down", "down", "down", "down", "enter")
            assert guide.step == 0 and trial.has_focus

    asyncio.run(scenario())


@pytest.mark.parametrize(("keys", "result"), [
    (("tab", "enter"), ("postgres", False)),
    (("space", "tab", "enter"), ("postgres", True)),
    (("right", "right", "enter"), ("sqlite", True)),
    (("up", "enter"), None),
])
def test_example_keyboard_result(tmp_path, keys, result):
    app = DataPugApp(Session(data_dir=tmp_path))

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            results = []
            app.push_screen(ExampleProject(), results.append)
            await pilot.pause()
            sqlite = app.screen.query_one("#example-sqlite", Button)
            assert str(sqlite.label) == "sqlite (no docker required)"
            assert app.get_widget_at(*sqlite.content_region.center)[0] is sqlite
            await pilot.press(*keys)
            assert results == [result]

    asyncio.run(scenario())


def test_project_only_guide_opens_named_workspace(tmp_path):
    root = project(tmp_path)
    session = Session(data_dir=tmp_path / "state", dbt_root=root)
    app = DataPugApp(session, start_setup=True)

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            guide = app.screen
            summary = str(guide.query_one("#guide-state", Static).content)
            assert root.name in summary and "no native source" in summary
            assert str(guide.query_one("#guide-next", Button).label) == "Continue setup"
            await pilot.press("up", "up")
            button = guide.query_one("#guide-skip", Button)
            assert button.has_focus and str(button.label) == "Open workspace"
            await pilot.press("enter")
            assert app.screen is not guide and app.editor.has_focus
            assert session.dbt_project_dir == str(root) and not session.source_connected()

    asyncio.run(scenario())


def test_compact_guide_keyboard_toggle_review_and_finish(tmp_path):
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session, start_setup=True)

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            guide = app.screen
            for choices in (6, 5):
                await pilot.press(*(["down"] * choices), "enter")
            assert guide.query_one("#guide-dbt-enable").has_focus
            await pilot.press("down")
            assert guide.query_one("#guide-dbt-new").has_focus  # Skip the disabled project settings.
            await pilot.press("up", "space", "down")
            assert session.dbt_enabled and guide.query_one("#guide-dbt-new").has_focus
            await pilot.press("down")
            assert guide.query_one("#guide-dbt-home").has_focus
            await pilot.press("down", "down", "enter")
            assert guide.query_one(KeyRehearsal).has_focus
            await pilot.press("down", "down", "down", "enter")
            assert guide.step == 4
            await pilot.press("down", "down", "down", "enter")
            assert guide.step == 5
            body = guide.query_one("#guide-body", VerticalScroll)
            await pilot.press("pagedown")
            assert body.scroll_y > 0
            await pilot.press("down", "right", "enter")
            assert app.screen is not guide and session.dbt_enabled

    asyncio.run(scenario())


def test_rehearsal_leaves_navigation_keys_available(tmp_path):
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session)

    async def scenario():
        async with app.run_test(size=(86, 28)) as pilot:
            app.action_setup_guide()
            await pilot.pause()
            guide = app.screen
            for _ in range(3):
                await activate(app, pilot, "#guide-next")
            band = guide.query_one(KeyRehearsal)
            assert band.has_focus and "Next suggestion" in str(guide.query_one("#guide-state", Static).content)
            await pilot.press("tab")
            assert not band.has_focus and app.screen is guide

            await pilot.press("escape")
            assert app.editor.has_focus and not app.editor.text and not session.history

    asyncio.run(scenario())
