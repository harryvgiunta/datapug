"""The actual editor hover writes only a current, unambiguous declaration."""
from __future__ import annotations

import asyncio
import traceback

import yaml
from textual.widgets import Input

from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DBTScreen
from datapug.tui.query_editor import RelationHover
from datapug.tui.session import Session
from tests.test_alias_navigation_tui import cell
from tests.test_dbt_analysis import feedback_ready
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import workspace


def test_missing_literal_sources_use_setting_and_existing_dirty_group(tmp_path, monkeypatch):
    home = project(tmp_path, model_path='transform')
    default = 'transform/catalog/raw.yaml'
    existing = 'transform/teams.yml'
    original = '# owners\nversion: 2\nsources: [{name: people, schema: workforce, tables: [{name: staff}]}]\n'
    file = put(home, existing, original)
    sql = "select * from {{ source('new_group', 'orders') }}\nunion all select * from {{ source('people', 'teams') }}"
    model = 'transform/report.sql'
    put(home, model, sql)
    app = DataPugApp(workspace(tmp_path))

    async def wait_for_missing_sources(pilot, count):
        # The previous analysis is still current until the Add worker publishes the YAML.
        async with asyncio.timeout(5):
            while not (app.dbt_authoring.current and
                       sum('literal source()' in d.message for d in app.editor._dbt_diagnostics) == count):
                await pilot.pause(0.03)

    async def scenario():
        async with app.run_test(size=(150, 54)) as pilot:
            assert app.set_dbt_enabled(True)
            form = DBTScreen(app, focus_field='dbt-sources-path')
            app.push_screen(form)
            await pilot.pause()
            form.query_one('#dbt-project-dir', Input).value = str(home)
            field = form.query_one('#dbt-sources-path', Input)
            field.value = '../outside.yml'
            await pilot.press('enter')
            assert app.screen is form and not app.session.dbt_sources_path
            field.value = default
            await pilot.press('enter')
            assert app.screen is not form and app.session.dbt_sources_path == default
            assert not (home / default).exists()

            app.open_dbt_file(str(home), existing)
            app.open_dbt_file(str(home), model)
            # Restore a pending Pages draft as on restart, without autosaving it first.
            dirty = original.replace('# owners', '# owners: keep this unsaved note')
            pages = [{**p, 'document': dirty} if p.get('dbt_file', {}).get('path') == existing else p
                     for p in app.session.workspace['pages']]
            assert app.save_workspace(pages=pages)
            app.dbt_authoring.invalidate()
            await wait_for_missing_sources(pilot, 2)
            popup = app.editor.parent.query_one(RelationHover)
            await pilot.hover(app.editor, offset=cell(app.editor, sql.index('new_group')))
            link = popup._add_source
            # display flips before the compositor assigns the link a clickable region.
            async with asyncio.timeout(5):
                while not link.region or app.get_widget_at(*link.region.offset)[0] is not link:
                    await pilot.pause(0.03)
            assert popup.display and link.display
            trace = []
            point = link.region.offset
            hit_test = app.get_widget_at
            dismiss = app.editor.dismiss_feedback_hover

            def snapshot(reason):
                trace.append((reason, app.mouse_position, repr(app.mouse_over), repr(app.focused),
                              popup.display, popup.region, link.display, link.region,
                              repr(hit_test(*point)[0]), repr(hit_test(*link.region.offset)[0]),
                              app.editor._feedback_hover is popup, app.editor._syntax_revision,
                              app.editor._dbt_feedback_revision, app.dbt_authoring.current,
                              app.dbt_authoring._epoch, str(app.query_one("#status").content)))

            def traced_dismiss():
                if popup.display:
                    snapshot([(f.name, f.lineno) for f in traceback.extract_stack(limit=8)])
                return dismiss()

            def traced_hit(x, y):
                hit = hit_test(x, y)
                trace.append(("pilot hit", x, y, repr(hit[0]), hit[0] is link))
                return hit

            with monkeypatch.context() as patch:
                patch.setattr(app.editor, "dismiss_feedback_hover", traced_dismiss)
                patch.setattr(app, "get_widget_at", traced_hit)
                snapshot("before hover")
                hovered = await pilot.hover(link)
                snapshot("after hover")
                assert hovered, "\n".join(map(str, trace))
                clicked = await pilot.click(link)
                snapshot("after click")
                assert clicked, "\n".join(map(str, trace))
            await wait_for_missing_sources(pilot, 1)
            assert yaml.safe_load((home / default).read_text())['sources'] == [{'name': 'new_group', 'tables': [{'name': 'orders'}]}]

            app.editor.move_cursor(app.editor.document.get_location_from_index(sql.index('teams')))
            await pilot.press('f9')
            assert popup.display and popup._add_source.display and app.editor.has_focus
            await pilot.press('alt+enter')
            await wait_for_missing_sources(pilot, 0)
            text = file.read_text()
            assert text.startswith('# owners: keep this unsaved note')
            assert yaml.safe_load(text)['sources'] == [{'name': 'people', 'schema': 'workforce',
                                                       'tables': [{'name': 'staff'}, {'name': 'teams'}]}]
            assert app._dbt_page(str(home), existing)['document'] == text
            await pilot.press('f9')
            assert not popup._add_source.display and app.editor.text == sql
        assert workspace(tmp_path).dbt_sources_path == default

    asyncio.run(scenario())


def test_physical_hover_rechecks_changed_project_before_writing(tmp_path, parquet_source):
    home = project(tmp_path, model_path='transform')
    model = 'transform/report.sql'
    put(home, model, 'select * from data')
    path = home / 'transform/sources.yml'
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(150, 54)) as pilot:
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(home))
            app.open_dbt_file(str(home), model)
            await feedback_ready(app, pilot)
            editor = app.editor
            editor.move_cursor((0, editor.text.index('data')))
            await pilot.press('f9')
            popup = editor.parent.query_one(RelationHover)
            assert popup.display and popup._add_source.display
            path.write_text('# added by another editor\nversion: 2\n', encoding='utf-8')
            await pilot.press('alt+enter')
            await feedback_ready(app, pilot)
            assert 'changed' in str(app.query_one('#status').content).lower()
            assert 'sources:' not in path.read_text()
            await pilot.press('f9', 'alt+enter')
            await feedback_ready(app, pilot)
            assert path.read_text().startswith('# added by another editor')
            assert yaml.safe_load(path.read_text())['sources'] == [{'name': 'main', 'tables': [{'name': 'data'}]}]
            await pilot.press('f9')
            assert popup.display and not popup._add_source.display
            assert editor.text == 'select * from data' and not app.session.history

    asyncio.run(scenario())
