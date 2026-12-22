"""Only a scoped dbt docs invocation can supplement the offline maintenance review."""
import json

import pytest
import yaml

from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug.formatting import DEFAULT_FORMATTING
from datapug.sql import SchemaContext
from datapug_dbt.tui.dbt_maintenance_plan import build_maintenance_plan
from tests.test_dbt_exchange import project, put


INVOCATION = '02d449a3-1fcd-4861-9228-22346872e759'
SQL = 'select * from unknown_relation'
MODEL = 'model.demo.report'
SOURCE = 'source.demo.raw.events'


def header(kind, version):
    return {'invocation_id': INVOCATION, 'dbt_schema_version': f'https://schemas.getdbt.com/dbt/{kind}/v{version}.json'}


def fixture(tmp_path):
    root = project(tmp_path, extra={'profile': 'demo', 'target-path': 'artifacts'})
    profile = put(tmp_path, 'generated/profiles.yml', '''demo:
  target: dev
  outputs:
    dev: {type: postgres, host: localhost, port: 1, dbname: warehouse, schema: dev}
''')
    put(root, 'models/report.sql', SQL)
    put(root, 'models/schema.yml', '''version: 2
models:
  - name: report
    columns: [{name: retained, description: Curated}]
sources:
  - name: raw
    tables:
      - name: events
        columns: [{name: retained, description: Source}]
''')
    model = {'unique_id': MODEL, 'resource_type': 'model', 'name': 'report', 'package_name': 'demo',
             'database': 'warehouse', 'schema': 'dev', 'alias': 'report', 'raw_code': SQL,
             'original_file_path': 'models/report.sql', 'config': {}}
    src = {'unique_id': SOURCE, 'resource_type': 'source', 'name': 'events', 'source_name': 'raw',
           'package_name': 'demo', 'database': 'warehouse', 'schema': 'raw', 'identifier': 'events',
           'original_file_path': 'models/schema.yml', 'config': {}}
    manifest = {'metadata': {**header('manifest', 12), 'project_name': 'demo', 'adapter_type': 'postgres'},
                'nodes': {MODEL: model}, 'sources': {SOURCE: src}}
    results = {'metadata': header('run-results', 6), 'args': {'which': 'generate', 'profile': 'demo', 'target': 'dev',
               'project_dir': str(root), 'profiles_dir': str(profile.parent), 'target_path': 'artifacts/dev'}}

    def table(uid, schema, name):
        return {'unique_id': uid, 'metadata': {'database': 'warehouse', 'schema': schema, 'name': name},
                'columns': {'hint': {'name': 'hint', 'index': 1, 'type': 'integer', 'comment': 'Warehouse note'}}}

    catalog = {'metadata': header('catalog', 1), 'nodes': {MODEL: table(MODEL, 'dev', 'report')},
               'sources': {SOURCE: table(SOURCE, 'raw', 'events')}, 'errors': None}
    args = dict(home=str(root), pages=(), document=True, dialect='postgres', formatting=DEFAULT_FORMATTING,
                settings=DbtTargetSettings(str(profile)), schema=SchemaContext(), postgres=('', '', '', ''))
    return root, args, {'catalog': catalog, 'manifest': manifest, 'run_results': results}


def save(root, artifacts, directory='artifacts/dev'):
    for name, data in artifacts.items():
        put(root, f'{directory}/{name}.json', json.dumps(data))


def test_verified_catalog_is_advisory_and_fingerprinted(tmp_path):
    root, args, artifacts = fixture(tmp_path)
    save(root, artifacts)
    plan = build_maintenance_plan(**args)
    assert len(plan.drafts) == 1 and 'advisory' in ' '.join(plan.notes)
    data = yaml.safe_load(plan.drafts[0].text)
    model = data['models'][0]['columns']
    assert model == [{'name': 'retained', 'description': 'Curated'}, {'name': 'hint', 'data_type': 'integer'}]
    source = data['sources'][0]['tables'][0]
    retained, added = source['columns']
    assert retained['name'] == 'retained' and retained['description'] == 'Source'
    assert added == {'name': 'hint', 'description': 'Warehouse note', 'data_type': 'integer', 'config': {'meta': {}}}
    # Even an edit outside the fields we import invalidates the reviewed evidence.
    artifacts['catalog']['nodes'][MODEL]['stats'] = {'not_used': {}}
    put(root, 'artifacts/dev/catalog.json', json.dumps(artifacts['catalog']))
    fresh = build_maintenance_plan(**args)
    assert fresh.drafts == plan.drafts and fresh.metadata != plan.metadata
    assert (root / 'models/report.sql').read_text() == SQL


@pytest.mark.parametrize('bad', ['unscoped', 'wrong_target', 'wrong_profile_dir', 'wrong_project', 'wrong_invocation',
                                 'unknown_schema', 'catalog_errors', 'duplicate_key', 'too_large', 'missing_results'])
def test_unverified_catalog_is_not_used(tmp_path, bad):
    root, args, artifacts = fixture(tmp_path)
    authored_only = build_maintenance_plan(**args).drafts
    if bad == 'wrong_target':
        artifacts['run_results']['args']['target'] = 'prod'
    elif bad == 'wrong_profile_dir':
        artifacts['run_results']['args']['profiles_dir'] = str(tmp_path / 'other')
    elif bad == 'wrong_project':
        artifacts['manifest']['metadata']['project_name'] = 'other'
    elif bad == 'wrong_invocation':
        artifacts['catalog']['metadata']['invocation_id'] = '14fb420f-23f1-4b87-b679-eaf27b720235'
    elif bad == 'unknown_schema':
        artifacts['catalog']['metadata'].update(header('catalog', 99))
    elif bad == 'catalog_errors':
        artifacts['catalog']['errors'] = ['fixture-private-diagnostic']
    elif bad == 'missing_results':
        del artifacts['run_results']
    save(root, artifacts, 'artifacts' if bad == 'unscoped' else 'artifacts/dev')
    catalog = root / 'artifacts/dev/catalog.json'
    if bad == 'duplicate_key':
        catalog.write_text('{"sources":{},' + json.dumps(artifacts['catalog'])[1:])
    elif bad == 'too_large':
        with catalog.open('r+b') as stream:
            stream.truncate(32 * 1024 * 1024 + 1)
    plan = build_maintenance_plan(**args)
    assert plan.drafts == authored_only and 'fixture-private-diagnostic' not in ' '.join(plan.notes)


def test_stale_local_identity_or_unsafe_comments_are_ignored(tmp_path):
    root, args, artifacts = fixture(tmp_path)
    authored_only = build_maintenance_plan(**args).drafts
    artifacts['manifest']['nodes'][MODEL]['raw_code'] = 'select * from previous_relation'
    artifacts['catalog']['sources'][SOURCE]['metadata']['name'] = 'EVENTS'
    save(root, artifacts)
    assert build_maintenance_plan(**args).drafts == authored_only
    artifacts['catalog']['sources'][SOURCE]['metadata']['name'] = 'events'
    artifacts['catalog']['sources'][SOURCE]['columns']['hint']['comment'] = '{{ dynamic_expression() }}'
    save(root, artifacts)
    assert build_maintenance_plan(**args).drafts == authored_only


def test_complete_projection_accepts_metadata_not_extra_artifact_columns(tmp_path):
    root, args, artifacts = fixture(tmp_path)
    sql = 'select 1 as hint'
    put(root, 'models/report.sql', sql)
    artifacts['manifest']['nodes'][MODEL]['raw_code'] = sql
    artifacts['catalog']['nodes'][MODEL]['columns']['previous'] = {
        'index': 2, 'name': 'previous', 'type': 'text', 'comment': 'Obsolete'}
    save(root, artifacts)
    plan = build_maintenance_plan(**args)
    columns = yaml.safe_load(plan.drafts[0].text)['models'][0]['columns']
    assert [col['name'] for col in columns] == ['hint']
    assert columns[0]['description'] == 'Warehouse note'
