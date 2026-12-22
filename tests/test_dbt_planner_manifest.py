"""The live review and its totals must agree with the actual properties drafts."""
import yaml

from datapug_dbt.ai.dbt_documentation import DocumentationResult
from datapug_dbt.dbt_profiles import DbtTargetSettings
from datapug_dbt.dbt_project_docs import DocCounts
from datapug.formatting import DEFAULT_FORMATTING
from datapug.sql import ColumnDef, SchemaContext, TableDef
from datapug_dbt.tui.dbt_maintenance_plan import build_maintenance_plan
from tests.test_dbt_exchange import project, put


def review(root, schema=SchemaContext(), progress=None, describe=None):
    return build_maintenance_plan(str(root), (), document=True, dialect='postgres', formatting=DEFAULT_FORMATTING,
                                  settings=DbtTargetSettings(), schema=schema, postgres=('', '', '', ''),
                                  progress=progress, describe=describe)


def test_events_and_counts_describe_only_staged_changes(tmp_path):
    root = project(tmp_path)
    put(root, 'models/report.sql', "select id, amount * 2 as doubled from {{ source('raw', 'sales') }}")
    put(root, 'models/shared.yml', '''sources:
  - name: raw
    tables:
      - name: sales
        columns:
          - {name: id, description: Curated, data_type: integer, meta: {owner: sales}}
          - {name: obsolete, description: Removed}
models:
  - name: report
    columns: [{name: outdated}]
''')
    schema = SchemaContext((TableDef('raw.sales', columns=(ColumnDef('id', 'integer'), ColumnDef('amount', 'numeric'))),))
    events = []
    plan = review(root, schema, events.append)
    assert len(plan.drafts) == 1
    source, = (r for r in plan.manifest if r.kind == 'source')
    model, = (r for r in plan.manifest if r.kind == 'model')
    versions = [r for e in events for r in e.tables if r.key == source.key]
    assert versions[0].status == 'pending' and versions[0].columns[0].status == 'checked'
    amount_states = [(r.status, c.status) for r in versions for c in r.columns if c.name == 'amount']
    assert amount_states[0] == ('pending', 'pending') and amount_states[-1] == ('checked', 'checked')
    assert ('pending', 'checked') in amount_states
    assert {c.name: c.status for c in model.columns} == {'id': 'undocumented', 'doubled': 'checked', 'outdated': 'checked'}
    assert next(c.detail for c in source.columns if c.name == 'obsolete') == 'Column removed'
    assert plan.summary['source'] == DocCounts(columns_added=1, columns_removed=1, column_descriptions_added=1,
                                              table_descriptions_added=1, data_types_changed=1,
                                              source_descriptions_added=1, metadata_changed=1)
    assert plan.summary['model'].columns_added == 2 and plan.summary['model'].columns_removed == 1
    assert plan.summary['model'].column_descriptions_added == 1
    put(root, plan.drafts[0].path, plan.drafts[0].text)
    unchanged = review(root, schema)
    assert not unchanged.drafts and unchanged.summary == {'source': DocCounts(), 'model': DocCounts()}
    assert all(r.status == 'checked' for r in unchanged.manifest)


def test_failed_file_is_skipped_without_counting_provisional_edits(tmp_path):
    root = project(tmp_path)
    put(root, 'models/orders.sql', 'select 1 as actual')
    put(root, 'models/orders.yml', '''models:
  - name: orders
    columns: &shared [{name: old}]
meta: {archive: *shared}
''')
    put(root, 'models/ok.sql', 'select 42 as answer')
    plan = review(root)
    assert [d.path for d in plan.drafts] == ['models/ok.yml']
    skipped, = (r for r in plan.manifest if r.status == 'skipped')
    assert {c.name for c in skipped.columns} == {'old', 'actual'}
    assert all(c.status == 'skipped' for c in skipped.columns)
    assert plan.summary['model'] == DocCounts(tables_added=1, columns_added=1, column_descriptions_added=1,
                                             data_types_changed=1)


def test_versioned_models_count_shared_declaration_once_and_show_effective_columns(tmp_path):
    root = project(tmp_path)
    put(root, 'models/first.sql', 'select 1 as id, 2 as first_only')
    put(root, 'models/latest.sql', 'select 1 as id, 3 as last_only')
    put(root, 'models/schema.yml', '''models:
  - name: records
    latest_version: 2
    columns: [{name: id}, {name: stale}]
    versions:
      - {v: 1, defined_in: first}
      - {v: 2, defined_in: latest, columns: [{include: '*', exclude: [stale]}]}
''')
    events = []
    plan = review(root, progress=events.append)
    first = next(e for e in events if e.tables)
    assert {frozenset(c.name for c in r.columns) for r in first.tables} == {frozenset({'id'}), frozenset({'id', 'stale'})}
    assert plan.summary['model'] == DocCounts(columns_added=2, columns_removed=1, column_descriptions_added=2,
                                             data_types_changed=3)
    assert {frozenset(c.name for c in r.columns) for r in plan.manifest} == {
        frozenset({'id', 'stale', 'first_only'}), frozenset({'id', 'last_only'})}


def test_new_live_source_shares_a_file_with_existing_groups_and_model(tmp_path):
    root = project(tmp_path)
    put(root, 'models/sources.sql', 'select 42 as answer')
    put(root, 'models/sources.yml', 'sources: [{name: ingest, schema: raw, tables: [{name: known}]}]\n')
    cols = (ColumnDef('n', 'integer'),)
    schema = SchemaContext(tuple(TableDef(name, columns=cols) for name in
                                 ('raw.known', 'raw.fresh', 'other.also_fresh', 'public.sources')), default_schema='public')
    plan = review(root, schema)
    draft, = plan.drafts
    data = yaml.safe_load(draft.text)
    assert {g['name']: [t['name'] for t in g['tables']] for g in data['sources']} == {'ingest': ['known', 'fresh']}
    assert [m['name'] for m in data['models']] == ['sources']
    assert plan.summary['source'].tables_added == 1
    assert plan.summary['source'].columns_added == plan.summary['source'].column_descriptions_added == 2
    assert plan.summary['source'].table_descriptions_added == 2 and plan.summary['source'].source_descriptions_added == 1
    assert sum(r.kind == 'source' and r.status == 'checked' for r in plan.manifest) == 2


def test_new_group_is_staged_alongside_a_model_in_a_new_properties_file(tmp_path):
    root = project(tmp_path)
    put(root, 'models/sources.sql', 'select 1 as id')
    cols = (ColumnDef('id', 'integer'),)
    schema = SchemaContext(tuple(TableDef(name, columns=cols) for name in
                                 ('public.raw_orders', 'public.sources', 'unrelated.records')), default_schema='public')
    plan = review(root, schema)
    draft, = plan.drafts
    assert draft.path == 'models/sources.yml' and not (root / draft.path).exists()
    data = yaml.safe_load(draft.text)
    group, = data['sources']
    assert group['schema'] == 'public' and [t['name'] for t in group['tables']] == ['raw_orders']
    assert [m['name'] for m in data['models']] == ['sources']
    assert plan.summary['source'] == DocCounts(tables_added=1, columns_added=1, column_descriptions_added=1,
                                              table_descriptions_added=1, source_descriptions_added=1,
                                              data_types_changed=1, metadata_changed=1)


def generated(request):
    return DocumentationResult(f'Details about {request.name}.' if request.needs_description else '', tuple(
        (c.name, f'{c.name} of {request.name}.') for c in request.columns if c.needs_description))


def test_ai_receives_only_metadata_for_effective_missing_fields_and_new_tables(tmp_path):
    root = project(tmp_path)
    put(root, 'models/report.sql', "select id, amount, 'secret-sql-literal' as derived from {{ source('raw', 'sales') }}")
    path = 'models/shared.yml'
    put(root, path, '''sources:
  - name: raw
    tables:
      - name: sales
        description: 'secret-authored-table'
        columns: [{name: id, description: 'secret-authored-column'}, {name: gone}]
models:
  - name: report # keep this comment
    columns: [{name: id, description: "{{ doc('keep') }}"}]
''')
    schema = SchemaContext((TableDef('raw.sales', columns=(ColumnDef('id', 'integer'),
                            ColumnDef('amount', 'numeric', 'secret-catalog-comment', ('secret-row',)))),
                            TableDef('raw.fresh', columns=(ColumnDef('message', 'text'),))))
    requests, events = {}, []

    def describe(request):
        assert request.name not in requests
        requests[request.name] = request
        assert 'Requesting AI descriptions' in events[-1].stage
        table, = events[-1].tables
        assert {c.name for c in table.columns if c.status == 'pending'} == {
            c.name for c in request.columns if c.needs_description}
        assert all(token not in repr(request) for token in ('secret-', 'source(', 'Constant expression', 'select ', 'doc('))
        return generated(request)

    plan = review(root, schema, events.append, describe)
    assert set(requests) == {'sales', 'fresh', 'report'}
    assert not requests['sales'].needs_description and requests['report'].needs_description
    assert [(c.name, c.data_type, c.needs_description) for c in requests['sales'].columns] == [
        ('id', 'integer', False), ('amount', 'numeric', True)]
    draft, = plan.drafts
    assert '# keep this comment' in draft.text
    data = yaml.safe_load(draft.text)
    sales, fresh = data['sources'][0]['tables']
    report, = data['models']
    assert sales['description'] == 'secret-authored-table'
    assert [c['description'] for c in sales['columns']] == ['secret-authored-column', 'amount of sales.']
    assert fresh['description'] == 'Details about fresh.' and fresh['columns'][0]['description'] == 'message of fresh.'
    assert report['description'] == 'Details about report.'
    assert [c['description'] for c in report['columns']] == ["{{ doc('keep') }}", 'amount of report.', 'derived of report.']
    assert plan.summary['model'].table_descriptions_added == 1 and plan.summary['model'].column_descriptions_added == 2
    put(root, path, draft.text)
    assert not review(root, schema, events.append, describe).drafts  # describe rejects repeat requests.


def test_ai_upgrades_only_exact_offline_text(tmp_path):
    root = project(tmp_path)
    path = 'models/schema.yml'
    put(root, path, '''sources:
  - name: raw
    tables:
      - name: sales
        columns: [{name: custom, description: 'Column custom in raw.sales (integer). Curated suffix.'}]
models: [{name: report}]
''')
    put(root, 'models/report.sql', "select 1 as fixed from {{ source('raw', 'sales') }}")
    schema = SchemaContext((TableDef('raw.sales', columns=(ColumnDef('custom', 'integer'), ColumnDef('id', 'integer'))),))
    prior, = review(root, schema).drafts
    put(root, path, prior.text)
    requests = []

    def describe(request):
        requests.append(request)
        return generated(request)

    plan = review(root, schema, describe=describe)
    draft, = plan.drafts
    source, = (r for r in requests if r.kind == 'source')
    assert source.needs_description and {c.name for c in source.columns if c.needs_description} == {'id'}
    data = yaml.safe_load(draft.text)
    group = data['sources'][0]
    sales = group['tables'][0]
    assert 'Details about sales' in group['description'] and sales['description'] == 'Details about sales.'
    assert [c['description'] for c in sales['columns']] == ['Column custom in raw.sales (integer). Curated suffix.',
                                                          'id of sales.']
    assert data['models'][0]['columns'][0]['description'] == 'fixed of report.'
    assert plan.summary['source'] == DocCounts(column_descriptions_updated=1, table_descriptions_updated=1,
                                              source_descriptions_updated=1)
    assert plan.summary['model'] == DocCounts(column_descriptions_updated=1, table_descriptions_added=1)


def test_versioned_ai_requests_shared_column_once_and_preserves_selectors(tmp_path):
    root = project(tmp_path)
    put(root, 'models/first.sql', 'select 1 as id, 2 as first_only')
    put(root, 'models/latest.sql', 'select 1 as id, 3 as last_only')
    put(root, 'models/schema.yml', '''models:
  - name: records
    columns: [{name: id}]
    versions:
      - {v: 1, defined_in: first}
      - {v: 2, defined_in: latest, description: Authored, columns: [{include: '*'}]}
''')
    requests = []

    def describe(request):
        requests.append(request)
        return generated(request)

    plan = review(root, describe=describe)
    assert len(requests) == 2 and sum(r.needs_description for r in requests) == 1
    assert sum(c.name == 'id' and c.needs_description for r in requests for c in r.columns) == 1
    assert plan.summary['model'] == DocCounts(column_descriptions_added=3, columns_added=2, data_types_changed=3,
                                             table_descriptions_added=1)
    draft, = plan.drafts
    model = yaml.safe_load(draft.text)['models'][0]
    assert 'description' in model['columns'][0]
    first, latest = model['versions']
    assert first['description'] == 'Details about records_v1.' and latest['description'] == 'Authored'
    assert latest['columns'][0] == {'include': '*'}
    assert latest['columns'][1]['description'] == 'last_only of records_v2.'
