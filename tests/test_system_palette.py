"""Exercise Textual's system palette in the IDE, separately from SQL completions."""
import asyncio
from xml.etree import ElementTree

from textual.command import CommandList, CommandPalette
from textual.events import DeliveryComplete, DeliveryFailed
from textual.widgets import HelpPanel

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_native_tui import async_test


async def open_palette(app, pilot):
    await pilot.press("ctrl+p")
    assert isinstance(app.screen, CommandPalette)
    await app.workers.wait_for_complete()
    await pilot.pause()
    return app.screen.query_one(CommandList)


def options(listing):
    return {str(option.hit.text): i for i, option in enumerate(listing.options)}


async def choose(pilot, listing, title):
    listing.highlighted = options(listing)[title]
    await pilot.press("enter")


@async_test
async def test_system_keys_theme_and_maximize_preserve_editor(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    sql = "SELECT 'palette_draft' AS result"
    async with app.run_test(size=(130, 40)) as pilot:
        screen = app.screen
        editor = app.editor
        editor.load_text(sql)
        editor.move_cursor((0, 7))
        editor.focus()
        await pilot.pause()
        original_size = editor.size
        listing = await open_palette(app, pilot)
        assert {"Theme", "Quit", "Keys", "Maximize", "Screenshot"} <= options(listing).keys()
        assert "Minimize" not in options(listing)
        # Escape must not dispatch the highlighted command.
        listing.highlighted = options(listing)["Quit"]
        await pilot.press("escape")
        assert app.screen is screen and editor.has_focus

        await choose(pilot, await open_palette(app, pilot), "Maximize")
        assert screen.maximized is editor and editor.size.width > original_size.width
        listing = await open_palette(app, pilot)
        assert "Maximize" not in options(listing) and "Minimize" in options(listing)
        await choose(pilot, listing, "Minimize")
        assert screen.maximized is None and editor.size == original_size and editor.has_focus

        await choose(pilot, await open_palette(app, pilot), "Keys")
        assert screen.query_one(HelpPanel).is_on_screen
        await choose(pilot, await open_palette(app, pilot), "Keys")
        assert not list(screen.query(HelpPanel)) and editor.has_focus

        old_theme = app.theme
        await choose(pilot, await open_palette(app, pilot), "Theme")
        assert isinstance(app.screen, CommandPalette)
        await pilot.press("escape")
        assert app.screen is screen and app.theme == old_theme
        old_background = screen.styles.background
        await choose(pilot, await open_palette(app, pilot), "Theme")
        await pilot.press(*"textual-light")
        await app.workers.wait_for_complete()
        themes = app.screen.query_one(CommandList)
        await choose(pilot, themes, "textual-light")
        assert app.screen is screen and app.theme == "textual-light" and screen.styles.background != old_background
        assert editor.has_focus and editor.text == sql and editor.cursor_location == (0, 7)
        assert not app.session.history


@async_test
async def test_system_screenshot_delivers_workspace_svg_and_quit_flushes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("textual.app.user_downloads_path", lambda: tmp_path)
    delivered = asyncio.get_running_loop().create_future()
    app = DataPugApp(Session(data_dir=tmp_path / "state"))

    def observe(event):
        if isinstance(event, (DeliveryComplete, DeliveryFailed)) and event.name == "screenshot" and not delivered.done():
            delivered.set_result(event)

    sql = "SELECT 'PALETTEFILEVISIBLE'"
    async with app.run_test(size=(130, 40), message_hook=observe) as pilot:
        app.editor.load_text(sql)
        listing = await open_palette(app, pilot)
        listing.highlighted = options(listing)["Screenshot"]
        await pilot.press("escape")
        assert not list(tmp_path.glob("*.svg"))
        await choose(pilot, await open_palette(app, pilot), "Screenshot")
        receipt = await asyncio.wait_for(delivered, timeout=5)
        assert isinstance(receipt, DeliveryComplete), receipt
        path = receipt.path
        assert path.parent == tmp_path and path.suffix == ".svg"
        assert list(tmp_path.glob("*.svg")) == [path]
        root = ElementTree.parse(path).getroot()
        assert root.tag == "{http://www.w3.org/2000/svg}svg"
        text = "".join("".join(node.itertext()) for node in root.iter("{http://www.w3.org/2000/svg}text"))
        assert "PALETTEFILEVISIBLE" in text and "Screenshot" not in text
        assert app.editor.text == sql and not app.session.history

        await choose(pilot, await open_palette(app, pilot), "Quit")
        assert not app.is_running
    assert Session(data_dir=tmp_path / "state").workspace["document"] == sql
