"""Offline snippet acceptance, key routing, and native document coordinates."""
import asyncio

import pytest

from datapug.completion.engine import complete
from datapug.sql import SchemaContext
from datapug.tui.app import DataPugApp
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, workspace

pytestmark = pytest.mark.intellisense


@pytest.mark.parametrize(('document', 'label', 'marked'), [
    ('sel', 'SELECT FROM', 'SELECT | FROM |'),
    ('wi', 'WITH … AS (…)', 'WITH | AS (SELECT |) SELECT |'),
    ('select cas', 'CASE WHEN', 'CASE WHEN | THEN | ELSE | END'),
    ('select cas', 'CAST', 'CAST(| AS |)'),
    ('select ext', 'EXTRACT', 'EXTRACT(| FROM |)'),
    ('select ov', 'OVER', 'OVER (PARTITION BY | ORDER BY |)'),
])
def test_sql_snippet_stops_are_relative_to_unchanged_insert(document, label, marked):
    result = complete(document, len(document), SchemaContext(), manual=True)
    item = next(entry for entry in result.items if entry.kind == 'snippet' and entry.label == label)
    assert item.insert == marked.replace('|', '')
    assert len(item.insert) - item.cursor_back == item.tab_stops[0]
    authored = item.insert
    for stop in reversed(item.tab_stops):
        authored = authored[:stop] + '|' + authored[stop:]
    assert authored == marked


async def accept_case(app, pilot, key):
    await pilot.press('ctrl+space')
    palette = app.palette
    palette.highlighted = palette.view.labels.index('CASE WHEN')
    await pilot.press(key)
    assert 'CASE WHEN  THEN  ELSE  END' in app.editor.text


@pytest.mark.parametrize('key', ['ctrl+g', 'enter'])
def test_persisted_custom_accept_edits_and_revisits_shifted_fields(tmp_path, key):
    workspace(tmp_path).update_settings(completion_keys={'completion_accept': key})
    session = workspace(tmp_path)
    app = DataPugApp(session)
    doc = '-- keep\r\nSELECT casXYZ AS untouched'

    async def scenario():
        async with app.run_test(size=(125, 45)) as pilot:
            editor = app.editor
            editor.load_text(doc)
            editor.move_cursor((1, len('SELECT cas')))
            editor.focus()
            await pilot.press('ctrl+space')
            assert app.palette.suggestions_visible
            await pilot.press('tab')
            assert editor.text == doc.replace('casXYZ', 'cas  XYZ')
            await pilot.press('ctrl+z')
            assert editor.text == doc and editor.cursor_location == (1, len('SELECT cas'))
            await accept_case(app, pilot, key)
            assert editor.cursor_location == (1, len('SELECT CASE WHEN '))
            await pilot.press('1', 'tab', '2', 'shift+tab')
            assert editor.selected_text == '1'
            # A multiline replacement changes both the length and row of later stops.
            editor.replace('true\r\nAND true', *editor.selection, maintain_selection_offset=False)
            await pilot.press('tab')
            assert editor.selected_text == '2'
            await pilot.press('4', 'tab', '3', 'tab')
            assert editor.text == '-- keep\r\nSELECT CASE WHEN true\r\nAND true THEN 4 ELSE 3 END AS untouched'
            assert editor.cursor_location == (2, len('AND true THEN 4 ELSE 3 END'))
            assert not editor.owns_snippet_key('tab') and not session.history

    asyncio.run(scenario())


@pytest.mark.parametrize('cancel', ['escape', 'blur', 'page', 'undo', 'move'])
def test_stale_snippet_cannot_capture_ordinary_tab(tmp_path, cancel):
    session = workspace(tmp_path)
    session.update_settings(completion_keys={'completion_toggle': 'ctrl+g'})
    app = DataPugApp(session)
    original = 'SELECT cas_suffix'

    async def scenario():
        async with app.run_test(size=(125, 45)) as pilot:
            editor = app.editor
            editor.load_text(original)
            editor.move_cursor((0, len('SELECT cas')))
            editor.focus()
            await accept_case(app, pilot, session.completion_keys['completion_accept'])
            if cancel == 'escape':
                await pilot.press('escape')
            elif cancel == 'blur':
                app.query_one('#results-table').focus()
                await pilot.pause()
                editor.focus()
            elif cancel == 'page':
                page = app._document_identity
                app.action_new_query()
                app.open_page(page)
            elif cancel == 'move':
                editor.move_cursor((0, 0))
            else:
                await pilot.press('tab', 'shift+tab', 'ctrl+z')
                assert editor.text == original and editor.cursor_location == (0, len('SELECT cas'))
            await pilot.pause()
            assert not editor.owns_snippet_key('tab')
            app.palette.close()  # This Tab has no suggestion to accept.
            before = editor.text
            _, col = editor.cursor_location
            await pilot.press('tab')
            assert editor.text == before[:col] + ' ' * (4 - col % 4) + before[col:]
            assert editor.has_focus and not session.history

    asyncio.run(scenario())


def test_dbt_snippet_preserves_authored_template_and_undo(tmp_path):
    home = project(tmp_path)
    put(home, 'models/base.sql', 'select 1 as id')
    path = 'models/report.sql'
    doc = "SELECT cas_old\nFROM {{ ref('base') }} AS b"
    put(home, path, doc)
    app = DataPugApp(workspace(tmp_path))

    async def scenario():
        async with app.run_test(size=(145, 50)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), path)
            await feedback_ready(app, pilot)
            editor = app.editor
            editor.focus()
            editor.move_cursor((0, len('SELECT cas')))
            await accept_case(app, pilot, app.session.completion_keys['completion_accept'])
            await pilot.press('tab', 'tab')
            assert editor.cursor_location == (0, len('SELECT CASE WHEN  THEN  ELSE '))
            assert editor.text == doc.replace('cas_old', 'CASE WHEN  THEN  ELSE  END')
            await pilot.press('ctrl+z')
            assert editor.text == doc and editor.cursor_location == (0, len('SELECT cas'))
            assert not app.session.history and not app.session.source_connected()

    asyncio.run(scenario())
