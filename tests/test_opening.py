"""Opening-art handoff into the native SQL workspace."""
import asyncio

import pytest
from textual import events

from datapug.cli import main
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.setup_guide import SetupGuide
from datapug.tui.splash import PugSplash


@pytest.mark.parametrize("gesture", ["type", "paste", "run key", "click over Run"])
def test_dismissal_preserves_intended_input_without_running(parquet_source, monkeypatch, gesture):
    # An overloaded test runner must not turn this into a test of the bare editor.
    monkeypatch.setattr(PugSplash, "DURATION", 60)
    session = Session({parquet_source.id: parquet_source})
    draft = "SELECT 1 FROM data;"
    session.save_workspace(document=draft, cursor=[0, 7], source=session.source_key(), dialect="duckdb")
    app = DataPugApp(session, show_opening=True)

    async def exercise():
        async with app.run_test(size=(100, 32)) as pilot:
            covered = app.query_one("#run-query").content_region.offset
            assert isinstance(app.get_widget_at(*covered)[0], PugSplash)
            expected = draft
            if gesture == "type":
                await pilot.press("2")
                expected = "SELECT 21 FROM data;"
            elif gesture == "paste":
                app.post_message(events.Paste("id + "))
                expected = "SELECT id + 1 FROM data;"
            elif gesture == "run key":
                await pilot.press("f5")
            else:
                # Pilot.click bypasses the driver's input routing in App.on_event.
                for event in (events.MouseDown, events.MouseUp):
                    app.post_message(event(None, *covered, 0, 0, 1, False, False, False))
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert not list(app.query(PugSplash))
            assert app.editor.has_focus and app.editor.text == expected
            assert not session.history and app._main_outcome is None

    asyncio.run(exercise())


@pytest.mark.parametrize("gesture", ["type", "paste", "connect key", "enter"])
def test_first_launch_dismissal_never_edits_or_advances_setup(tmp_path, monkeypatch, gesture):
    monkeypatch.setattr(PugSplash, "DURATION", 60)
    app = DataPugApp(Session(data_dir=tmp_path), show_opening=True)

    async def exercise():
        async with app.run_test(size=(100, 32)) as pilot:
            portrait = app.get_widget_at(50, 16)[0]
            assert isinstance(portrait, PugSplash)
            if gesture == "paste":
                app.post_message(events.Paste("select 1;"))
                await pilot.pause()
            else:
                await pilot.press({"type": "s", "connect key": "ctrl+o", "enter": "enter"}[gesture])
            assert isinstance(app.screen, SetupGuide) and app.screen.step == 0
            assert not app.editor.text and not app.session.history and not app.session.source_connected()

    asyncio.run(exercise())


def test_timed_opening_reveals_editor_and_respects_saved_opt_out(tmp_path, monkeypatch):
    monkeypatch.setattr(PugSplash, "DURATION", 0.15)

    async def exercise():
        Session(data_dir=tmp_path).save_workspace(document="returning draft")
        session = Session(data_dir=tmp_path)
        app = DataPugApp(session, show_opening=True)
        async with app.run_test(size=(40, 16)) as pilot:
            async with asyncio.timeout(5):
                while list(app.query(PugSplash)):
                    await pilot.pause(0.05)
            await pilot.pause()
            assert not list(app.query(PugSplash))
            assert app.editor.has_focus and app.editor.text == "returning draft" and not session.history
        session.update_settings(entry_screen=False)
        session = Session(data_dir=tmp_path)
        app = DataPugApp(session, show_opening=True)
        async with app.run_test(size=(40, 16)):
            assert not list(app.query(PugSplash)) and app.editor.has_focus

    asyncio.run(exercise())


def test_setup_cli_reopens_saved_workspace_without_connecting(tmp_path, parquet_source, monkeypatch):
    monkeypatch.setenv('DATAPUG_DATA_DIR', str(tmp_path))
    saved = Session({parquet_source.id: parquet_source})
    saved.update_settings(entry_screen=False, setup_guide='completed')
    saved.save_workspace(document='preserved draft', source=saved.source_key(), dialect='duckdb')

    async def exercise(app):
        async with app.run_test(size=(80, 28)) as pilot:
            assert isinstance(app.screen, SetupGuide) and not list(app.query(PugSplash))
            assert app.session.saved_source_profile(app.session.active_id) is not None
            await pilot.press('escape')
            assert app.editor.has_focus and app.editor.text == 'preserved draft'
            assert not app.session.source_connected() and not app.session.history

    monkeypatch.setattr(DataPugApp, 'reconnect_source', lambda *a, **kw: pytest.fail('setup attempted reconnect'))
    monkeypatch.setattr(DataPugApp, 'run', lambda app: asyncio.run(exercise(app)))
    main(['--setup'])


@pytest.mark.parametrize('other', [['.'], ['--migrate-from-pgtui'], ['--apply'], ['--connections-only']])
def test_setup_rejects_conflicting_launch_modes(other):
    with pytest.raises(SystemExit) as error:
        main(['--setup', *other])
    assert error.value.code == 2
