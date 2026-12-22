"""Reviewed documentation against PostgreSQL's actual catalog and dbt's parser."""
from uuid import uuid4

import yaml
from textual.widgets import Button

from datapug_dbt.dbt_profiles import postgres_profile_output
from datapug.engine import refresh_source_schema
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.omp_test_support import offline_manifest
from tests.test_dbt_exchange import project, put
from tests.test_dbt_project_maintenance import review
from tests.test_dbt_workspace import open_home
from tests.test_native_engine import postgres_source
from tests.test_native_tui import async_test


@async_test
async def test_review_applies_only_proven_postgres_columns_and_dbt_can_parse_them(tmp_path, postgres_source, monkeypatch):
    con = postgres_source.con
    ns, role = ('docs_' + uuid4().hex for _ in range(2))
    root = project(tmp_path, extra={'profile': 'demo', 'config-version': 2})
    profile = put(tmp_path, 'wizard/profiles.yml', yaml.safe_dump({
        'demo': {'target': 'dev', 'outputs': {'dev': postgres_profile_output('demo')}},
    }))
    monkeypatch.setenv('DBT_PROFILES_DIR', str(profile.parent))
    for field in ('host', 'port', 'database', 'user', 'schema', 'sslmode'):
        monkeypatch.setenv('DBT_PG_' + field.upper(), str(postgres_source.postgres[field]))
    for key in ('PGHOSTADDR', 'PGOPTIONS', 'PGSERVICE'):
        monkeypatch.delenv(key, raising=False)

    original = f'''version: 2
sources:
  - name: warehouse
    database: {con.info.dbname!r}
    schema: {ns}
    tables:
      - name: ledger
        columns:
          - name: id
            data_type: smallint
            config: {{meta: {{team: finance}}}}
          - name: dropped
      - name: limited
        columns: [{{name: hidden, description: Curated contract}}]
      - name: emptied
        columns: [{{name: dropped}}]
  - name: elsewhere
    database: other_{ns}
    schema: {ns}
    tables:
      - name: ledger
        columns: [{{name: foreign_field, description: Another database}}]
models:
  - name: partial
    columns: [{{name: unverified, description: Keep until visible}}]
'''
    props = put(root, 'models/properties.yml', original)
    put(root, 'models/partial.sql', "select * from {{ source('warehouse', 'limited') }}")
    put(root, 'models/summary.sql', "select id, amount * 2 as double_amount from {{ source('warehouse', 'ledger') }}")
    with con.transaction():
        con.execute(f'CREATE ROLE {role} NOLOGIN')
        con.execute(f'CREATE SCHEMA {ns}')
        con.execute(f'CREATE TABLE {ns}.ledger (id bigint, amount numeric(8,2), dropped text)')
        con.execute(f'ALTER TABLE {ns}.ledger DROP COLUMN dropped')
        con.execute(f"COMMENT ON COLUMN {ns}.ledger.amount IS 'Recorded amount'")
        con.execute(f'CREATE TABLE {ns}.limited (visible date, hidden text)')
        con.execute(f'CREATE TABLE {ns}.emptied (dropped integer)')
        # The dbt model summary belongs to its target schema, not this raw schema.
        con.execute(f'CREATE TABLE {ns}.summary (raw_total integer)')
        con.execute(f'ALTER TABLE {ns}.emptied DROP COLUMN dropped')
        con.execute(f'GRANT USAGE ON SCHEMA {ns} TO {role}')
        con.execute(f'GRANT SELECT (id, amount) ON {ns}.ledger TO {role}')
        con.execute(f'GRANT SELECT (visible) ON {ns}.limited TO {role}')
        con.execute(f'GRANT SELECT ON {ns}.emptied TO {role}')
        con.execute(f'GRANT SELECT ON {ns}.summary TO {role}')
    try:
        con.execute(f'SET ROLE {role}')
        refresh_source_schema(postgres_source)
        session = Session({postgres_source.id: postgres_source}, data_dir=tmp_path / 'workspace')
        app = DataPugApp(session)
        async with app.run_test(size=(145, 52)) as pilot:
            tree = await open_home(app, pilot, root)
            form = await review(app, pilot, tree, 'document-project')
            assert {d.path for d in form.plan.drafts} == {'models/properties.yml', 'models/summary.yml'}
            assert props.read_text() == original and not (root / 'models/summary.yml').exists()
            # The same schema/table names in a different target must not authorize removal.
            monkeypatch.setenv('DBT_PG_DATABASE', 'other_' + ns)
            assert await pilot.click('#maintenance-apply')
            await app.workers.wait_for_complete()
            assert app.screen is form and props.read_text() == original
            assert not (root / 'models/summary.yml').exists()
            await pilot.press('escape')
            monkeypatch.setenv('DBT_PG_DATABASE', con.info.dbname)
            await review(app, pilot, tree, 'document-project')
            assert await pilot.click('#maintenance-apply')
            await app.workers.wait_for_complete()
            await pilot.pause()
            form = await review(app, pilot, tree, 'document-project')
            assert not form.plan.drafts and form.query_one('#maintenance-apply', Button).disabled
            assert not session.history
    finally:
        con.execute('RESET ROLE')
        with con.transaction():
            con.execute(f'DROP SCHEMA {ns} CASCADE')
            con.execute(f'DROP ROLE {role}')

    # Parse the published project using the pinned adapter, against a deliberately unreachable profile.
    manifest = offline_manifest(tmp_path, root)
    sources = manifest['sources']
    ledger = sources['source.demo.warehouse.ledger']
    assert 'Recorded amount' in ledger['description'] and 'dropped' not in ledger['description']
    assert list(ledger['columns']) == ['id', 'amount']
    assert ledger['columns']['id']['data_type'] == 'bigint'
    assert ledger['columns']['id']['config']['meta'] == {'team': 'finance'}
    assert ledger['columns']['amount']['data_type'] == 'numeric(8,2)'
    limited = sources['source.demo.warehouse.limited']['columns']
    assert limited['hidden']['description'] == 'Curated contract' and limited['visible']['data_type'] == 'date'
    assert not sources['source.demo.warehouse.emptied']['columns']
    assert list(sources['source.demo.warehouse.summary']['columns']) == ['raw_total']
    assert list(sources['source.demo.elsewhere.ledger']['columns']) == ['foreign_field']
    assert manifest['nodes']['model.demo.partial']['columns']['unverified']['description'] == 'Keep until visible'
    columns = manifest['nodes']['model.demo.summary']['columns']
    assert list(columns) == ['id', 'double_amount'] and not columns['id']['description']
    assert 'amount' in columns['double_amount']['description']
