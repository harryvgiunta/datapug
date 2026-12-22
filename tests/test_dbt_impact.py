"""Local baseline metadata, target receipts and explicit keyed materialization reads."""
import asyncio
import json
from threading import Event
from uuid import uuid4

import pytest
import yaml
from textual.widgets import Button, Input, Static

from datapug_dbt import dbt_impact, dbt_run
from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_impact import (
    DataChange, DataDiffSample, RowDiffSample, compare_materializations, model_impact, sample_materialization_changes,
)
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_profiles import DbtTargetSettings, postgres_route
from datapug.engine import execute_sql, transaction_open
from datapug.sql import SchemaContext, relation_name
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_impact import DbtImpactScreen
from datapug.tui.editing import DraftTextArea
from datapug.tui.session import Session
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


@pytest.mark.postgres
def test_live_composite_key_sampling_uses_single_query_jsonb_diff_and_server_truncation(
    tmp_path, postgres_source, monkeypatch
):
    source = postgres_source
    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, PATH, "select 1 as order_id, 'a' as line_no")
    params = {k: source.postgres[k] for k in ('host', 'port', 'database', 'user', 'schema')}
    table = 'impact_sample_' + uuid4().hex[:12]
    base_schema = 'baseline_' + uuid4().hex[:12]
    settings = materializations(root, params, (table, table), base_schema=base_schema)
    result = inspect(root, settings=settings)
    assert not result.unavailable, result.unavailable
    dev_rel, base_rel = (relation_name(schema, table) for schema in (params['schema'], base_schema))
    created = []
    execute_sql(source, f'CREATE SCHEMA {relation_name(base_schema)}')
    try:
        ddl = '(order_id integer, line_no text, amount numeric, flag jsonb, note text, exact_120 text)'
        for target in (dev_rel, base_rel):
            execute_sql(source, f'CREATE TABLE {target} {ddl}')
            created.append(target)
        execute_sql(
            source,
            f"INSERT INTO {base_rel} VALUES "
            "(1, 'a', 10.00, 'true'::jsonb, 'match', repeat('z', 120)), "
            "(2, 'a', 100000000000000001, 'true'::jsonb, NULL, repeat('x', 120)), "
            "(2, repeat('k', 500), 1, '{}'::jsonb, 'before', repeat('e', 120)), "
            "(4, 'c', 6, 'false'::jsonb, 'removed', 'bye')",
        )
        execute_sql(
            source,
            f"INSERT INTO {dev_rel} VALUES "
            "(1, 'a', 10.0, 'true'::jsonb, 'match', repeat('z', 120)), "
            "(2, 'a', 100000000000000002, '1'::jsonb, E'line1\\n' || repeat('y', 5000), repeat('x', 120)), "
            "(2, repeat('k', 500), 1, '[1, 2]'::jsonb, 'after', repeat('f', 120)), "
            "(3, 'b', 5, 'null'::jsonb, 'added', 'ok')",
        )

        # Composite-key count comparison honors native JSONB numeric/type equality.
        counts = compare_materializations(result, source, source.con, 'order_id, line_no', Event(), timeout=5)
        assert counts == DataChange(added=1, removed=1, changed=2, unchanged=1)

        # Spy on real PostgreSQL execution to verify single-query snapshot and server-side truncation.
        real_execute = dbt_impact.execute_sql
        calls: list[tuple[str, bool, list]] = []

        def spy_execute(src, query, *args, readonly=False, **kwargs):
            out = real_execute(src, query, *args, readonly=readonly, **kwargs)
            calls.append((query, readonly, out['rows']))
            return out

        monkeypatch.setattr(dbt_impact, 'execute_sql', spy_execute)

        sample = sample_materialization_changes(
            result, source, source.con, 'order_id, line_no', Event(), timeout=5, limit=3
        )
        assert calls and all(readonly for _, readonly, _ in calls)
        data_calls = [(q, rows) for q, _, rows in calls if 'both_rows' in q]
        assert len(data_calls) == 1
        raw_rows = data_calls[0][1]
        assert raw_rows[0][:7] == [0, 0, 0, 1, 1, 2, 1]
        assert len(raw_rows) == 5  # 1 stats row + (limit + 1) sample rows to detect truncation

        # Confirm PostgreSQL truncated long values and long keys BEFORE transferring them to Python.
        first_raw_diffs = json.loads(raw_rows[1][9])
        note_diff = dict((c, (b, a)) for c, b, a in first_raw_diffs)['note']
        assert note_diff[0] == 'NULL' and len(note_diff[1]) == 121 and note_diff[1].startswith('line1\n')
        second_raw_key = json.loads(raw_rows[2][8])
        assert len(second_raw_key['line_no']) == 121

        assert sample == DataDiffSample(
            keys=('order_id', 'line_no'),
            counts=DataChange(added=1, removed=1, changed=2, unchanged=1),
            rows=(
                RowDiffSample(
                    'changed',
                    (('order_id', '2'), ('line_no', 'a')),
                    (
                        ('amount', '100000000000000001', '100000000000000002'),
                        ('flag', 'true', '1'),
                        ('note', 'NULL', 'line1 ' + 'y' * 113 + '…'),
                    ),
                ),
                RowDiffSample(
                    'changed',
                    (('order_id', '2'), ('line_no', 'k' * 119 + '…')),
                    (
                        ('exact_120', 'e' * 120, 'f' * 120),
                        ('flag', '{}', '[1, 2]'),
                        ('note', 'before', 'after'),
                    ),
                ),
                RowDiffSample('added', (('order_id', '3'), ('line_no', 'b')), ()),
            ),
            truncated=True,
        )

        # Exact boundary: when limit matches total differing rows, truncated is False and removed rows appear last.
        full_sample = sample_materialization_changes(
            result, source, source.con, 'order_id, line_no', Event(), timeout=5, limit=4
        )
        assert full_sample.truncated is False and len(full_sample.rows) == 4
        assert full_sample.rows[3] == RowDiffSample('removed', (('order_id', '4'), ('line_no', 'c')), ())
        assert not transaction_open(source)

        # Exercise the TUI impact modal against the same live PostgreSQL relations.
        monkeypatch.setattr(dbt_impact, 'execute_sql', real_execute)

        async def pilot_scenario():
            session = Session({source.id: source}, data_dir=tmp_path / 'live-workspace')
            app = DataPugApp(session)
            async with app.run_test(size=(120, 45)) as pilot:
                app.set_dbt_enabled(True)
                app.set_dbt_project_dir(str(root), target_settings=settings)
                app.open_dbt_file(str(root), PATH)
                await app.workers.wait_for_complete()
                await choose_action(app, pilot, 'dbt-impact')
                screen = app.screen
                assert isinstance(screen, DbtImpactScreen)
                screen.query_one('#impact-baseline', Input).value = 'state'
                await pilot.click('#impact-load')
                await screen.workers.wait_for_complete()
                await pilot.pause()
                assert screen.allowed is True
                screen.query_one('#impact-key', Input).value = 'order_id, line_no'
                await pilot.pause()
                assert not screen.query_one('#impact-sample', Button).disabled
                await pilot.click('#impact-sample')
                async with asyncio.timeout(5):
                    while screen.reading:
                        await pilot.pause(0.02)
                await pilot.pause()
                sample_view = screen.query_one('#impact-sample-view', DraftTextArea)
                assert sample_view.display is True
                text = sample_view.text
                assert '[CHANGED] order_id=2, line_no=a | amount: 100000000000000001 -> 100000000000000002; flag: true -> 1' in text
                assert '[ADDED] order_id=3, line_no=b' in text
                assert '[REMOVED] order_id=4, line_no=c' in text
                status_text = str(screen.query_one('#impact-status', Static).content)
                assert '1 added, 1 removed, 2 changed, 1 unchanged.' in status_text
                assert not app.session.history
                await pilot.click('#impact-read')
                async with asyncio.timeout(5):
                    while screen.reading:
                        await pilot.pause(0.02)
                await pilot.pause()
                assert sample_view.display is False
                assert '1 added, 1 removed, 2 changed, 1 unchanged.' in str(screen.query_one('#impact-status', Static).content)

        asyncio.run(pilot_scenario())
        assert not transaction_open(source)
    finally:
        for target in created:
            execute_sql(source, f'DROP TABLE {target}')
        execute_sql(source, f'DROP SCHEMA {relation_name(base_schema)}')


@pytest.mark.postgres
def test_live_sampling_schema_drift_caps_empty_and_key_guards(tmp_path, postgres_source, monkeypatch):
    source = postgres_source
    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, PATH, 'select 1 as id')
    params = {k: source.postgres[k] for k in ('host', 'port', 'database', 'user', 'schema')}
    table = 'impact_edge_' + uuid4().hex[:12]
    base_schema = 'baseline_' + uuid4().hex[:12]
    settings = materializations(root, params, (table, table), base_schema=base_schema)
    result = inspect(root, settings=settings)
    assert not result.unavailable, result.unavailable
    dev_rel, base_rel = (relation_name(schema, table) for schema in (params['schema'], base_schema))
    extra_cols = ', '.join(f'c{i:02d} integer' for i in range(1, 26))
    key_spec = "Order 'ID', payload"
    created = []
    execute_sql(source, f'CREATE SCHEMA {relation_name(base_schema)}')
    try:
        execute_sql(
            source,
            f'CREATE TABLE {base_rel} ("Order \'ID\'" integer, "payload" text, a_removed text, {extra_cols})',
        )
        created.append(base_rel)
        execute_sql(
            source,
            f'CREATE TABLE {dev_rel} ("Order \'ID\'" integer, "payload" text, a_added text, {extra_cols})',
        )
        created.append(dev_rel)

        base_vals = ', '.join(str(i) for i in range(1, 26))
        dev_vals = ', '.join(str(i + 100) for i in range(1, 26))
        execute_sql(source, f"INSERT INTO {base_rel} VALUES (1, 'row1', 'gone', {base_vals})")
        execute_sql(source, f"INSERT INTO {dev_rel} VALUES (1, 'row1', NULL, {dev_vals})")

        # Spy on PostgreSQL rows to prove server-side LIMIT 20 on differing columns and schema-drift handling.
        real_execute = dbt_impact.execute_sql
        raw_queries: list[tuple[str, list]] = []

        def spy_execute(src, query, *args, **kwargs):
            out = real_execute(src, query, *args, **kwargs)
            raw_queries.append((query, out['rows']))
            return out

        monkeypatch.setattr(dbt_impact, 'execute_sql', spy_execute)

        sample = sample_materialization_changes(result, source, source.con, key_spec, Event(), timeout=5)
        data_rows = [rows for q, rows in raw_queries if 'both_rows' in q][-1]
        raw_diffs = json.loads(data_rows[1][9])
        assert len(raw_diffs) == 20  # Capped on PostgreSQL despite 27 differing columns
        assert sample.counts == DataChange(added=0, removed=0, changed=1, unchanged=0)
        assert sample.truncated is False and len(sample.rows) == 1
        assert sample.rows[0].key_values == (("Order 'ID'", '1'), ('payload', 'row1'))
        expected_cols = (
            ('a_added', '<missing>', 'NULL'),
            ('a_removed', 'gone', '<missing>'),
            *((f'c{i:02d}', str(i), str(i + 100)) for i in range(1, 19)),
        )
        assert sample.rows[0].changed_columns == expected_cols

        # Row limit > 25 is clamped to _MAX_SAMPLE_ROWS (25) with truncated=True and changed rows prioritized.
        execute_sql(
            source,
            f"INSERT INTO {dev_rel} SELECT g, 'extra_' || g, 'v', {dev_vals} FROM generate_series(2, 31) AS g",
        )
        capped_sample = sample_materialization_changes(
            result, source, source.con, key_spec, Event(), timeout=5, limit=100
        )
        assert capped_sample.counts == DataChange(added=30, removed=0, changed=1, unchanged=0)
        assert len(capped_sample.rows) == 25 and capped_sample.truncated is True
        assert capped_sample.rows[0].status == 'changed'
        assert all(row.status == 'added' for row in capped_sample.rows[1:])
        assert 'Showing 25 of 31 differing row(s) (truncated to 25)' in DbtImpactScreen._format_sample(capped_sample)

        # Empty relations produce zero counts and no sample rows.
        execute_sql(source, f'TRUNCATE {dev_rel}, {base_rel}')
        assert sample_materialization_changes(result, source, source.con, key_spec, Event(), timeout=5) == DataDiffSample(
            ("Order 'ID'", 'payload'), DataChange(0, 0, 0, 0), (), False
        )

        # Identical relations produce unchanged counts and no sample rows.
        execute_sql(source, f'ALTER TABLE {base_rel} DROP COLUMN a_removed')
        execute_sql(source, f'ALTER TABLE {dev_rel} DROP COLUMN a_added')
        execute_sql(source, f"INSERT INTO {base_rel} VALUES (1, 'same', {base_vals})")
        execute_sql(source, f"INSERT INTO {dev_rel} VALUES (1, 'same', {base_vals})")
        assert sample_materialization_changes(result, source, source.con, key_spec, Event(), timeout=5) == DataDiffSample(
            ("Order 'ID'", 'payload'), DataChange(0, 0, 0, 1), (), False
        )

        # Partial NULL or duplicate composite keys in either relation withhold counts and samples.
        for target in (dev_rel, base_rel):
            for bad_values in (f'(2, NULL, {base_vals})', f"(1, 'same', {base_vals})"):
                execute_sql(source, f'INSERT INTO {target} VALUES {bad_values}')
                with pytest.raises(DbtError, match='nulls or duplicates'):
                    sample_materialization_changes(result, source, source.con, key_spec, Event(), timeout=5)
                execute_sql(source, f'TRUNCATE {target}')
                execute_sql(source, f"INSERT INTO {target} VALUES (1, 'same', {base_vals})")

        # Key type mismatch and collation mismatch are refused before reading data.
        raw_queries.clear()
        execute_sql(source, f'ALTER TABLE {dev_rel} ALTER COLUMN "Order \'ID\'" TYPE bigint')
        with pytest.raises(DbtError, match='same named key'):
            sample_materialization_changes(result, source, source.con, key_spec, Event(), timeout=5)
        assert not any('both_rows' in q for q, _ in raw_queries)

        raw_queries.clear()
        execute_sql(source, f'ALTER TABLE {dev_rel} ALTER COLUMN "Order \'ID\'" TYPE integer')
        execute_sql(source, f'ALTER TABLE {base_rel} ALTER COLUMN "payload" TYPE text COLLATE "C"')
        execute_sql(source, f'ALTER TABLE {dev_rel} ALTER COLUMN "payload" TYPE text COLLATE "POSIX"')
        with pytest.raises(DbtError, match='same named key'):
            sample_materialization_changes(result, source, source.con, key_spec, Event(), timeout=5)
        assert not any('both_rows' in q for q, _ in raw_queries)
        assert not transaction_open(source)
    finally:
        for target in created:
            execute_sql(source, f'DROP TABLE {target}')
        execute_sql(source, f'DROP SCHEMA {relation_name(base_schema)}')


def test_parse_comparison_keys_and_diff_row_payloads():
    from decimal import Decimal
    from datapug_dbt.dbt_impact import diff_row_payloads, parse_comparison_keys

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
    from datapug_dbt import dbt_impact
    from datapug_dbt.dbt_impact import DataDiffSample, sample_materialization_changes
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

    # Final publication guard rejects results when the deadline expires after SQL returns.
    clock = [0.0]

    def advancing_monotonic():
        return clock[0]

    def slow_post_execute_sql(_src, query, *, max_rows=100, readonly=False, timeout=10):
        if 'current_database()' in query:
            return {'rows': [['analytics', 'tester', 'dev_schema', ['pg_catalog', 'dev_schema']]]}
        if 'pg_attribute' in query:
            return {'rows': [
                ['dev_schema', 'orders_dev', 'order_id', 23, -1, 0],
                ['base_schema', 'orders_base', 'order_id', 23, -1, 0],
            ]}
        clock[0] = 99.0  # Simulate deadline expiring during/after the final read.
        if 'pg_catalog.jsonb_each' in query:
            return {'rows': [[0, 0, 0, 1, 0, 0, 0, None, None, None]]}
        return {'rows': [[0, 1, 0, 0, 0]]}

    monkeypatch.setattr(dbt_impact, 'monotonic', advancing_monotonic)
    monkeypatch.setattr(dbt_impact, 'execute_sql', slow_post_execute_sql)
    clock[0] = 0.0
    with pytest.raises(DbtError, match='timed out'):
        compare_materializations(result, source, conn, 'order_id', Event(), timeout=5)
    clock[0] = 0.0
    with pytest.raises(DbtError, match='timed out'):
        sample_materialization_changes(result, source, conn, 'order_id', Event(), timeout=5, limit=2)

    # Also cover deadline expiring specifically during final verify_comparison before publication.
    real_verify = dbt_impact.verify_comparison
    verify_calls = [0]

    def slow_final_verify(imp, src, c):
        real_verify(imp, src, c)
        verify_calls[0] += 1
        if verify_calls[0] == 2:
            clock[0] = 99.0

    def fast_execute_sql(_src, query, *, max_rows=100, readonly=False, timeout=10):
        if 'current_database()' in query:
            return {'rows': [['analytics', 'tester', 'dev_schema', ['pg_catalog', 'dev_schema']]]}
        if 'pg_attribute' in query:
            return {'rows': [
                ['dev_schema', 'orders_dev', 'order_id', 23, -1, 0],
                ['base_schema', 'orders_base', 'order_id', 23, -1, 0],
            ]}
        return {'rows': [[0, 0, 0, 1, 0, 0, 0, None, None, None]]}

    monkeypatch.setattr(dbt_impact, 'execute_sql', fast_execute_sql)
    monkeypatch.setattr(dbt_impact, 'verify_comparison', slow_final_verify)
    clock[0] = 0.0
    with pytest.raises(DbtError, match='timed out'):
        sample_materialization_changes(result, source, conn, 'order_id', Event(), timeout=5, limit=2)
