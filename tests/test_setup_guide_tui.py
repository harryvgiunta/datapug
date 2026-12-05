"""Drive first launch and replay through the real forms without live credentials."""
import asyncio
from threading import Event

from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, Switch

from datapug.storage import SettingsStore
from datapug.tui.add_source import AddSourceModal
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DBTScreen
from datapug.tui.dbt_setup import DbtSetupScreen
from datapug.tui.session import Session
from datapug.tui.settings import AIProviderScreen, DefaultRowsScreen, SettingsScreen
from datapug.tui.setup_guide import SetupGuide
from datapug.tui.setup_parade import ParadeStage
from datapug.tui.setup_soundcheck import KeyRehearsal
from datapug.tui.splash import PugSplash
from tests.test_dbt_exchange import project


async def activate(app, pilot, selector):
    button = app.screen.query_one(selector, Button)
    assert not button.disabled and button.display, selector
    button.focus()
    await pilot.press("enter")
    await pilot.pause()


def test_small_terminal_skip_restart_and_settings_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(PugSplash, "DURATION", 60)

    async def scenario():
        app = DataPugApp(Session(data_dir=tmp_path), show_opening=True)
        async with app.run_test(size=(40, 16)) as pilot:
            guide = app.screen
            assert isinstance(guide, SetupGuide) and guide.step == 0
            assert not list(app.query(PugSplash))
            await pilot.press("f5", "ctrl+o")
            assert app.screen is guide and not app.session.history
            assert await pilot.click("#guide-next") and guide.step == 1
            assert await pilot.click("#guide-back") and guide.step == 0
            assert await pilot.click("#guide-skip")
            assert app.editor.has_focus and not app.editor.text
            assert not app.session.source_connected() and not app.session.dbt_enabled and not app.session.ai_providers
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
            assert isinstance(app.screen, SetupGuide)
            await pilot.press("escape")
            assert app.editor.has_focus and app.editor.text == "my existing draft" and not app.session.history

    asyncio.run(scenario())


def test_real_source_settings_and_dbt_project_survive_finish(tmp_path, parquet_source, credential_backend):
    root = project(tmp_path)
    project_config = (root / "dbt_project.yml").read_bytes()
    directory = tmp_path / "app-state"

    async def scenario():
        session = Session(data_dir=directory)
        app = DataPugApp(session, show_opening=True)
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
            for _ in range(3):
                await activate(app, pilot, "#guide-next")
            rehearsal = guide.query_one(KeyRehearsal)
            assert rehearsal.has_focus
            page_ids = [p["id"] for p in session.workspace["pages"]]
            for key, meaning in (("f5", "Run"), ("ctrl+g", "Accept suggestion"), ("f4", "AI completion"),
                                 ("ctrl+n", "New query"), ("shift+f7", "Toggle section at caret"),
                                 ("alt+enter", "Add missing source")):
                await pilot.press(key)
                assert meaning in str(rehearsal.content) and app.screen is guide
            await pilot.press("f5", "f5", "ctrl+g")
            assert not rehearsal.virtuoso
            await pilot.press("ctrl+space")
            assert rehearsal.virtuoso
            await activate(app, pilot, "#guide-next")
            await activate(app, pilot, "#guide-back")
            assert rehearsal.virtuoso and guide.step == 3
            await pilot.press("escape")
            assert app.editor.has_focus and not app.editor.text and not session.history
            assert [p["id"] for p in session.workspace["pages"]] == page_ids
            assert not session.source_connected() and not session.ai_completion and not session.ai_providers

    asyncio.run(scenario())


def test_biscuit_passport_quiet_mode_and_compact_controls(tmp_path):
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session, show_opening=True)
    app.animation_level = "none"

    async def scenario():
        async with app.run_test(size=(40, 16)) as pilot:
            await pilot.pause()
            guide = app.screen
            assert isinstance(guide, SetupGuide)
            stage = guide.query_one(ParadeStage)
            assert stage.region.height == 2 and not stage.stamp_count
            assert await pilot.click("#guide-parquet") and isinstance(app.screen, AddSourceModal)
            await pilot.press("escape")
            assert app.screen is guide and not stage.stamp_count
            assert await pilot.click("#guide-encore")
            assert await pilot.click("#guide-encore") and stage.stamp_count == 1
            assert await pilot.click("#guide-fanfare")
            assert not stage.display and not guide.query_one("#guide-encore", Button).display
            assert await pilot.click("#guide-next") and guide.step == 1
            assert await pilot.click("#guide-back") and guide.step == 0
            guide.query_one("#guide-fanfare", Checkbox).focus()
            await pilot.press("space")
            assert stage.display and stage.stamp_count == 1

            for stop in range(1, 6):
                assert await pilot.click("#guide-next") and guide.step == stop
                assert stage.stamp_count == stop  # Visiting a stop isn't a performance.
                assert await pilot.click("#guide-encore") and stage.stamp_count == stop + 1
            assert await pilot.click("#guide-next") and app.editor.has_focus
            assert session.setup_guide == "completed" and not session.history and not app.editor.text
            assert not session.source_connected() and not session.dbt_enabled and not session.ai_providers

            app.action_setup_guide()
            await pilot.pause()
            assert app.screen.query_one(ParadeStage).stamp_count == 0
            await pilot.press("escape")
            assert app.editor.has_focus

    asyncio.run(scenario())


def test_navigation_chord_is_not_required_for_the_golden_baton(tmp_path):
    session = Session(data_dir=tmp_path)
    session.update_settings(completion_keys={"completion_accept": "tab"})
    app = DataPugApp(session)
    app.animation_level = "none"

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

            toggle = guide.query_one("#guide-fanfare", Checkbox)
            notes = (session.completion_keys["completion_next"], "ctrl+space", "f5")
            toggle.focus()
            await pilot.press("space")
            band.focus()
            await pilot.press(*notes)
            assert not band.virtuoso and "Run" in str(band.content)

            toggle.focus()
            await pilot.press("space")
            band.focus()
            await pilot.press(*notes)
            assert band.virtuoso and app.screen is guide
            await pilot.press("escape")
            assert app.editor.has_focus and not app.editor.text and not session.history

    asyncio.run(scenario())
