"""Update policy is explicit, global, and never enabled by a failed save."""
import asyncio

import pytest
from textual.widgets import OptionList

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen


def test_notify_default_does_not_write_new_or_legacy_settings(tmp_path):
    session = Session(data_dir=tmp_path)
    assert session.update_mode == "notify"
    assert not session.settings_path.exists()

    minimal = b'{"version":4,"ai_providers":[],"entry_screen":false}\n'
    session.settings_path.write_bytes(minimal)
    restored = Session(data_dir=tmp_path)
    assert not restored.memory_error and not restored.entry_screen
    assert restored.update_mode == "notify"
    assert restored.settings_path.read_bytes() == minimal


@pytest.mark.parametrize("invalid", ["always", True, None, []])
def test_invalid_mode_cannot_replace_saved_preference(tmp_path, invalid):
    session = Session(data_dir=tmp_path)
    session.update_settings(update_mode="off")
    original = session.settings_path.read_bytes()
    with pytest.raises(ValueError, match="update_mode"):
        session.update_settings(update_mode=invalid)
    assert session.update_mode == "off" and session.settings_path.read_bytes() == original


@pytest.mark.parametrize("contents", [
    b'{"version":4,"ai_providers":[],"update_mode":"sometimes"}',
    b'{"version":4,"ai_providers":[],"update_mode":"auto","entry_screen":"invalid"}',
    b'{"update_mode":"auto",',
])
def test_unreadable_settings_disable_checks_and_preserve_original(tmp_path, contents):
    (tmp_path / "settings.json").write_bytes(contents)
    session = Session(data_dir=tmp_path)
    assert session.update_mode == "off" and session.memory_error
    with pytest.raises(ValueError, match="Cannot load local settings"):
        session.update_settings(update_mode="auto")
    assert session.settings_path.read_bytes() == contents


def test_stale_writer_cannot_enable_automatic_updates(tmp_path):
    stale = Session(data_dir=tmp_path)
    Session(data_dir=tmp_path).update_settings(update_mode="off")
    with pytest.raises(ValueError, match="changed outside"):
        stale.update_settings(update_mode="auto")
    assert stale.update_mode == "notify"
    assert Session(data_dir=tmp_path).update_mode == "off"


def test_another_session_can_revoke_queued_auto_update(tmp_path):
    running = Session(data_dir=tmp_path)
    assert not running.auto_update_authorized()
    running.update_settings(update_mode="auto")
    assert running.auto_update_authorized()
    other = Session(data_dir=tmp_path)
    assert other.auto_update_authorized()
    other.update_settings(update_mode="off")
    assert not other.auto_update_authorized()
    assert running.update_mode == "auto" and not running.auto_update_authorized()
    assert Session(data_dir=tmp_path).update_mode == "off"


@pytest.mark.parametrize("change", ["removed", "corrupt", "unreadable"])
def test_auto_update_requires_intact_settings_at_exit(tmp_path, change):
    session = Session(data_dir=tmp_path)
    session.update_settings(update_mode="auto")
    path = session.settings_path
    path.unlink()
    if change == "corrupt":
        path.write_bytes(b'{"update_mode":"auto",')
    elif change == "unreadable":
        path.mkdir()
    assert not session.auto_update_authorized()


def test_keyboard_update_choices_apply_only_on_enter_and_survive_restart(tmp_path):
    app = DataPugApp(Session(data_dir=tmp_path))

    async def scenario():
        async with app.run_test(size=(96, 32)) as pilot:
            await pilot.press("ctrl+comma", "right")
            settings = app.screen
            assert isinstance(settings, SettingsScreen)
            menu = settings.query_one("#settings-menu", OptionList)
            for mode, label in (("auto", "Automatically install after normal exit"),
                                ("off", "Off"), ("notify", "Check and notify")):
                previous = app.session.update_mode
                await pilot.press("home")
                while label not in menu.get_option_at_index(menu.highlighted).prompt.plain:
                    assert menu.highlighted < menu.option_count - 1, f"Missing choice: {label}"
                    await pilot.press("down")
                assert app.session.update_mode == previous
                await pilot.press("enter")
                assert "selected" in menu.get_option_at_index(menu.highlighted).prompt.plain
                assert app.session.update_mode == mode
                assert Session(data_dir=tmp_path).update_mode == mode

    asyncio.run(scenario())
