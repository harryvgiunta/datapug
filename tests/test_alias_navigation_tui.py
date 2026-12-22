"""Exercise field inspection and relation navigation through the real editor."""
from __future__ import annotations

import asyncio

import pytest
from textual.widgets import TabbedContent, Tree

from datapug.ai import sql_completion
from datapug.tui.app import DataPugApp
from datapug.tui.query_editor import QueryTextArea, RelationHover
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home

pytestmark = pytest.mark.intellisense


async def wait_for_hover(pilot, popup, *, delay: float = QueryTextArea._HOVER_SHOW_DELAY + 0.06) -> None:
    await pilot.pause(delay)
    async with asyncio.timeout(3):
        while not popup.display:
            await pilot.pause(0.03)


def cell(editor, offset):
    location = editor.document.get_location_from_index(offset)
    visual = editor.wrapped_document.location_to_offset(location)
    return (editor.gutter.left + editor.gutter_width + visual.x - editor.scroll_offset.x,
            editor.gutter.top + visual.y - editor.scroll_offset.y)


def catalog_id(session):
    records = session.schema.table_by_name('records', dialect='sqlite')
    assert records is not None
    return f'{records.name}.id'


def test_local_alias_selection_hover_and_navigation(tmp_path, d1_source, d1_harness, monkeypatch):
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    sql = 'WITH grouped AS (\n  SELECT 1 AS id\n)\nSELECT picked.id FROM grouped AS picked'
    derived = 'SELECT chosen.next_id FROM (SELECT r.id + 1 AS next_id FROM records AS r) AS chosen'
    calls = []

    async def provider(*args, **kwargs):
        calls.append(args)
        return ()

    def unexpected_project(*args, **kwargs):
        raise AssertionError('Native alias navigation opened a dbt project')

    monkeypatch.setattr(sql_completion, 'complete_sql', provider)
    monkeypatch.setattr('datapug_dbt.tui.dbt_authoring.DbtFiles', unexpected_project)

    async def scenario():
        async with app.run_test(size=(150, 55)) as pilot:
            await pilot.pause()
            before = list(d1_harness.requests)
            editor = app.editor
            popup = editor.parent.query_one(RelationHover)
            assert not app.session.dbt_enabled
            editor.load_text(sql)
            editor.focus()
            await feedback_ready(app, pilot)
            editor.move_cursor((0, 0))
            await pilot.press('shift+f7')
            assert 0 in editor._collapsed
            start = sql.index('picked')
            editor.move_cursor(editor.document.get_location_from_index(start))
            await pilot.pause()
            # Mouse selection of an entire qualifier, backwards, never changes the draft.
            assert await pilot.mouse_down(editor, offset=cell(editor, start + 6))
            await pilot.hover(editor, offset=cell(editor, start))
            await pilot.mouse_up(editor, offset=cell(editor, start))
            await pilot.pause()
            assert editor.selected_text == 'picked' and editor.has_focus
            assert popup.display and popup.insight.alias == 'picked'
            assert 'CTE grouped' in str(popup._title.content)
            assert 'SELECT 1 AS id' in popup._body.content.plain
            assert popup._title.has_class('definition-link')
            await pilot.press('f12')
            assert editor.cursor_location == (0, 5) and 0 not in editor._collapsed
            assert not popup.display and editor.has_focus and editor.text == sql

            # A contained forward selection on the declaration also inspects the alias.
            end = sql.rindex('picked')
            editor.move_cursor(editor.document.get_location_from_index(end + 1))
            await pilot.press('shift+right', 'shift+right')
            assert editor.selected_text == 'ic' and popup.display and popup.insight.alias == 'picked'
            await pilot.press('escape')
            assert not popup.display
            await pilot.press('f9')
            assert popup.display and editor.has_focus
            assert await pilot.click(popup._title)
            assert editor.cursor_location == (0, 5) and editor.text == sql

            # The mouse and Ctrl+click resolve the qualifier of a derived query.
            editor.load_text(derived)
            await feedback_ready(app, pilot)
            at = cell(editor, derived.index('chosen'))
            await pilot.hover(editor, offset=at)
            await wait_for_hover(pilot, popup)
            assert popup.display and popup.insight.alias == 'chosen'
            assert 'derived query' in str(popup._title.content).lower()
            assert '(SELECT r.id + 1 AS next_id FROM records AS r)' in popup._body.content.plain
            await pilot.click(editor, offset=at, control=True)
            assert editor.cursor_location == (0, derived.index('(')) and editor.text == derived
            assert editor.has_focus and not popup.display

            # Selecting a computed output (backwards) follows its input, not the alias link.
            start = derived.index('chosen.next_id')
            end = start + len('chosen.next_id')
            assert await pilot.mouse_down(editor, offset=cell(editor, end))
            await pilot.hover(editor, offset=cell(editor, start))
            await pilot.mouse_up(editor, offset=cell(editor, start))
            await pilot.pause()
            assert editor.selected_text == 'chosen.next_id' and editor.has_focus
            assert popup.display and popup.insight.column_reference_start == start
            assert 'next_id' in str(popup._title.content) and catalog_id(app.session) in popup._body.content.plain
            assert not popup._title.has_class('definition-link')
            editor.move_cursor((0, derived.index('AS next_id') + len('AS next_id')))
            await pilot.press('f9')  # End of an authored AS name before whitespace.
            assert popup.display and catalog_id(app.session) in popup._body.content.plain
            assert not popup._title.has_class('definition-link') and editor.text == derived
            assert not app.session.history and app._main_outcome is None
            assert not calls and d1_harness.requests == before

    asyncio.run(scenario())


def test_catalog_alias_and_no_jump_without_a_current_target(tmp_path, d1_source, d1_harness):
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    sql = "SELECT rec.id, rec.label,rec.id, 'rec' FROM records rec WHERE id;"

    async def scenario():
        async with app.run_test(size=(150, 55)) as pilot:
            await pilot.pause()
            before = list(d1_harness.requests)
            editor = app.editor
            popup = editor.parent.query_one(RelationHover)
            editor.load_text(sql)
            editor.focus()
            await feedback_ready(app, pilot)
            start = sql.index('rec')
            editor.move_cursor((0, start))
            await pilot.press(*(['shift+right'] * len('rec.id')))
            assert editor.selected_text == 'rec.id' and popup.display and editor.has_focus
            direct = popup.insight
            assert (direct.column_reference_start, direct.start, direct.end) == (start, start + 4, start + 6)
            assert catalog_id(app.session) in popup._body.content.plain and not popup._title.has_class('definition-link')
            selected = editor.selection
            await pilot.press('escape', 'f9')
            assert popup.display and popup.insight == direct
            await pilot.press('f12')
            assert editor.selection == selected and editor.has_focus and editor.text == sql
            assert 'No local definition' in str(app.query_one('#status').content)

            editor.move_cursor((0, start + 4))
            await pilot.press('shift+right', 'shift+right')
            assert editor.selected_text == 'id' and popup.display and popup.insight == direct
            editor.move_cursor((0, 0))
            await pilot.hover(editor, offset=cell(editor, start + 4))
            await wait_for_hover(pilot, popup)
            assert popup.display and popup.insight == direct
            await pilot.click(editor, offset=cell(editor, start + 4), control=True)
            assert editor.has_focus and editor.cursor_location == (0, 0)

            dot = sql.index('.')
            editor.move_cursor((0, dot))
            await pilot.press('f9', 'f12')
            assert editor.cursor_location == (0, dot) and not popup.display
            await pilot.press('shift+right', 'f9')
            assert editor.selected_text == '.' and not popup.display
            assert await pilot.click(editor, offset=cell(editor, start + 4), times=2)
            await pilot.pause()
            assert editor.selected_text == 'rec.id,' and popup.display and popup.insight == direct
            await pilot.press('f12')
            assert editor.selected_text == 'rec.id,' and editor.has_focus
            assert await pilot.click(editor, offset=cell(editor, sql.rindex('id;')), times=2)
            await pilot.pause()
            assert editor.selected_text == 'id;' and popup.display and not popup._title.has_class('definition-link')
            assert catalog_id(app.session) in popup._body.content.plain
            assert await pilot.click(editor, offset=cell(editor, sql.index('label')), times=2)
            await pilot.pause()
            assert editor.selected_text == 'rec.label,rec.id,' and not popup.display
            await pilot.press('f9', 'f12')
            assert editor.selected_text == 'rec.label,rec.id,' and not popup.display and editor.has_focus

            editor.move_cursor((0, sql.index("'rec'") + 2))
            location = editor.cursor_location
            await pilot.hover(editor, offset=cell(editor, location[1]))
            await pilot.press('f9', 'f12')
            assert editor.cursor_location == location and not popup.display and editor.has_focus

            editor.move_cursor((0, sql.rindex('rec') + 3))
            await pilot.press('f9')
            assert popup.display and popup.insight.alias == 'rec' and popup._title.has_class('definition-link')
            target = popup.insight.catalog_name
            assert target in {table.name for table in app.session.schema.tables}
            assert await pilot.click(popup._title)
            await pilot.pause()
            tree = app.query_one('#schema-tree', Tree)
            assert app.query_one('#explorer-tabs', TabbedContent).active == 'tab-schema'
            assert tree.cursor_node.data['kind'] == 'dataset' and tree.cursor_node.data['name'] == target
            assert editor.text == sql and not popup.display

            editor.focus()
            editor.move_cursor((0, start))
            await pilot.press('f9')
            prior = popup.insight
            assert popup.display and prior.catalog_name == target
            unknown = 'SELECT rec.id FROM absent_table rec'
            editor.load_text(unknown)
            assert not popup.display and editor.relation_insight(start) is None
            assert editor.relation_insight(start + 4) is None
            # A queued UI callback carrying an old popup must not reopen the catalog.
            editor._open_hover_definition(prior)
            await feedback_ready(app, pilot)
            editor.move_cursor((0, start + 4))
            await pilot.press('f9')
            assert popup.display and popup.insight.column_reference_start == start
            assert popup._body.content.plain and catalog_id(app.session) not in popup._body.content.plain
            assert not popup._title.has_class('definition-link')
            editor.move_cursor((0, start))
            await pilot.press('f9')
            assert popup.display and popup.insight.alias == 'rec' and not popup._title.has_class('definition-link')
            assert not popup.insight.catalog_name and not popup.insight.resource_key
            assert await pilot.click(popup._title)
            await pilot.press('f12')
            assert editor.text == unknown and editor.has_focus and editor.cursor_location == (0, start)
            assert not app.session.history and app._main_outcome is None
            assert d1_harness.requests == before

    asyncio.run(scenario())


def test_full_relation_hover_and_highlight_with_broken_sql(tmp_path, parquet_source):
    home = project(tmp_path)
    put(home, 'models/upstream.sql', 'select 1 as model_key')
    put(home, 'models/sources.yml', '''sources:
  - name: raw
    tables:
      - name: orders
        columns: [{name: source_key, data_type: bigint}]
''')
    ref = "{{ ref('upstream') }}"
    source = "{{ source('raw', 'orders') }}"
    sql = f'select * from {ref} m\njoin {source} s on true\njoin main.data d on true\nwhere ('
    put(home, 'models/report.sql', sql)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(150, 55)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), 'models/report.sql')
            await feedback_ready(app, pilot)
            editor = app.editor
            popup = editor.parent.query_one(RelationHover)
            assert editor._dbt_diagnostics
            table = app.session.schema.table_by_name('main.data', dialect='duckdb')
            for token, field in [(ref, 'model_key: integer'), (source, 'source_key: bigint'),
                                 ('main.data', table.columns[0].name)]:
                start = sql.index(token)
                editor.move_cursor((0, 0))
                await pilot.hover(editor, offset=cell(editor, start + 4))
                await wait_for_hover(pilot, popup)
                assert popup.display and field in popup._body.content.plain
                await pilot.press('escape')
                editor.move_cursor(editor.document.get_location_from_index(start + len(token)))
                editor.move_cursor(editor.document.get_location_from_index(start), select=True)
                await pilot.pause()
                assert editor.selected_text == token and editor.has_focus
                assert popup.display and field in popup._body.content.plain
                await pilot.press('escape')
            assert editor.text == sql and not app.session.history

    asyncio.run(scenario())


def test_indexed_model_and_source_aliases_revalidate_destination(tmp_path, parquet_source, monkeypatch):
    home = project(tmp_path)
    report_path, model_path, source_path = 'models/report.sql', 'models/upstream.sql', 'models/sources.yml'
    put(home, source_path, '''version: 2
sources:
  - name: landing
    schema: raw
    tables:
      - name: orders
        columns: [{name: id, data_type: integer}]
''')
    report = "SELECT chosen.id FROM {{ ref('upstream') }} AS chosen"
    model = "SELECT landing_row.id FROM {{ source('landing', 'orders') }} AS landing_row"
    put(home, report_path, report)
    put(home, model_path, model)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(150, 55)) as pilot:
            await open_home(app, pilot, home)
            # An unlinked native draft has a project-conversion fallback for
            # relation names. A field must never trigger that filesystem path.
            editor = app.editor
            popup = editor.parent.query_one(RelationHover)
            native = 'SELECT o.id FROM raw.orders AS o'
            editor.load_text(native)
            editor.focus()
            await feedback_ready(app, pilot)
            field = native.index('.id') + 1
            editor.move_cursor((0, field))
            await pilot.press('f9')
            assert popup.display and popup.insight.column_reference_start == native.index('o.id')

            def unexpected_conversion(*args, **kwargs):
                pytest.fail('Field navigation fell back to project conversion')

            with monkeypatch.context() as guard:
                guard.setattr(Session, 'dbt_project', unexpected_conversion)
                await pilot.press('f12')
                await pilot.click(editor, offset=cell(editor, field), control=True)
            assert not app._dbt_file and editor.text == native and editor.has_focus

            app.open_dbt_file(str(home), report_path)
            await feedback_ready(app, pilot)
            editor.move_cursor((0, report.index('chosen.id') + len('chosen.')))
            await pilot.press('shift+right', 'shift+right')
            assert popup.display and popup.insight.column_reference_start == report.index('chosen.id')
            assert 'upstream' in popup._body.content.plain and not popup._title.has_class('definition-link')
            await pilot.press('f12')
            assert app._dbt_file['path'] == report_path and editor.selected_text == 'id' and editor.has_focus
            editor.move_cursor((0, 0))
            await pilot.hover(editor, offset=cell(editor, report.index('chosen')))
            await wait_for_hover(pilot, popup)
            assert popup.display and popup.insight.alias == 'chosen'
            assert 'upstream' in str(popup._title.content) and popup._title.has_class('definition-link')
            assert await pilot.click(popup._title)
            await feedback_ready(app, pilot)
            assert app._dbt_file['path'] == model_path and editor.text == model and editor.has_focus

            field = model.index('landing_row.id') + len('landing_row.')
            await pilot.hover(editor, offset=cell(editor, field))
            await wait_for_hover(pilot, popup)
            assert popup.display and popup.insight.column_reference_start == model.index('landing_row')
            assert 'landing' in popup._body.content.plain and 'orders' in popup._body.content.plain
            assert not popup._title.has_class('definition-link')
            location = editor.cursor_location
            await pilot.click(editor, offset=cell(editor, field), control=True)
            assert app._dbt_file['path'] == model_path and editor.cursor_location == location

            at = cell(editor, model.rindex('landing_row'))
            await pilot.hover(editor, offset=at)
            await wait_for_hover(pilot, popup)
            assert popup.display and popup.insight.alias == 'landing_row'
            assert 'orders' in str(popup._title.content) and popup._title.has_class('definition-link')
            yaml = (home / source_path).read_text(encoding='utf-8')
            put(home, source_path, '\n' + yaml)
            await pilot.click(editor, offset=at, control=True)
            assert app._dbt_file['path'] == model_path and editor.text == model
            await feedback_ready(app, pilot)
            editor.move_cursor((0, model.index('landing_row') + 2))
            await pilot.press('f12')
            assert app._dbt_file['path'] == source_path and editor.text == '\n' + yaml
            assert 'name: orders' in editor.document[editor.cursor_location[0]] and editor.has_focus
            await feedback_ready(app, pilot)
            await pilot.press('f9')
            assert editor.file_format == 'yaml' and not popup.display
            assert (home / report_path).read_text(encoding='utf-8') == report
            assert (home / model_path).read_text(encoding='utf-8') == model
            assert not app.session.history and app._main_outcome is None

    asyncio.run(scenario())


def test_hover_info_waits_half_second_and_cancels_on_leave_or_edit(tmp_path, d1_source):
    assert QueryTextArea._HOVER_SHOW_DELAY == 0.5
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))
    sql = 'SELECT r.id, r.label FROM records AS r'

    async def scenario():
        async with app.run_test(size=(150, 55)) as pilot:
            await pilot.pause()
            editor = app.editor
            popup = editor.parent.query_one(RelationHover)
            editor.load_text(sql)
            editor.focus()
            await feedback_ready(app, pilot)

            alias_at = cell(editor, sql.index('r.id'))
            col_at = cell(editor, sql.index('label'))

            # 1. Hover does not appear immediately; it appears after 0.5 seconds.
            await pilot.hover(editor, offset=alias_at)
            await pilot.pause()
            assert not popup.display
            await pilot.pause(0.25)
            assert not popup.display
            await wait_for_hover(pilot, popup, delay=0.35)
            assert popup.display and popup.insight is not None and popup.insight.alias == 'r'

            # 2. Moving to another token does not immediately replace the hover.
            await pilot.hover(editor, offset=col_at)
            await pilot.pause()
            assert popup.insight is None or popup.insight.alias == 'r'
            await pilot.pause(0.6)
            assert popup.display and popup.insight is not None and popup.insight.column_reference_start == sql.index('r.label')

            # 3. Leaving before 0.5s cancels the pending hover.
            await pilot.press('escape')
            assert not popup.display
            await pilot.hover(editor, offset=alias_at)
            await pilot.pause(0.2)
            assert not popup.display
            await pilot.hover('#query-actions')
            await pilot.pause(0.45)
            assert not popup.display

            # 4. Pressing a key before 0.5s cancels the pending hover.
            await pilot.hover(editor, offset=alias_at)
            await pilot.pause(0.2)
            assert not popup.display
            await pilot.press('right')
            await pilot.pause(0.45)
            assert not popup.display

            # 5. Explicit F9 and text selection remain immediate.
            editor.move_cursor((0, sql.index('r.id')))
            await pilot.press('f9')
            assert popup.display and popup.insight is not None and popup.insight.alias == 'r'

    asyncio.run(scenario())
