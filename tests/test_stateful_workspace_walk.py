"""Seeded keyboard walks through the real workspace. Reproduce with the pytest seed ID."""
import asyncio
from random import Random
from threading import Event

import pytest
from textual.widget import Widget
from textual.widgets import DataTable, Input, OptionList, TextArea

from datapug.tui.app import DataPugApp
from datapug.tui.palette import CommandPalette
from datapug.tui.results import ResultsTable
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen
from tests.test_native_tui import async_test


def assert_frame(app, viewport, trace):
    screen = app.screen
    widgets = list(screen.query(Widget))
    focused = [w for w in widgets if w.has_focus]
    assert focused == [screen.focused] and screen.focused in screen.focus_chain, (trace, focused)
    assert screen.focused.is_on_screen and screen.focused.region.overlaps(screen.region), (trace, focused)
    assert app.size == screen.size == viewport, trace
    # Screen.render_lines paints only its background. Read the actual composited
    # cell strips (also the source of Textual screenshots), not CSS dimensions.
    frame = screen._compositor.render_strips()
    assert len(frame) == viewport[1] and all(row.cell_length == viewport[0] for row in frame), trace
    for widget in widgets:
        if isinstance(widget, TextArea):
            for row, col in (*widget.selection, widget.cursor_location):
                assert 0 <= row < widget.document.line_count, (trace, widget, row)
                assert 0 <= col <= len(widget.document.get_line(row)), (trace, widget, row, col)
        if isinstance(widget, Input):
            assert all(0 <= pos <= len(widget.value) for pos in widget.selection), (trace, widget)
        if isinstance(widget, DataTable):
            assert 0 <= widget.cursor_row < max(1, widget.row_count), (trace, widget)
            assert 0 <= widget.cursor_column < max(1, len(widget.columns)), (trace, widget)
        if isinstance(widget, ResultsTable):
            assert all(0 <= i < widget.row_count for i in widget.selected_rows), (trace, widget)
        if isinstance(widget, OptionList) and widget.highlighted is not None:
            assert 0 <= widget.highlighted < widget.option_count, (trace, widget)
        if isinstance(widget, CommandPalette) and widget.suggestions_visible:
            assert 0 <= widget.highlighted < len(widget.view.entries) == widget.option_count, trace
        if widget.is_scrollable and widget.is_on_screen:
            assert 0 <= widget.scroll_x <= widget.max_scroll_x, (trace, widget, widget.scroll_x, widget.max_scroll_x)
            assert 0 <= widget.scroll_y <= widget.max_scroll_y, (trace, widget, widget.scroll_y, widget.max_scroll_y)


@pytest.mark.parametrize('seed', [0x5E1E, 0xDA7A])
@async_test
async def test_mixed_workspace_walk(d1_source, d1_harness, seed):
    rng = Random(seed)
    viewport = (120, 36)
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    started, release = Event(), Event()
    db = d1_harness.connection
    db.execute('create table consequences (n integer)')

    def gate():
        started.set()
        if not release.wait(15):
            raise RuntimeError('Pilot did not release SQLite query')
        return 7

    db.create_function('hold_lane', 0, gate)
    async with app.run_test(size=viewport) as pilot:
        root, editor = app.screen, app.editor
        steps = []

        async def check(action):
            steps.append(action)
            await pilot.pause()
            assert_frame(app, viewport, (seed, len(steps), steps[-8:]))

        async def key(k):
            await pilot.press(k)
            await check(k)

        async def paste(text):
            app.copy_to_clipboard(text)
            await key('ctrl+v')

        async def replace_doc(text):
            assert editor.has_focus
            await key('ctrl+a')
            await paste(text)
            assert editor.text == text

        async def resize(size):
            nonlocal viewport
            viewport = size
            await pilot.resize_terminal(*size)
            await check(('resize', size))

        # Two distinguishable, pinned drafts give cycling an independent oracle.
        documents = ['\n'.join(f'-- left {line}' for line in range(80)), '-- right']
        await paste(documents[0])
        assert editor.cursor_location[0] == 79 and editor.scroll_y > 0
        bottom = editor.scroll_y
        await key('pageup')
        assert editor.cursor_location[0] < 79 and editor.scroll_y < bottom
        await key('pagedown')
        await key('ctrl+n')
        await paste(documents[1])
        page = 1

        async def switch_page():
            nonlocal page
            documents[page] = editor.text
            await key(rng.choice(['ctrl+pageup', 'ctrl+pagedown']))
            page = 1 - page
            assert editor.has_focus and editor.text == documents[page]

        async def ensure_editor():
            if not editor.has_focus:
                await switch_page()

        async def popup():
            await ensure_editor()
            await replace_doc('SEL')
            await key('ctrl+space')
            if viewport == (40, 10):
                # The compact header leaves room for a suggestion. Shrink to three editor
                # rows so the caret and a bordered suggestion genuinely cannot fit.
                assert app.palette.suggestions_visible and editor.content_region.contains_region(app.palette.region)
                assert app.palette.region.y > editor.cursor_screen_offset.y
                await resize((viewport[0], viewport[1] - editor.content_region.height + 3))
                assert not app.palette.suggestions_visible and editor.text == 'SEL'
                await resize((120, 36))
            assert app.palette.suggestions_visible and app.palette.view.labels[0] == 'SELECT'
            await key('down')
            await key('up')
            await key(session.completion_keys['completion_accept'])
            assert editor.text == 'SELECT ' and editor.cursor_location == (0, 7)
            await key('ctrl+space')
            assert app.palette.suggestions_visible
            await key('escape')
            assert not app.palette.suggestions_visible
            await key('escape')  # Restore completion after checking dismissal.
            assert app.palette.suggestions_visible

        async def command():
            await ensure_editor()
            before = rng.choice(['SELECT 1; ', '-- previous\n', ''])
            await replace_doc(before + '\\settings')
            await key('ctrl+space')
            assert app.palette.view.labels == ['Settings']
            await key(session.completion_keys['completion_accept'])
            assert isinstance(app.screen, SettingsScreen) and editor.text == before
            await key(rng.choice(['down', 'up']))
            await key('escape')
            assert app.screen is root and editor.has_focus

        async def modal():
            await key('f10')
            assert app.screen is not root
            await key(rng.choice(['end', 'down', 'home']))
            await key('escape')
            assert app.screen is root

        async def rows():
            await ensure_editor()
            add = rng.randrange(10, 100)
            await replace_doc(f'select id + {add}, label from records order by id')
            await key('f5')
            await app.workers.wait_for_complete()
            await check('SQL finished')
            grid = root.query_one('#results-table', ResultsTable)
            assert grid.raw_rows == ((1 + add, 'alpha'), (2 + add, 'beta'), (3 + add, None))
            if not grid.has_focus:
                await key('alt+2')
            assert grid.has_focus
            await key('shift+space')
            await key('shift+down')
            assert grid.selected_rows == {0, 1}
            await key('alt+2')
            assert editor.has_focus

        async def edit():
            await ensure_editor()
            for _ in range(4):
                await key(rng.choice(['s', 'x', 'space', 'backspace', 'left', 'right', 'shift+left', 'shift+end']))

        async def cancel():
            await ensure_editor()
            await replace_doc('select hold_lane(); insert into consequences values (1)')
            try:
                await key('ctrl+shift+f5')
                assert await asyncio.to_thread(started.wait, 5)
                await key('f8')
                assert session.busy
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await check('cancellation completed')
            assert not session.busy and db.execute('select n from consequences').fetchall() == []

        # Shuffle the transition families, not just their input data. Each run
        # retains its draft, page, focus, completion mode and viewport throughout.
        bag = [popup, command, modal, rows, edit, switch_page] * 3 + [cancel]
        sizes = [(200, 50), (40, 10), (80, 24)]
        bag.extend(sizes)
        rng.shuffle(bag)
        for action in bag:
            if isinstance(action, tuple):
                await resize(action)
            else:
                await action()
        assert sum(step not in ('SQL finished', 'cancellation completed') for step in steps) >= 100
