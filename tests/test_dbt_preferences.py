"""Model section settings belong to a source workspace, not its project or dialect."""
import json
from dataclasses import asdict, replace

import pytest
from textual.widgets import OptionList

from datapug.dbt_preferences import DbtPreferences
from datapug.engine import DataSource
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen
from tests.test_native_tui import async_test


@async_test
async def test_settings_save_model_sections_per_workspace(tmp_path, parquet_source):
    offline = DataSource("offline", "Offline", "", "disconnected", "postgres")
    state = tmp_path / "state"
    session = Session({offline.id: offline, parquet_source.id: parquet_source}, data_dir=state)
    app = DataPugApp(session)
    async with app.run_test(size=(110, 36)) as pilot:
        sql = "-- authored SQL\nSELECT 1"
        app.editor.load_text(sql)
        await pilot.press("ctrl+comma")
        settings = app.screen
        assert isinstance(settings, SettingsScreen)
        sidebar = settings.query_one("#settings-sidebar", OptionList)
        menu = settings.query_one("#settings-menu", OptionList)

        async def open_category(category):
            sidebar.focus()
            sidebar.highlighted = sidebar.get_option_index(category)
            await pilot.pause()
            await pilot.press("right")
            assert menu.has_focus

        await open_category("dbt-preferences")
        assert [row.label for row in settings.rows] == ["Model config", "Inputs", "Transformations", "Output", "Comments"]
        original = expected = session.dbt_preferences
        assert original == DbtPreferences() and not any(asdict(original).values())
        for index, row in enumerate(settings.rows):
            menu.highlighted = index
            await pilot.press("enter")
            expected = replace(expected, **{row.value: True})
            assert session.dbt_preferences == expected
            assert settings.rows[index].detail != row.detail
        assert asdict(original) == dict.fromkeys(asdict(expected), False)
        assert not session.dbt_enabled and app.editor.text == sql

        await open_category("sources")
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == parquet_source.id)
        await pilot.press("enter")
        second_key = session.source_key()
        assert session.source is parquet_source
        await open_category("dbt-preferences")
        assert session.dbt_preferences == DbtPreferences()
        menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == "final_cte")
        await pilot.press("enter", "escape", "escape")
        assert session.dbt_preferences == DbtPreferences(final_cte=True)
        assert not session.dbt_enabled

    restored = Session(data_dir=state)
    assert restored.source_key() == second_key
    assert restored.dbt_preferences == DbtPreferences(final_cte=True)
    restored.restore_source(offline.id)
    assert restored.dbt_preferences == expected
    saved = json.loads((state / "workspace.json").read_text(encoding="utf-8"))
    assert saved["source_workspaces"][offline.id]["dbt_preferences"] == asdict(expected)
    assert saved["source_workspaces"][second_key]["dbt_preferences"] == asdict(DbtPreferences(final_cte=True))
    assert any(page["document"] == sql and page["source"] == offline.id for page in saved["pages"])


def test_legacy_workspace_defaults_without_writing_on_load(tmp_path):
    session = Session(data_dir=tmp_path)
    session.save_workspace(document="SELECT 7")
    path = tmp_path / "workspace.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    workspace = saved["source_workspaces"][session.source_key()]
    workspace.pop("dbt_preferences", None)
    legacy = json.dumps(saved, separators=(",", ":")).encode("utf-8")
    path.write_bytes(legacy)

    restored = Session(data_dir=tmp_path)
    assert not restored.workspace_error
    assert restored.workspace["document"] == "SELECT 7"
    assert restored.dbt_preferences == DbtPreferences()
    assert path.read_bytes() == legacy


@pytest.mark.parametrize("invalid", [None, {"config_header": 1}, {"unknown": False}])
def test_invalid_preferences_preserve_original_workspace(tmp_path, invalid):
    session = Session(data_dir=tmp_path)
    session.save_workspace(document="SELECT 8")
    path = tmp_path / "workspace.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["source_workspaces"][session.source_key()]["dbt_preferences"] = invalid
    original = json.dumps(saved).encode("utf-8")
    path.write_bytes(original)

    restored = Session(data_dir=tmp_path)
    assert restored.workspace_error
    with pytest.raises(ValueError, match="Local saves are disabled"):
        restored.save_workspace(document="SELECT 9")
    assert path.read_bytes() == original
