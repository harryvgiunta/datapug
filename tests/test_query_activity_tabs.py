"""The query orbit follows the submitting document, not the selected tab or its title."""
from pathlib import Path
from time import monotonic

from textual.app import App, ComposeResult
from textual.containers import Horizontal
from textual.widgets import Button, Static, TextArea

from datapug.tui.page_details import CurrentPageTab, PinnedPageTabs
from datapug.tui.query_activity import OrbitMark
from tests.test_native_tui import async_test


class TabHost(App):
    CSS_PATH = Path(__file__).resolve().parents[1] / "datapug" / "tui" / "app.tcss"

    def compose(self) -> ComposeResult:
        with Horizontal(id="page-pin-bar"):
            with PinnedPageTabs(id="pinned-pages"):
                with CurrentPageTab(classes="document-tab", id="active-page-tab"):
                    yield OrbitMark("▤", id="file-mark")
                    yield Static("orders", id="page-title")
        yield TextArea("select 1", id="editor")


def is_orbit(mark: OrbitMark) -> bool:
    glyph = str(mark.render())
    return mark.is_on_screen and len(glyph) == 1 and "\u2801" <= glyph <= "\u28ff"


@async_test
async def test_unpinned_owner_gets_only_a_temporary_compact_tab():
    owner = {"id": "one", "dbt_file": {"path": "models/orders.sql"}}
    twin = {"id": "two", "dbt_file": {"path": "tests/orders.sql"}, "pinned": True}
    pages = [owner, twin]
    app = TabHost()
    async with app.run_test() as pilot:
        tabs = app.query_one(PinnedPageTabs)
        current = app.query_one("#file-mark", OrbitMark)
        editor = app.query_one(TextArea)
        editor.focus()
        run = (owner["id"], monotonic())
        tabs.sync(pages, owner["id"], running=run)
        await pilot.pause()
        assert is_orbit(current)
        assert not is_orbit(tabs.query_one(".pinned-tab").query_one(OrbitMark))

        tabs.sync(pages, twin["id"], running=run)
        await pilot.pause()
        transient = tabs.query_one(".pinned-tab")
        caption = transient.query_one(".pinned-page", Button)
        assert (caption.name, caption.label.plain, str(caption.tooltip)) == ("one", "orders", "models/orders.sql")
        assert is_orbit(transient.query_one(OrbitMark)) and str(current.render()) == "▤"
        assert not list(transient.query(".pinned-page-close")) and editor.has_focus

        tabs.sync(pages, owner["id"], running=run)
        await pilot.pause()
        assert is_orbit(current) and tabs.query_one(".pinned-page").name == twin["id"]
        tabs.sync(pages, twin["id"], running=run)
        await pilot.pause()
        tabs.sync(pages, twin["id"])
        await pilot.pause()
        assert not list(tabs.query(".pinned-page")) and str(current.render()) == "▤"
        assert not owner.get("pinned") and editor.has_focus


@async_test
async def test_activity_changes_with_identical_pinned_entries():
    pages = [{"id": page_id, "title": "Same title", "pinned": True} for page_id in ("a", "b", "c")]
    app = TabHost()
    async with app.run_test() as pilot:
        tabs = app.query_one(PinnedPageTabs)
        current = tabs.query_one("#file-mark", OrbitMark)
        tabs.sync(pages, "a")
        await pilot.pause()
        pins = {tab.name: tab for tab in tabs.query(".pinned-tab")}
        owner_button = pins["b"].query_one(".pinned-page", Button)
        owner_button.focus()

        for owner in ("b", "c", "a", None):
            tabs.sync(pages, "a", running=(owner, monotonic()) if owner else None)
            await pilot.pause()
            assert {key for key, tab in pins.items() if is_orbit(tab.query_one(OrbitMark))} == (
                {owner} if owner in pins else set()
            )
            assert is_orbit(current) == (owner == "a")
            assert owner_button.has_focus and pins["b"].query_one(".pinned-page-close").is_on_screen
        assert str(current.render()) == "▤"
