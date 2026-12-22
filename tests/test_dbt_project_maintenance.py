"""Real project Actions: stage, inspect, abandon, apply, and refuse stale evidence."""
from dataclasses import replace

import pytest
import yaml
from textual.widgets import Button, Static, TextArea

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import file_revision
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug.formatting import DEFAULT_FORMATTING
from datapug.sql import SchemaContext
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_maintenance_plan import LinkedInput, build_maintenance_plan
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, workspace
from tests.test_native_tui import async_test


PROFILE = replace(DEFAULT_FORMATTING, keyword_case="upper", predicate_break="preserve")


async def review(app, pilot, tree, key):
    await select(tree, pilot, ("action", key))
    await app.workers.wait_for_complete()
    await pilot.pause()
    return app.screen


@async_test
async def test_format_reviews_every_model_and_only_models(tmp_path):
    root = project(tmp_path, model_path="transform", extra={"model-paths": ["transform", "other"],
                   "macro-paths": ["transform/m"], "test-paths": ["transform/tests"], "target-path": "transform/build"})
    path = "transform/core/report.sql"
    tag = "{{ ref( 'sample' ) }}"
    body = f"select id from {tag}\r\nwhere id=1\r\n"
    report = put(root, path, "\ufeff" + body)
    outputs = [put(root, f"other/{i}.sql", "select 1 as id\n") for i in range(21)]
    kept = [put(root, name, "select 2 from data\n") for name in (
        "transform/m/utility.sql", "transform/tests/no_rows.sql", "transform/build/compiled.sql", "tests/check.sql",
        "models/old.sql", "transform/skip.sql", "transform/vendor/skip.sql", "transform/python_model.py")]
    put(root, ".dbtignore", "transform/skip.sql\n")
    put(root, "transform/.gitignore", "vendor/\n")
    session = workspace(tmp_path)
    session.update_settings(formatting={"postgres": PROFILE})
    app = DataPugApp(session)
    async with app.run_test(size=(138, 50)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        active, pages = app._document_identity, len(session.workspace['pages'])
        app.editor.move_cursor((1, 1))
        form = await review(app, pilot, tree, "format-project")
        assert len(form.plan.drafts) == 22
        assert {d.path for d in form.plan.drafts} == {path, *(f"other/{i}.sql" for i in range(21))}
        assert not form.query_one('#maintenance-apply', Button).disabled
        assert await pilot.click('#maintenance-next')
        assert "Python" in form.query_one('#maintenance-review', TextArea).text
        assert await pilot.click('#maintenance-next')
        assert "+++" in form.query_one('#maintenance-review', TextArea).text
        await pilot.press('escape')
        assert app.screen is not form and report.read_bytes() == ("\ufeff" + body).encode()
        assert all(p.read_bytes() == b"select 1 as id\n" for p in outputs)

        await review(app, pilot, tree, "format-project")
        assert await pilot.click('#maintenance-apply')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app._document_identity == active and app.editor.cursor_location == (1, 1)
        assert app.editor.text == report.read_bytes().decode('utf-8-sig')
        assert app.editor.text.startswith('SELECT') and tag in app.editor.text and '\r\n' in app.editor.text
        assert report.read_bytes().startswith(b'\xef\xbb\xbf') and app._dbt_file['revision'] == file_revision(app.editor.text)
        assert all(p.read_bytes() == b"SELECT 1 AS id\n" for p in outputs)
        assert all(p.read_bytes() == b"select 2 from data\n" for p in kept)
        assert len(session.workspace['pages']) == pages and not session.history
        form = await review(app, pilot, tree, "format-project")
        assert not form.plan.drafts and form.query_one('#maintenance-apply', Button).disabled
        assert 'Python' in form.query_one('#maintenance-review', TextArea).text


@async_test
async def test_document_refuses_changed_model_then_updates_linked_yaml_offline(tmp_path):
    root = project(tmp_path)
    original = "# keep this\nversion: 2\nmodels:\n  - name: report\n    description: Keep me\n"
    properties = put(root, 'models/models.yml', original)
    model = put(root, 'models/report.sql', 'select 1 as first_value\n')
    session = workspace(tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(138, 50)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ('file', 'models/models.yml'))
        active = app._document_identity
        form = await review(app, pilot, tree, 'document-project')
        assert [d.path for d in form.plan.drafts] == ['models/models.yml']
        assert await pilot.click('#maintenance-next')
        assert 'first_value' in form.query_one('#maintenance-review', TextArea).text
        assert properties.read_text() == original
        model.write_bytes(b'select 2 as second_value\n')
        assert await pilot.click('#maintenance-apply')
        await app.workers.wait_for_complete()
        assert app.screen is form and 'changed' in str(form.query_one('#dbt-message', Static).content)
        assert properties.read_text() == original and model.read_bytes() == b'select 2 as second_value\n'
        await pilot.press('escape')
        await review(app, pilot, tree, 'document-project')
        assert await pilot.click('#maintenance-apply')
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app._document_identity == active and app.editor.text == properties.read_text()
        assert app.editor.text.startswith('# keep this\n')
        declaration = yaml.safe_load(app.editor.text)['models'][0]
        assert declaration['description'] == 'Keep me'
        assert [c['name'] for c in declaration['columns']] == ['second_value']
        assert declaration['columns'][0]['description'] and not session.history
        form = await review(app, pilot, tree, 'document-project')
        assert form.query_one('#maintenance-apply', Button).disabled and not form.plan.drafts


def test_dirty_authored_inputs_are_used_but_never_published_as_unrelated_changes(tmp_path):
    root = project(tmp_path)
    model = 'models/report.sql'
    original = 'select 1 as old_name'
    put(root, model, original)
    unrelated = put(root, 'notes.md', 'authored')
    dirty = LinkedInput(model, file_revision(original), True, 'select 2 as new_name', False)
    notes = LinkedInput('notes.md', file_revision('authored'), True, 'private draft', False)
    args = dict(home=str(root), pages=(dirty, notes), dialect='postgres', formatting=PROFILE,
                settings=DbtTargetSettings(), schema=SchemaContext(), postgres=('', '', '', ''))
    plan = build_maintenance_plan(document=True, **args)
    assert [d.path for d in plan.drafts] == ['models/report.yml']
    assert 'new_name' in plan.drafts[0].text and 'old_name' not in plan.drafts[0].text
    with pytest.raises(DbtError, match='conflicting draft.*report.sql'):
        build_maintenance_plan(document=False, **args)
    assert unrelated.read_text() == 'authored' and (root / model).read_text() == original
    assert not (root / 'models/report.yml').exists()


@pytest.mark.parametrize(('fixture', 'relation', 'types'), [
    ('parquet_source', 'data', ('BIGINT', 'VARCHAR')), ('d1_source', 'records', ('INTEGER', 'TEXT')),
])
@async_test
async def test_document_rechecks_live_catalog_before_removing_columns(tmp_path, request, fixture, relation, types):
    source = request.getfixturevalue(fixture)
    harness = request.getfixturevalue('d1_harness') if fixture == 'd1_source' else None
    root = project(tmp_path)
    original = ("version: 2\nsources:\n  - name: local\n    schema: main\n    tables:\n"
                f"      - name: input\n        identifier: {relation}\n        columns:\n"
                "          - {name: retired, description: Old}\n"
                "          - {name: id, description: Curated identifier, data_type: stale, config: {meta: {team: ops}}}\n")
    properties = put(root, 'models/sources.yml', original)
    put(root, 'models/view.sql', "select id as record_id, label, id + 1 as next_id from {{ source('local', 'input') }}")
    model_path = root / 'models/view.yml'
    session = Session({source.id: source}, data_dir=tmp_path / 'workspace')
    app = DataPugApp(session)
    async with app.run_test(size=(138, 50)) as pilot:
        tree = await open_home(app, pilot, root)
        if harness:
            harness.connection.execute('ALTER TABLE records ADD COLUMN external_note TEXT')
        form = await review(app, pilot, tree, 'document-project')
        assert [d.path for d in form.plan.drafts] == ['models/sources.yml', 'models/view.yml']
        assert properties.read_text() == original and not model_path.exists()
        assert await pilot.click('#maintenance-next')
        diff = form.query_one('#maintenance-review', TextArea).text
        assert 'retired' in diff and 'label' in diff
        if harness:
            assert 'external_note' in diff
            harness.connection.execute('ALTER TABLE records DROP COLUMN external_note')
        else:
            session.refresh_schema()
        assert await pilot.click('#maintenance-apply')
        await app.workers.wait_for_complete()
        assert form.query_one('#maintenance-apply', Button).disabled and properties.read_text() == original
        assert not model_path.exists()
        await pilot.press('escape')
        await review(app, pilot, tree, 'document-project')
        assert await pilot.click('#maintenance-apply')
        await app.workers.wait_for_complete()
        group = yaml.safe_load(properties.read_text())['sources'][0]
        table = group['tables'][0]
        assert group['description'] and 'Curated identifier' in table['description'] and 'retired' not in table['description']
        identifier, label = table['columns']
        assert (identifier['name'], label['name']) == ('id', 'label')
        assert (identifier['data_type'], label['data_type']) == types
        assert identifier['description'] == 'Curated identifier' and label['description']
        assert identifier['config']['meta'] == {'team': 'ops'} and label['config']['meta'] == {}
        columns = yaml.safe_load(model_path.read_bytes())['models'][0]['columns']
        assert [c['name'] for c in columns] == ['record_id', 'label', 'next_id']
        assert not any(c.get('description') for c in columns[:2]) and 'id' in columns[2]['description']
        form = await review(app, pilot, tree, 'document-project')
        assert not form.plan.drafts and form.query_one('#maintenance-apply', Button).disabled
        assert not session.history
