"""A new model owns its source declarations even if the provider skips the YAML tool."""
from __future__ import annotations

import asyncio

import pytest
import yaml

from datapug.ai.dbt import DbtAIContext
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFile
from datapug.tui.session import Session
from tests.test_dbt_ai_yaml import invoke
from tests.test_dbt_exchange import project, put


def context(tmp_path, home, prompt='Create a new model named report', *, default='', review_files=None):
    session = Session(data_dir=tmp_path / 'workspace', dbt_root=home)
    if default:
        states = session.workspace['source_workspaces']
        key = session.source_key()
        session.save_workspace(source_workspaces={**states, key: {**states[key], 'dbt_sources_path': default}})
    return DbtAIContext(session, session.active_id, None, str(home), DbtFile('select * from unrelated.scratch', ''),
                        None, None, ask_user=None, save_guard=lambda: None, move_request=None, user_request=prompt,
                        read_file=lambda p, path: p.read(path, missing=True), review_files=review_files)


def proposal(ctx, sql):
    return ctx.read_proposal(f'```sql\n{sql}\n```')


def test_physical_inputs_and_model_share_one_review(tmp_path):
    home = project(tmp_path, model_path='transform')
    raw = put(home, 'transform/hr.yaml', '# keep\nsources: [{name: hr, schema: people, tables: '
              '[{name: employees, identifier: staff}]}]\n')
    default = 'transform/catalog/input.yml'
    ctx = context(tmp_path, home, default=default)
    sql = ("with staff as (select 'people.staff' as note from people.staff as s)\n"
           'select o.id from staff join sales.orders o on true, sales.lines l\n'
           'where exists (select 1 from people.teams t where t.id = o.id) -- from hidden.comment\n')
    receipt = asyncio.run(invoke(ctx, 'create_dbt_model', sql=sql))
    assert receipt['pending_apply'] and not receipt['saved']
    result = ctx.read_proposal('Ready for review.')
    drafts = {d.path: d for d in result.dbt_drafts}
    assert set(drafts) == {'transform/report.sql', 'transform/hr.yaml', default}
    assert drafts['transform/report.sql'].text == (sql.replace('from people.staff', "from {{ source('hr', 'employees') }}")
        .replace('sales.orders', "{{ source('sales', 'orders') }}").replace('sales.lines', "{{ source('sales', 'lines') }}")
        .replace('people.teams', "{{ source('hr', 'teams') }}"))
    assert yaml.safe_load(drafts[default].text)['sources'] == [{'name': 'sales', 'tables': [{'name': 'orders'}, {'name': 'lines'}]}]
    assert yaml.safe_load(drafts['transform/hr.yaml'].text)['sources'][0]['tables'] == [
        {'name': 'employees', 'identifier': 'staff'}, {'name': 'teams'}]
    assert result.dbt_document is None and ctx.validate_replacement(result) is None
    assert raw.read_text() == drafts['transform/hr.yaml'].before.text and not (home / default).exists()


@pytest.mark.parametrize('input_sql', ['events', "{{ ref('events') }}", "{{ source('landing', 'events') }}"])
def test_pasted_query_supplies_only_the_used_schema(tmp_path, input_sql):
    home = project(tmp_path)
    prompt = ('Create a new model named report from the sample:\n```sql\n'
              'select * from survey.events join optional.extra on true\n```')
    result = proposal(context(tmp_path, home, prompt), f'select * from {input_sql} e')
    model, sources = result.dbt_drafts
    assert model.text == "select * from {{ source('survey', 'events') }} e\n"
    assert yaml.safe_load(sources.text)['sources'] == [{'name': 'survey', 'tables': [{'name': 'events'}]}]


def test_logical_source_uses_companion_group_and_preserves_identifier(tmp_path):
    home = project(tmp_path)
    ctx = context(tmp_path, home)
    companion = 'sources: [{name: roster, schema: hr, tables: [{name: employee, identifier: staff}]}]\n'
    sql = "select * from {{ source('roster', 'employee') }} union all select * from {{ source('roster', 'teams') }}\n"
    result = ctx.read_proposal(f'```sql\n{sql}```\n```yaml\n{companion}```')
    model, sources = result.dbt_drafts
    assert model.text == sql and sources.path == 'models/report.yml' and not sources.before.revision
    assert yaml.safe_load(sources.text)['sources'] == [{'name': 'roster', 'schema': 'hr', 'tables': [
        {'name': 'employee', 'identifier': 'staff'}, {'name': 'teams'}]}]
    assert ctx.validate_replacement(result) is None


def test_ambiguous_unqualified_dynamic_and_function_inputs_are_not_registered(tmp_path):
    home = project(tmp_path)
    put(home, 'models/existing.sql', 'select 1')
    ctx = context(tmp_path, home, 'Create a new model named report.\n```sql\n'
                  'select * from a.events join b.events on true\n```')
    sql = ("with events as (select 1) select * from events, existing, unrelated, catalog.sales.orders, "
           "raw.make_rows(1), {{ source(var('schema'), 'staff') }}")
    model, = proposal(ctx, sql).dbt_drafts
    assert model.text == sql.replace(', existing,', ", {{ ref('existing') }},") + '\n'


def test_late_physical_binding_blocks_whole_model_review(tmp_path):
    home = project(tmp_path)
    pages = {}
    def reader(p, path):
        return pages[path] if path in pages else p.read(path, missing=True)
    ctx = context(tmp_path, home, review_files=lambda: (reader, pages.keys()))
    result = proposal(ctx, 'select * from sales.orders')
    assert ctx.validate_replacement(result) is None
    pages['models/other.yaml'] = DbtFile('sources: [{name: sales_2, schema: sales, tables: [{name: orders}]}]', '')
    assert ctx.validate_replacement(result) is not None
    assert not (home / 'models/report.sql').exists() and not (home / 'models/sources.yml').exists()


def test_ambiguous_source_group_never_yields_model_only_proposal(tmp_path):
    home = project(tmp_path)
    for name in ('first', 'second'):
        put(home, f'models/{name}.yml', f'sources: [{{name: {name}, schema: raw, tables: []}}]\n')
    with pytest.raises(DbtError, match='ambiguous'):
        proposal(context(tmp_path, home), 'select * from raw.events')


def test_existing_model_alias_is_not_declared_as_a_source(tmp_path):
    home = project(tmp_path, extra={'profile': 'unconfigured'})
    put(home, 'profiles.yml', 'another_project: {target: dev, outputs: {dev: {type: postgres}}}\n')
    put(home, 'models/curated.sql', "{{ config(alias='published_accounts') }}\nselect 1 as id")
    sql = 'select * from warehouse.published_accounts a join raw.contacts c on a.id = c.id'
    model, sources = proposal(context(tmp_path, home), sql).dbt_drafts
    assert model.text == sql.replace('raw.contacts', "{{ source('raw', 'contacts') }}") + '\n'
    assert yaml.safe_load(sources.text)['sources'] == [{'name': 'raw', 'tables': [{'name': 'contacts'}]}]


def test_same_named_model_uses_its_sample_source_not_itself(tmp_path):
    home = project(tmp_path)
    prompt = 'Create a new model named orders from this sample:\n```sql\nselect * from raw.orders\n```'
    model, sources = proposal(context(tmp_path, home, prompt), "select * from {{ ref('orders') }}").dbt_drafts
    assert model.path == 'models/orders.sql' and model.text == "select * from {{ source('raw', 'orders') }}\n"
    assert yaml.safe_load(sources.text)['sources'] == [{'name': 'raw', 'tables': [{'name': 'orders'}]}]


@pytest.mark.parametrize('relation', ["{{ source('invented', 'orders') }}", "{{ ref('orders') }}", 'orders'])
def test_invented_source_group_for_ambiguous_sample_needs_clarification(tmp_path, relation):
    home = project(tmp_path)
    prompt = 'Create a new model named report.\n```sql\nselect * from a.orders join b.orders on true\n```'
    with pytest.raises(DbtError, match='multiple schemas'):
        proposal(context(tmp_path, home, prompt), f'select * from {relation}')
