"""Completion contracts at the keyboard, catalog publication and terminal boundaries."""
import asyncio
from threading import Event

import pytest

from datapug.ai import sql_completion
from datapug.ai.sql_completion import AICompletion
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_completion_tui import async_test, configured, load_editor

pytestmark = pytest.mark.intellisense


def visible_columns(palette):
    if not palette.suggestions_visible:
        return set()
    return {entry.label for entry in palette.view.entries if entry.kind == 'column'}


async def until(pilot, condition):
    # Pump Textual's actual timers and layout until the user-visible transition.
    async with asyncio.timeout(5):
        while not condition():
            await pilot.pause()


def drawn(palette):
    return '\n'.join(palette.render_line(y).text for y in range(palette.content_size.height))


@async_test
async def test_typing_filters_and_wraps_at_bottom_right_after_resize(parquet_source):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    async with app.run_test(size=(148, 44)) as pilot:
        preamble = '-- preceding statement\n' * 45
        suffix = '\nFROM data d ORDER BY id'
        p = app.palette
        for size in ((148, 44), (80, 24)):
            await pilot.resize_terminal(*size)
            await pilot.pause()
            width = app.editor.scrollable_content_region.width - app.editor.gutter_width
            line = 'SELECT'.ljust(width - 8) + 'd.'
            prefix = preamble + line
            caret = (45, len(line))
            await load_editor(app, pilot, prefix + suffix, caret)
            await pilot.press('ctrl+space')
            viewport = app.editor.content_region.intersection(app.screen.region)
            point = app.editor.cursor_screen_offset
            assert app.editor.has_focus and point in viewport
            assert visible_columns(p) == {'d.id', 'd.label'}
            assert viewport.contains_region(p.region) and p.region.bottom <= point.y
            assert p.region.x < point.x and viewport.right - point.x < p.region.width
            assert 'd.id' in drawn(p) and 'd.label' in drawn(p)
            if p.details.display:
                assert viewport.contains_region(p.details.region) and p.details.region.bottom <= point.y

        assert p.highlighted == 0
        await pilot.press('up')
        assert p.highlighted == p.option_count - 1
        await pilot.press('down')
        assert p.highlighted == 0
        await pilot.press('l')
        await until(pilot, lambda: visible_columns(p) == {'d.label'})
        assert 'd.label' in drawn(p) and 'd.id' not in drawn(p)
        await pilot.press('backspace')
        await until(pilot, lambda: visible_columns(p) == {'d.id', 'd.label'})
        await pilot.press('i')
        await until(pilot, lambda: visible_columns(p) == {'d.id'})
        await pilot.press(app.session.completion_keys['completion_accept'])
        assert app.editor.text == prefix + 'id' + suffix
        assert app.editor.cursor_location == (caret[0], caret[1] + 2)
        assert app.session.run(app.editor.text, record=False).rows == [[1], [2], [3]]
        await pilot.press('ctrl+z')
        assert app.editor.text == prefix + 'i' + suffix
        assert not app.session.history


@pytest.mark.parametrize('withdraw', ['', 'dismiss', 'blur'])
@async_test
async def test_real_schema_reload_retargets_popup_while_typing(d1_source, d1_harness, withdraw):
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    async with app.run_test(size=(150, 46)) as pilot:
        prefix, suffix = 'SELECT r.', ' FROM records r ORDER BY id'
        await load_editor(app, pilot, prefix + suffix, (0, len(prefix)))
        await pilot.press('ctrl+space')
        assert visible_columns(app.palette) == {'r.id', 'r.label'}
        db = d1_harness.connection
        db.execute('ALTER TABLE records RENAME COLUMN label TO "Label Text"')
        db.execute('CREATE VIEW renamed_rows AS SELECT "Label Text" FROM records')
        started, release = asyncio.Event(), Event()
        loop = asyncio.get_running_loop()

        def hold_first_catalog_read(statement):
            if not release.is_set():
                loop.call_soon_threadsafe(started.set)
                release.wait(10)

        db.set_trace_callback(hold_first_catalog_read)
        try:
            assert await pilot.click('#refresh-schema')
            await asyncio.wait_for(started.wait(), 5)
            app.editor.focus()
            await pilot.press('l', 'x', 'backspace', 'a')
            await until(pilot, lambda: visible_columns(app.palette) == {'r.label'})
            assert app.editor.text == prefix + 'la' + suffix
            if withdraw == 'dismiss':
                await pilot.press('escape')
            elif withdraw == 'blur':
                app.query_one('#results-table').focus()
        finally:
            release.set()
            await app.workers.wait_for_complete()
            db.set_trace_callback(None)
        if withdraw:
            assert not app.palette.suggestions_visible and not app.palette.details.display
            assert app.editor.text == prefix + 'la' + suffix
            return
        await until(pilot, lambda: visible_columns(app.palette) == {'r.Label Text'})
        assert 'r.Label Text' in drawn(app.palette)
        await pilot.press(session.completion_keys['completion_accept'])
        assert app.editor.text == prefix + '"Label Text"' + suffix
        assert session.run(app.editor.text, record=False).rows == [['alpha'], ['beta'], [None]]
        lookup = 'SELECT * FROM renamed_row'
        await load_editor(app, pilot, lookup, (0, len(lookup)))
        await pilot.press('ctrl+space')
        assert 'renamed_rows' in drawn(app.palette)
        db.execute('DROP VIEW renamed_rows')
        assert await pilot.click('#refresh-schema')
        await app.workers.wait_for_complete()
        app.editor.focus()
        await pilot.press('ctrl+space')
        assert app.editor.text == lookup and not app.palette.suggestions_visible
        assert not session.history


@async_test
async def test_late_first_ai_response_cannot_replace_newer_preview(parquet_source, monkeypatch):
    started, release, late = asyncio.Event(), asyncio.Event(), asyncio.Event()
    received = []

    async def provider(config, request, **kwargs):
        received.append(request.document)
        if len(received) == 1:
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            late.set()
            return (AICompletion('id + 900', 'superseded'),)
        return (AICompletion('upper(label)', 'current proposal'),)

    monkeypatch.setattr(sql_completion, 'complete_sql', provider)
    session = configured(parquet_source)
    app = DataPugApp(session)
    async with app.run_test(size=(142, 46)) as pilot:
        tail = ' FROM data ORDER BY id'
        await load_editor(app, pilot, 'SELECT l' + tail, (0, 8))
        await pilot.press('f4')
        await asyncio.wait_for(started.wait(), 3)
        try:
            await pilot.press('z', 'backspace', 'a', 'f4')
            await until(pilot, lambda: app.palette.details.display and 'current proposal' in app.palette.details.content.plain)
        finally:
            release.set()
        await asyncio.wait_for(late.wait(), 3)
        await pilot.pause()
        assert received == ['SELECT l' + tail, 'SELECT la' + tail]
        assert app.editor.text == received[-1] and app.editor.has_focus
        assert 'current proposal' in app.palette.details.content.plain
        assert 'superseded' not in app.palette.details.content.plain
        await pilot.press(session.completion_keys['completion_accept'])
        assert app.editor.text == 'SELECT upper(label)' + tail
        assert app.editor.cursor_location == (0, len('SELECT upper(label)'))
        assert session.run(app.editor.text, record=False).rows == [['ALPHA'], ['BETA'], [None]]
        await pilot.press('ctrl+z')
        assert app.editor.text == received[-1] and not session.history


@async_test
async def test_tab_indents_instead_of_substituting_an_unseen_replacement_after_ddl(d1_source):
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    prefix, suffix = 'SELECT r.la', ' FROM records r'
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, prefix + suffix, (0, len(prefix)))
        await pilot.press('ctrl+space')
        assert visible_columns(app.palette) == {'r.label'} and 'r.label' in drawn(app.palette)
        # The worker has replaced the snapshot; its UI notification hasn't been delivered.
        assert session.run('ALTER TABLE records RENAME COLUMN label TO last_seen', record=False).ok
        await pilot.press('tab')
        assert app.editor.text == prefix + ' ' + suffix
        assert app.editor.cursor_location == (0, len(prefix) + 1) and not session.history


@async_test
async def test_connection_switch_closes_old_popup_and_rebinds_the_same_alias(d1_source, parquet_source):
    session = Session({d1_source.id: d1_source, parquet_source.id: parquet_source})
    assert session.run('ALTER TABLE records RENAME COLUMN label TO first_title', record=False).ok
    app = DataPugApp(session)
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, 'SELECT r. FROM records r', (0, 9))
        await pilot.press('ctrl+space')
        assert visible_columns(app.palette) == {'r.id', 'r.first_title'}
        assert app.select_source(parquet_source.id)
        await pilot.pause()
        assert not app.palette.suggestions_visible
        await load_editor(app, pilot, 'SELECT r. FROM data r ORDER BY id', (0, 9))
        await pilot.press('ctrl+space')
        assert visible_columns(app.palette) == {'r.id', 'r.label'} and 'first_title' not in drawn(app.palette)
        await pilot.press('l', 'ctrl+space', session.completion_keys['completion_accept'])
        assert session.run(app.editor.text, record=False).rows == [['alpha'], ['beta'], [None]]


@pytest.mark.parametrize('key', ['tab', 'enter', 'up', 'down'])
@async_test
async def test_offscreen_local_popup_returns_keys_to_editor(parquet_source, key):
    app = DataPugApp(Session({parquet_source.id: parquet_source}))
    doc = '-- prologue\nSELECT d.la FROM data d\n' + '-- more text\n' * 80
    caret = (1, len('SELECT d.la'))
    async with app.run_test(size=(140, 45)) as pilot:
        await load_editor(app, pilot, doc, caret)
        await pilot.press('ctrl+space')
        assert visible_columns(app.palette) == {'d.label'}
        app.editor.scroll_to(y=45, animate=False)
        await until(pilot, lambda: not app.palette.suggestions_visible)
        await pilot.press(key)
        if key == 'enter':
            assert app.editor.text == doc.replace('d.la ', 'd.la\n ')
            assert app.editor.cursor_location == (2, 0)
        elif key == 'tab':
            assert app.editor.text == doc.replace('d.la ', 'd.la  ')
            assert app.editor.cursor_location == (1, caret[1] + 1)
        else:
            assert app.editor.text == doc and app.editor.cursor_location[0] == (0 if key == 'up' else 2)
        assert app.editor.has_focus and not app.session.history


@async_test
async def test_quoted_cte_alias_edits_execute_in_each_clause(d1_source, d1_harness):
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    cte = 'WITH chosen AS (SELECT id, label AS "select" FROM records)\n'
    cases = [
        ('SELECT x."se|stale" FROM chosen x ORDER BY id', [['alpha'], ['beta'], [None]]),
        ('SELECT id FROM chosen x WHERE x."se|stale" IS NULL', [[3]]),
        ('SELECT count(*) FROM chosen x GROUP BY x."se|stale"', [[1], [1], [1]]),
        ('SELECT id FROM chosen x ORDER BY x."se|stale"', [[3], [1], [2]]),
        ('SELECT d."se|stale" FROM (SELECT * FROM chosen) d ORDER BY d.id', [['alpha'], ['beta'], [None]]),
    ]
    async with app.run_test(size=(145, 45)) as pilot:
        for draft, rows in cases:
            left, right = draft.split('|')
            original = cte + left + right
            await load_editor(app, pilot, original, (1, len(left)))
            reads = len(d1_harness.requests)
            await pilot.press('ctrl+space')
            alias = 'd' if '(SELECT * FROM chosen)' in draft else 'x'
            assert visible_columns(app.palette) == {alias + '.select'}
            await pilot.press(session.completion_keys['completion_accept'])
            assert app.editor.text == original.replace('"sestale"', '"select"')
            assert app.editor.cursor_location == (1, len(left) + len('lect"'))
            assert len(d1_harness.requests) == reads
            assert session.run(app.editor.text, record=False).rows == rows
            await pilot.press('ctrl+z')
            assert app.editor.text == original
        assert not session.history


@async_test
async def test_literal_comment_and_command_slots_do_not_request_inline_ai(d1_source, d1_harness, monkeypatch):
    sent = []

    async def provider(config, request, **kwargs):
        sent.append(request.document)
        return (AICompletion('label'),)

    monkeypatch.setattr(sql_completion, 'complete_sql', provider)
    app = DataPugApp(configured(d1_source))
    async with app.run_test(size=(140, 45)) as pilot:
        reads = len(d1_harness.requests)
        for marked in ("SELECT 'literal \\ai|' FROM records", 'SELECT /* \\ai| */ id FROM records',
                       'SELECT id -- \\ai|\nFROM records'):
            left, right = marked.split('|')
            await load_editor(app, pilot, left + right, (0, len(left)))
            await pilot.press('ctrl+space', 'f4')
            assert not app.palette.suggestions_visible and app.editor.text == left + right
        await load_editor(app, pilot, 'SELECT 1; \\settings', (0, len('SELECT 1; \\settings')))
        await pilot.press('ctrl+space', 'f4')
        assert app.palette.suggestions_visible and app.palette.view.labels == ['Settings']
        await load_editor(app, pilot, 'SELECT r.la FROM records r', (0, 11))
        await pilot.press('f4')
        await until(pilot, lambda: app.palette.suggestions_visible and app.palette.view.phase == 'ai')
        assert sent == ['SELECT r.la FROM records r']
        assert len(d1_harness.requests) == reads and not app.session.history
