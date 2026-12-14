"""Relation completion in the SQL between dbt tags, before typing any braces."""
from __future__ import annotations

import pytest

from textual import events

from datapug.tui.app import DataPugApp
from datapug.tui.palette import view_for
from tests.test_completion_live_popup import until
from tests.test_completion_tui import async_test
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, workspace
from tests.test_intellisense_typing import Trace

pytestmark = pytest.mark.intellisense


LONG_MODEL = """{{ config(materialized='view') }}
WITH base AS (
    SELECT e.id, e.team_id, c.weight, p.factor, a.amount,
           CASE WHEN e.active THEN a.amount * p.factor ELSE 0 END AS adjusted
    FROM {{ source('landing', 'events') }} AS e
    LEFT JOIN {{ ref('categories') }} AS c ON e.category_id = c.id
    LEFT JOIN {{ ref('prices') }} AS p ON e.price_id = p.id
    LEFT JOIN {{ source('landing', 'adjustments') }} AS a ON a.event_id = e.id
), totals AS (
    SELECT b.team_id, SUM(b.adjusted) AS total, COUNT(*) AS n
    FROM base AS b
    GROUP BY b.team_id
), ranked AS (
    SELECT t.team_id, t.total, t.n,
           ROW_NUMBER() OVER (PARTITION BY g.region ORDER BY t.total DESC) AS position
    FROM totals AS t
    LEFT JOIN {{ ref('groups') }} AS g ON g.id = t.team_id
)
SELECT r.team_id, r.total, r.position,
       CASE WHEN r.position = 1 THEN 'first' ELSE 'other' END AS band
FROM ranked AS r
LEFT JOIN {{ ref('targets') }} AS t ON t.team_id = r.team_id
LEFT JOIN {{ source('landing', 'weights') }} AS w ON w.team_id = r.team_id
"""


def join_project(tmp_path):
    home = project(tmp_path)
    for name in ('categories', 'prices', 'groups', 'targets', 'territories'):
        put(home, f'models/{name}.sql', 'select 1 as id, 1 as team_id')
    put(home, 'models/sources.yml', 'version: 2\nsources:\n  - name: landing\n    tables:\n' +
        ''.join(f'      - name: {name}\n        columns: [{{name: team_id}}]\n'
                for name in ('events', 'adjustments', 'weights', 'regions')))
    return home


@pytest.mark.parametrize(('preamble', 'typed', 'call', 'alias'), [
    ('', 'itor', "ref('territories')", 't2'),
    ("{% set floor = 0 %}\n", 'gion', "source('landing', 'regions')", 'r2'),
], ids=['literal-relations', 'control-preamble'])
@async_test
async def test_bare_left_join_opens_a_dbt_relation_slot_after_long_model(tmp_path, preamble, typed, call, alias):
    home = join_project(tmp_path)
    before = preamble + LONG_MODEL
    path = 'models/report.sql'
    put(home, path, before)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(150, 54)) as pilot:
        await open_home(app, pilot, home)
        app.open_dbt_file(str(home), path)
        await feedback_ready(app, pilot)
        editor = app.editor
        editor.move_cursor(editor.document.end)
        editor.focus()
        await pilot.press(*'left', 'space', *'join')
        await pilot.pause(0.06)
        assert editor.text == before + 'left join' and editor.has_focus
        entries = app.palette.view.entries if app.palette.suggestions_visible else ()
        assert any("ref('territories')" in e.insert for e in entries), (
            'Missing ref at left join|; visible entries:', [e.label for e in entries])
        assert any("source('landing', 'regions')" in e.insert for e in entries)
        trace = Trace(app, pilot)
        await trace.type(' ' + typed)
        await trace.choose(call)
        joined = before + 'left join {{ ' + call + ' }} AS ' + alias
        trace.at(joined + '|')
        # The new relation's column metadata can reorder ON suggestions during navigation.
        await feedback_ready(app, pilot)
        app.palette.flush_sync()
        # The inline diff can shrink the editor after metadata arrives. Wait for
        # Textual to scroll the last line back into view and place the popup.
        await until(pilot, lambda: editor.cursor_screen_offset in editor.content_region
                    and app.palette.suggestions_visible and editor.content_region.contains_region(app.palette.region))
        await trace.choose('ON')
        assert editor.text.rstrip(' ') == joined + ' ON'
        await pilot.press('ctrl+z')
        trace.at(joined + '|')
        await pilot.press('ctrl+z')
        trace.at(before + 'left join ' + typed + '|')
        assert not app.session.history


@async_test
async def test_first_dbt_join_can_introduce_jinja_in_a_linked_model_only(tmp_path):
    home = join_project(tmp_path)
    path = 'models/report.sql'
    before = 'SELECT * FROM native_table AS n LEFT JOIN'
    put(home, path, before)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(145, 50)) as pilot:
        await open_home(app, pilot, home)
        editor = app.editor
        editor.load_text(before)
        editor.move_cursor(editor.document.end)
        editor.focus()
        await pilot.press('ctrl+space')
        entries = app.palette.view.entries if app.palette.suggestions_visible else ()
        assert not any(e.kind in {'model', 'source'} for e in entries)
        app.open_dbt_file(str(home), path)
        await feedback_ready(app, pilot)
        editor.move_cursor(editor.document.end)
        editor.focus()
        trace = Trace(app, pilot)
        await trace.type(' terr')
        await trace.choose("ref('territories')")
        trace.at(before + " {{ ref('territories') }} AS t|")
        assert 'ON' in trace.labels() and not app.session.history


@pytest.mark.parametrize('linked', [False, True], ids=['pasted-query-page', 'linked-model'])
@async_test
async def test_conditional_join_column_on_typing_and_ctrl_space(tmp_path, linked):
    home = project(tmp_path)
    put(home, 'models/facts.sql', 'select 1 as event_key')
    text = ("WITH picked AS (SELECT event_key FROM {{ ref('unknown_input') }})\n"
            "SELECT CASE {% if extra %} WHEN true THEN {{ var('n') }} {% endif %} ELSE 0 END AS n\n"
            "FROM picked p JOIN {{ ref('facts') }} AS f ON f")
    path = 'models/report.sql'
    if linked:
        put(home, path, text)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(145, 50)) as pilot:
        await open_home(app, pilot, home)
        editor = app.editor
        if linked:
            app.open_dbt_file(str(home), path)
        else:
            editor.focus()
            app.post_message(events.Paste(text))
            await pilot.pause()
        await feedback_ready(app, pilot)
        editor.move_cursor(editor.document.end)
        editor.focus()
        trace = Trace(app, pilot)
        await trace.type('.')
        assert trace.labels() == ['f.event_key']
        await pilot.press('ctrl+space')
        await trace.choose('f.event_key')
        trace.at(text + '.event_key|')
        await trace.type(' = p.')
        await trace.choose('p.event_key')
        trace.at(text + '.event_key = p.event_key|')
        assert not app.session.history


@async_test
async def test_disabled_query_page_explains_unavailable_model_columns(tmp_path):
    app = DataPugApp(workspace(tmp_path))
    text = "SELECT * FROM inputs i JOIN {{ ref('unindexed') }} AS u ON u."
    async with app.run_test(size=(140, 45)) as pilot:
        editor = app.editor
        editor.focus()
        app.post_message(events.Paste(text))
        await pilot.pause()
        await pilot.press('ctrl+space')
        await pilot.pause()
        palette = app.palette
        assert palette.details.display and 'enable dbt' in palette.details.content.plain.casefold()
        assert not palette.suggestions_visible and editor.text == text
        assert not app.session.dbt_enabled and not app.session.history


@pytest.mark.parametrize('query', [
    "SELECT '{{ ref(''not_a_model'') }}' FROM src s JOIN dest d ON d.",
    "SELECT * FROM src s JOIN dest d /* {{ ref('comment') }} */ ON d.",
    "SELECT * FROM {{ ref('previous') }}; SELECT * FROM src s JOIN dest d ON d.",
    "SELECT * FROM src s JOIN {{ ref('model') }} AS m ON m.val = 'unfinished",
    "SELECT * FROM src s JOIN {{ ref('model') }} AS m ON m.id = 1; \\settings",
])
def test_native_slots_do_not_show_disabled_template_hint(tmp_path, query):
    view = view_for(workspace(tmp_path), query, query, len(query), manual=True)
    assert view is None or 'enable dbt' not in view.hint.casefold()
