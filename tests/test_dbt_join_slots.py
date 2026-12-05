"""Relation completion in the SQL between dbt tags, before typing any braces."""
from __future__ import annotations

import pytest

from datapug.tui.app import DataPugApp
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
