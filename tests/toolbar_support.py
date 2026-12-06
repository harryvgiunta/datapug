"""Operate the query toolbar through its visible Textual controls."""
from textual.widgets import OptionList, Select


async def _open_actions(app, pilot):
    await pilot.pause()  # A page change can reposition the toolbar before the next click.
    assert await pilot.click("#query-actions")
    menu = app.screen.query_one("#query-action-list", OptionList)
    return menu


async def choose_action(app, pilot, key):
    menu = await _open_actions(app, pilot)
    assert not menu.get_option(key).disabled
    menu.highlighted = menu.get_option_index(key)
    menu.focus()
    await pilot.press("enter")
    await pilot.pause()


async def action_available(app, pilot, key):
    menu = await _open_actions(app, pilot)
    enabled = any(option.id == key and not option.disabled for option in menu.options)
    await pilot.press("escape")
    return enabled


async def choose_run_mode(app, pilot, mode):
    select = app.query_one("#run-mode", Select)
    await pilot.pause()
    await pilot.click(select)  # The hit belongs to the label or arrow inside the Select.
    assert select.expanded
    options = select.query_one(OptionList)
    options.highlighted = next(i for i, (_, value) in enumerate(select._options) if value == mode)
    await pilot.press("enter")
    assert select.value == mode and not select.expanded


def assert_empty_editor(app):
    assert app.query_one("#editor-slot").is_on_screen and app.query_one("#editor-empty").is_on_screen
    assert not app.editor.is_on_screen and not app.editor.has_focus
    frame = app.screen._compositor.render_full_update().render_segments(app.console)
    assert "No files open" in frame
