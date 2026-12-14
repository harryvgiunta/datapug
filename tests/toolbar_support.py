"""Operate the query toolbar through its visible Textual controls."""
from textual.widgets import OptionList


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
    """Activate a Run command, including when it is already the current one."""
    await pilot.pause()
    assert await pilot.click("#run-arrow")
    options = app.screen.query_one("#run-action-list", OptionList)
    ids = {option.id for option in options.options}
    if mode not in ids and "back" in ids:
        await pilot.press("escape")
    if mode not in {option.id for option in options.options}:
        await pilot.press(*mode)
    assert not options.get_option(mode).disabled
    options.highlighted = options.get_option_index(mode)
    await pilot.press("enter")
    await pilot.pause()


def assert_empty_editor(app):
    assert app.query_one("#editor-slot").is_on_screen and app.query_one("#editor-empty").is_on_screen
    assert not app.editor.is_on_screen and not app.editor.has_focus
    frame = app.screen._compositor.render_full_update().render_segments(app.console)
    assert "No files open" in frame
