"""Local baseline metadata, target receipts and explicit keyed materialization reads."""
import asyncio
import json
from threading import Event
from uuid import uuid4

import pytest
import yaml
from textual.widgets import Button, Input, Static

from datapug import dbt_run
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles
from datapug.dbt_impact import DataChange, compare_materializations, model_impact
from datapug.dbt_index import DbtIndex
from datapug.dbt_profiles import DbtTargetSettings, postgres_route
from datapug.engine import execute_sql
from datapug.sql import SchemaContext, relation_name
from datapug.tui.app import DataPugApp
from datapug.tui.dbt_impact import DbtImpactScreen
from tests.test_dbt_exchange import project, put
from tests.test_dbt_run import _MANIFEST_SCHEMA, _RESULTS_SCHEMA, _event
from tests.test_dbt_workspace import workspace
from tests.test_native_engine import postgres_source
from tests.toolbar_support import choose_action

PATH = 'models/orders.sql'
MODEL = 'model.demo.orders'


def node(kind, name, *, parent='', **fields):
    return {'unique_id': f'{kind}.demo.{name}', 'resource_type': kind, 'package_name': 'demo', 'name': name,
            'depends_on': {'nodes': [parent] if parent else []}, **fields}


def baseline():
    model = node('model', 'orders', compiled=True, compiled_code='select 1 as id, 2 as old',
                 config={'contract': {'enforced': True}}, columns={'id': {'name': 'id', 'data_type': 'int'},
                 'old': {'name': 'old', 'data_type': 'int'}})
    child = node('model', 'summary', parent=MODEL)
    test = node('test', 'grain', parent=child['unique_id'])
    exp = node('exposure', 'dashboard', parent=child['unique_id'])
    return {'metadata': {'project_name': 'demo', 'adapter_type': 'postgres', 'dbt_schema_version': _MANIFEST_SCHEMA},
            'nodes': {n['unique_id']: n for n in (model, child, test)}, 'exposures': {exp['unique_id']: exp}, 'metrics': {}}


def make_project(tmp_path):
    root = project(tmp_path)
    put(root, PATH, 'select 1 as id, 2 as on_disk')
    put(root, 'models/schema.yml', 'models:\n- name: orders\n  config: {contract: {enforced: false}}\n  columns: [{name: id, data_type: bigint}, {name: added, data_type: int}]\n')
    put(root, 'models/latest.sql', "select id from {{ ref('orders') }}")
    put(root, 'state/manifest.json', json.dumps(baseline()))
    return root


def inspect(root, sql='select 1 as id, 2 as added', settings=None):
    index = DbtIndex(DbtFiles(root), {PATH: sql}, include_artifact=False)
    return model_impact(index, PATH, 'state', SchemaContext(), settings or DbtTargetSettings())


def test_draft_projection_contract_and_transitive_consumers(tmp_path):
    root = make_project(tmp_path)
    result = inspect(root)
    assert set(result.outputs) >= {'- old', '+ added'} and 'on_disk' not in str(result.outputs)
    assert 'id: int -> bigint' in result.contract and 'draft properties not enforced' in result.contract[0]
    assert result.baseline_consumers == ('exposure.demo.dashboard', 'model.demo.summary', 'test.demo.grain')
    assert 'model.demo.latest' in result.draft_consumers
    assert result.unavailable and result.dev is None and result.previous is None
    put(root, 'state/manifest.json', '{}')
    with pytest.raises(DbtError, match='changed'):
        result.check()


@pytest.mark.parametrize('bad', ['project', 'adapter', 'version', 'node', 'duplicate', 'type', 'json'])
def test_wrong_provenance_and_ambiguous_id_refused(tmp_path, bad):
    root = make_project(tmp_path)
    data = baseline()
    if bad == 'project':
        data['metadata']['project_name'] = 'other'
    elif bad == 'adapter':
        data['metadata']['adapter_type'] = 'snowflake'
    elif bad == 'version':
        data['metadata']['dbt_schema_version'] = _MANIFEST_SCHEMA.replace('12', '99')
    elif bad == 'node':
        data['nodes'][MODEL]['version'] = 2
    elif bad == 'duplicate':
        data['nodes']['model.demo.other'] = data['nodes'][MODEL]
    elif bad == 'type':
        data['nodes'][MODEL]['resource_type'] = 'snapshot'
    put(root, 'state/manifest.json', json.dumps(data) if bad != 'json' else '{"nodes":{},"nodes":{}}')
    with pytest.raises(DbtError):
        inspect(root)


def test_incomplete_projections_and_missing_model_do_not_prove_removal(tmp_path):
    root = make_project(tmp_path)
    result = inspect(root, 'select * from {{ ref(var("dynamic")) }}')
    assert '- old' not in result.outputs and any('incomplete' in n for n in result.notices)
    data = baseline()
    del data['nodes'][MODEL]
    put(root, 'state/manifest.json', json.dumps(data))
    assert 'Unknown' in inspect(root).outputs[0]


def test_pilot_explicit_baseline_and_invalidation(tmp_path):
    root = make_project(tmp_path)
    async def scenario():
        app = DataPugApp(workspace(tmp_path))
        async with app.run_test(size=(110, 45)) as pilot:
            app.set_dbt_enabled(True)
            app.set_dbt_project_dir(str(root))
            app.open_dbt_file(str(root), PATH)
            await app.workers.wait_for_complete()
            await choose_action(app, pilot, 'dbt-impact')
            screen = app.screen
            assert isinstance(screen, DbtImpactScreen) and screen.impact is None
            screen.query_one('#impact-baseline', Input).value = 'state'
            await pilot.pause()
            assert screen.impact is None
            await pilot.click('#impact-load')
            await screen.workers.wait_for_complete()
            await pilot.pause()
            assert screen.impact and MODEL in str(screen.query_one('#impact-report', Static).content)
            assert screen.query_one('#impact-read', Button).disabled
            screen.query_one('#impact-baseline', Input).value = 'another'
            await pilot.pause()
            assert screen.impact is None and not app.session.history
    asyncio.run(scenario())


def materializations(root, params, tables, *, base_schema=None, record=True):
    schemas = params['schema'], base_schema or params['schema']
    outputs = {name: {'type': 'postgres', **params, 'schema': schema} for name, schema in zip(('dev', 'base'), schemas)}
    put(root, 'profiles.yml', yaml.safe_dump({'demo': {'target': 'dev', 'outputs': outputs}}))
    files = DbtFiles(root)
    for target, schema, table in zip(('dev', 'base'), schemas, tables):
        settings = DbtTargetSettings(str(root), target)
        run = dbt_run.prepare_dbt_run(str(root), PATH, files.read(PATH).revision, settings, 'build')
        before = dbt_run._before_run(run)
        invocation = str(uuid4())
        meta = {'project_name': 'demo', 'invocation_id': invocation, 'adapter_type': 'postgres'}
        relation = relation_name(params['database'], schema, table)
        model = node('model', 'orders', raw_code=files.read(PATH).text, original_file_path=PATH,
                     config={'materialized': 'table'}, relation_name=relation, schema=schema,
                     database=params['database'], alias=table)
        manifest = {'metadata': {**meta, 'dbt_schema_version': _MANIFEST_SCHEMA}, 'nodes': {MODEL: model}}
        results = {'metadata': {**meta, 'dbt_schema_version': _RESULTS_SCHEMA},
                   'args': {'which': 'build', 'target': target, 'profile': 'demo', 'profiles_dir': str(root)},
                   'results': [{'unique_id': MODEL, 'status': 'success', 'relation_name': relation}]}
        run.artifact_dir.mkdir(parents=True, exist_ok=True)
        for name, data in (('manifest.json', manifest), ('run_results.json', results)):
            (run.artifact_dir / name).write_text(json.dumps(data), encoding='utf8')
            if target == 'base':
                put(root, 'state/' + name, json.dumps(data))
        if record:
            events = dbt_run._Events('build', 1, None)
            events.route = postgres_route(run.target, run._env())
            assert events.route is not None
            _event(events, 'MainReportVersion', 'A001', invocation=invocation)
            assert dbt_run._run_result(run, before, 0, events).nodes
    return DbtTargetSettings(str(root), 'dev')


def test_archive_without_routing_receipt_is_metadata_only(tmp_path):
    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, PATH, 'select 1 as id')
    settings = materializations(root, {'host': 'localhost', 'database': 'test', 'user': 'tester', 'schema': 'public'},
                                ('dev_orders', 'base_orders'), record=False)
    result = inspect(root, settings=settings)
    assert result.previous is None and 'routing receipt' in result.unavailable


@pytest.mark.postgres
def test_live_comparison_uses_recorded_targets_and_validates_key(tmp_path, postgres_source):
    source = postgres_source
    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, PATH, 'select 1 as id')
    params = {k: source.postgres[k] for k in ('host', 'port', 'database', 'user', 'schema')}
    table = 'impact_' + uuid4().hex[:12]
    base_schema = 'baseline_' + uuid4().hex[:12]
    settings = materializations(root, params, (table, table), base_schema=base_schema)
    result = inspect(root, settings=settings)
    assert not result.unavailable, result.unavailable
    assert (result.dev.target.name, result.previous.target.name) == ('dev', 'base')
    targets = [relation_name(schema, table) for schema in (params['schema'], base_schema)]
    def compare(key='id'):
        return compare_materializations(result, source, source.con, key, Event(), timeout=5)
    created = []
    execute_sql(source, f'CREATE SCHEMA {relation_name(base_schema)}')
    try:
        for target, values in zip(targets, ["(1,'match'),(2,'after'),(3,'new')", "(1,'match'),(2,'before'),(4,'old')"]):
            execute_sql(source, f'CREATE TABLE {target} (id integer, val text)')
            created.append(target)
            execute_sql(source, f'INSERT INTO {target} VALUES {values}')
        assert compare() == DataChange(1, 1, 1, 1)
        with pytest.raises(DbtError, match='same named key'):
            compare('missing.column')
        for invalid in ('(2, NULL)', '(NULL, NULL)'):
            execute_sql(source, f'INSERT INTO {targets[0]} VALUES {invalid}')
            with pytest.raises(DbtError, match='nulls or duplicates'):
                compare()
            execute_sql(source, f'DELETE FROM {targets[0]} WHERE val IS NULL')
        put(root, 'state/run_results.json', '{}')
        with pytest.raises(DbtError, match='changed'):
            compare()
    finally:
        for target in created:
            execute_sql(source, f'DROP TABLE {target}')
        execute_sql(source, f'DROP SCHEMA {relation_name(base_schema)}')


def test_parse_comparison_keys_and_diff_row_payloads():
    from decimal import Decimal
    from datapug.dbt_impact import diff_row_payloads, parse_comparison_keys

    assert parse_comparison_keys('id') == ('id',)
    assert parse_comparison_keys('order_id, line_no') == ('order_id', 'line_no')

    for bad in ('', 'id, ', 'a, a', ','.join(f'c{i}' for i in range(9)), 'x' * 64):
        with pytest.raises(DbtError):
            parse_comparison_keys(bad)

    diffs = diff_row_payloads(
        {
            'id': 1,
            'amount': Decimal('100000000000000001'),
            'flag': True,
            'status': 'pending',
            'removed_col': 'old',
        },
        {
            'id': 1,
            'amount': Decimal('100000000000000002'),
            'flag': 1,  # JSONB boolean true != number 1
            'status': 'pending',
            'added_col': 'new',
        },
    )
    assert diffs == (
        ('added_col', '<missing>', 'new'),
        ('amount', '100000000000000001', '100000000000000002'),
        ('flag', 'True', '1'),
        ('removed_col', 'old', '<missing>'),
    )


def test_composite_key_comparison_and_bounded_row_drilldown(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import psycopg.sql as pg
    from datapug import dbt_impact
    from datapug.dbt_impact import DataDiffSample, sample_materialization_changes
    from datapug.engine import DataSource

    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, PATH, 'select 1 as order_id, 1 as line_no, 10 as amount')
    params = {'host': 'localhost', 'port': 5432, 'database': 'analytics', 'user': 'tester', 'schema': 'dev_schema'}
    settings = materializations(root, params, ('orders_dev', 'orders_base'), base_schema='base_schema')
    result = inspect(root, settings=settings)
    assert not result.unavailable, result.unavailable

    class FakeConn:
        closed = False
        info = SimpleNamespace(host='localhost', port=5432, dbname='analytics', user='tester')

    conn = FakeConn()
    source = DataSource('pg', 'pg', '', 'postgres-live', 'postgres', con=conn, default_schema='dev_schema')

    monkeypatch.setattr(pg.Literal, 'as_string', lambda self, _c: f"'{self._obj}'")
    executed_queries: list[str] = []

    def fake_execute_sql(_src, query, *, max_rows=100, readonly=False, timeout=10):
        assert readonly is True
        executed_queries.append(query)
        if 'current_database()' in query:
            return {'rows': [['analytics', 'tester', 'dev_schema', ['pg_catalog', 'dev_schema']]]}
        if 'pg_attribute' in query:
            return {'rows': [
                ['dev_schema', 'orders_dev', 'order_id', 23, -1, 0],
                ['dev_schema', 'orders_dev', 'line_no', 23, -1, 0],
                ['base_schema', 'orders_base', 'order_id', 23, -1, 0],
                ['base_schema', 'orders_base', 'line_no', 23, -1, 0],
            ]}
        if 'pg_catalog.jsonb_each' in query:
            # Single-snapshot combined query returns stats row (row_kind=0) + sampled diff rows (row_kind=1).
            return {'rows': [
                [0, 0, 0, 1, 1, 1, 10, None, None, None],
                [1, 1, None, None, None, None, None, 'changed', '{"order_id": "2", "line_no": "1"}',
                 '[["amount", "100000000000000001", "100000000000000002"], ["flag", "true", "1"]]'],
                [1, 2, None, None, None, None, None, 'added', '{"order_id": "3", "line_no": "2"}', None],
                [1, 3, None, None, None, None, None, 'removed', '{"order_id": "4", "line_no": "1"}', None],
            ]}
        return {'rows': [[0, 1, 1, 1, 10]]}

    monkeypatch.setattr(dbt_impact, 'execute_sql', fake_execute_sql)

    sample = sample_materialization_changes(result, source, conn, 'order_id, line_no', Event(), timeout=5, limit=2)
    assert isinstance(sample, DataDiffSample)
    assert sample.keys == ('order_id', 'line_no')
    assert sample.counts == DataChange(1, 1, 1, 10)
    assert sample.truncated is True
    assert len(sample.rows) == 2
    assert sample.rows[0].status == 'changed'
    assert sample.rows[0].key_values == (('order_id', '2'), ('line_no', '1'))
    assert sample.rows[0].changed_columns == (
        ('amount', '100000000000000001', '100000000000000002'),
        ('flag', 'true', '1'),
    )
    assert sample.rows[1].status == 'added'

    # Must execute ONLY ONE data comparison query (single MVCC snapshot), with server-side JSONB diffing & truncation!
    data_queries = [q for q in executed_queries if 'both_rows' in q]
    assert len(data_queries) == 1
    q = data_queries[0]
    assert 'GROUP BY k0, k1' in q and 'k0 IS NULL OR k1 IS NULL' in q
    assert 'pg_catalog.jsonb_each' in q and 'IS DISTINCT FROM' in q
    assert 'pg_catalog.left(' in q and 'LIMIT 20' in q
    assert 'ORDER BY row_kind, ord' in q

    formatted = DbtImpactScreen._format_sample(sample)
    assert '[CHANGED] order_id=2, line_no=1 | amount: 100000000000000001 -> 100000000000000002; flag: true -> 1' in formatted
    assert '[ADDED] order_id=3, line_no=2' in formatted
    assert 'truncated to 25' in formatted

    # Null/duplicate keys in the single-snapshot query withhold counts and samples.
    def bad_key_execute_sql(_src, query, *, max_rows=100, readonly=False, timeout=10):
        if 'current_database()' in query:
            return {'rows': [['analytics', 'tester', 'dev_schema', ['pg_catalog', 'dev_schema']]]}
        if 'pg_attribute' in query:
            return {'rows': [
                ['dev_schema', 'orders_dev', 'order_id', 23, -1, 0],
                ['base_schema', 'orders_base', 'order_id', 23, -1, 0],
            ]}
        return {'rows': [[0, 0, 2, 0, 0, 0, 0, None, None, None]]}

    monkeypatch.setattr(dbt_impact, 'execute_sql', bad_key_execute_sql)
    with pytest.raises(DbtError, match='nulls or duplicates'):
        sample_materialization_changes(result, source, conn, 'order_id', Event(), timeout=5, limit=2)

    # Type mismatch on second composite key column is refused before data read.
    def mismatched_execute_sql(_src, query, *, max_rows=100, readonly=False, timeout=10):
        if 'current_database()' in query:
            return {'rows': [['analytics', 'tester', 'dev_schema', ['pg_catalog', 'dev_schema']]]}
        if 'pg_attribute' in query:
            return {'rows': [
                ['dev_schema', 'orders_dev', 'order_id', 23, -1, 0],
                ['dev_schema', 'orders_dev', 'line_no', 20, -1, 0],
                ['base_schema', 'orders_base', 'order_id', 23, -1, 0],
                ['base_schema', 'orders_base', 'line_no', 23, -1, 0],
            ]}
        raise AssertionError('Should not query data after key type mismatch')

    monkeypatch.setattr(dbt_impact, 'execute_sql', mismatched_execute_sql)
    with pytest.raises(DbtError, match='same named key'):
        compare_materializations(result, source, conn, 'order_id, line_no', Event(), timeout=5)
