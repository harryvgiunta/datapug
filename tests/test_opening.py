"""Opening-art handoff into the native SQL workspace."""
import asyncio

import pytest
from textual import events

from pugtui.tui.app import PugTUIApp
from pugtui.tui.session import Session
from pugtui.tui.splash import PugSplash


@pytest.mark.parametrize("gesture", ["type", "paste", "run key", "click over Run"])
def test_dismissal_preserves_intended_input_without_running(parquet_source, monkeypatch, gesture):
    # An overloaded test runner must not turn this into a test of the bare editor.
    monkeypatch.setattr(PugSplash, "DURATION", 60)
    session = Session({parquet_source.id: parquet_source})
    draft = "SELECT 1 FROM data;"
    session.save_workspace(document=draft, cursor=[0, 7], source=session.source_key(), dialect="duckdb")
    app = PugTUIApp(session, show_opening=True)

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


def test_timed_opening_reveals_editor_and_respects_saved_opt_out(tmp_path, monkeypatch):
    monkeypatch.setattr(PugSplash, "DURATION", 0.15)

    async def exercise():
        session = Session(data_dir=tmp_path)
        app = PugTUIApp(session, show_opening=True)
        async with app.run_test(size=(40, 16)) as pilot:
            await pilot.pause(0.2)
            assert not list(app.query(PugSplash))
            assert app.editor.has_focus and not app.editor.text and not session.history
        session.update_settings(entry_screen=False)
        session = Session(data_dir=tmp_path)
        app = PugTUIApp(session, show_opening=True)
        async with app.run_test(size=(40, 16)):
            assert not list(app.query(PugSplash)) and app.editor.has_focus

    asyncio.run(exercise())
