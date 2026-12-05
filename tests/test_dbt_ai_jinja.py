"""Generated dbt SQL is parsed offline before any part of a proposal is published."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json

import pytest
from textual.widgets import Button

from datapug.ai.context import AIProposal
from datapug.ai.dbt import DbtAIContext
from datapug.ai.dbt_validation import DbtJinjaError, validate_dbt_sql
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles
from tests.test_ai_client import completed, stream_response
from tests.test_dbt_ai_create import creation_context
from tests.test_dbt_ai_yaml import invoke, project_app, provider, scratch, send
from tests.test_dbt_exchange import project, put


@pytest.mark.parametrize(('dialect', 'sql', 'call'), [
    ('postgres', '''select ' {{var("varname")}} ' ''', 'var'),
    ('postgres', '''select * from "{{ref("orders", version=2)}}"''', 'ref'),
    ('postgres', "select * from E'{{- source('raw', 'orders') -}}'", 'source'),
    ('duckdb', "select $literal$ {{ var('name', 'fallback') }} $literal$", 'var'),
    ('sqlite', "select * from [ {{ ref('orders') }} ]", 'ref'),
    ('sqlite', "select * from `{{ source('raw', 'orders') }}`", 'source'),
])
def test_standalone_wrappers_are_not_proposed(dialect, sql, call):
    with pytest.raises(DbtJinjaError) as failure:
        validate_dbt_sql('-- comment\r\n' + sql, dialect)
    assert f'{call}()' in str(failure.value) and 'line 2' in str(failure.value)
    if call == 'var':
        assert 'escape_single_quotes' in str(failure.value)


@pytest.mark.parametrize('sql', [
    '''select {{ var("max_rows", 100) | int }} from {{ ref('orders') }}''',
    '''select 'prefix {{ var("name") }} suffix', '{{ var("name") | upper }}' ''',
    '''select '{{ dbt.escape_single_quotes(var("name") | string) }}' ''',
    '''select "prefix_{{ var('column') }}", '{{ var("name") ~ ":" }}' ''',
    '''-- '{{ ref("example") }}'\n/* "{{ var('example') }}" */ select 1''',
    '''{# '{{ ref("bad") }}' #} select '{% raw %} {{ var("unfinished") {% endraw %}' ''',
    '''{% set ns = namespace(found=false) %}{% if flag %}{% do ns.items.append(1) %}{% endif %}
select * from {{ ref(model_name, version=var('version')) }}''',
    '''{% macro example(arg: list[string]) %}{{ arg | unusual_filter }}{% endmacro %}
select * from {{ project.macro_that_must_never_run() }}''',
])
def test_authored_jinja_and_sql_interpolation_are_not_rewritten(sql):
    assert validate_dbt_sql(sql, 'postgres') is None


@pytest.mark.parametrize('sql', [
    "select {{ ref('SECRET_DO_NOT_ECHO' }}", "select {{ var('SECRET_DO_NOT_ECHO') ",
    "{% if flag %} select 1", "{% SECRET_DO_NOT_ECHO %} select 1", "{# unfinished",
    "{% raw %}select {{ var('not_evaluated') }}",
])
def test_syntax_diagnostics_include_location_but_no_provider_tokens(sql):
    with pytest.raises(DbtJinjaError) as failure:
        validate_dbt_sql(sql, 'postgres')
    assert 'line' in str(failure.value) and 'SECRET_DO_NOT_ECHO' not in str(failure.value)


def test_query_fallback_and_explicit_bundles_cannot_publish_invalid_files(tmp_path):
    home = project(tmp_path)
    ctx = scratch(tmp_path, home)
    assert ctx.model_target_label == 'none'
    bad = "select ' {{var(\"varname\")}} '"
    fence = f'```sql\n{bad}\n```'
    for answer in (fence, fence + '\n```json\n{"kind":"document"}\n```',
                   fence + '\n```json\n{"kind":"dbt","edit_model":true}\n```',
                   '```sql\nselect 1\n```\n' + fence + '\n```json\n{"kind":"queries","titles":["One","Two"]}\n```'):
        with pytest.raises(DbtJinjaError, match='surrounding SQL quotes'):
            ctx.read_proposal(answer)
    for draft_only in (False, True):
        assert ctx.validate_replacement(AIProposal(bad), draft_only=draft_only)
        assert ctx.validate_replacement(AIProposal('diff', dbt_document=bad), draft_only=draft_only)
    native = "select '{{' as literal -- {% also opaque"
    result = ctx.read_proposal(f'```sql\n{native}\n```')
    assert result is not None and result.kind == 'document' and result.body == native


def test_new_model_and_staged_yaml_fail_together_then_accept_corrected_tool_retry(tmp_path):
    home = project(tmp_path)
    ctx = creation_context(tmp_path, home, 'Create a new model named orders and add its source')
    assert ctx.model_target_label == 'orders'
    assert creation_context(tmp_path, home, 'Create a new model').model_target_label == 'new model (name pending)'
    assert asyncio.run(invoke(ctx, 'stage_dbt_source', schema='raw', table='orders'))['pending_apply']
    bad = "select * from '{{ source('raw', 'orders') }}'"
    with pytest.raises(DbtJinjaError):
        ctx.read_proposal(f'```sql\n{bad}\n```')
    failed = asyncio.run(invoke(ctx, 'create_dbt_model', destination='orders', sql=bad))
    assert 'error' in failed and not failed['saved']
    with pytest.raises(DbtError):
        ctx.read_proposal('Ready.')
    sql = "select * from {{ source('raw', 'orders') }}"
    assert asyncio.run(invoke(ctx, 'create_dbt_model', destination='orders', sql=sql))['pending_apply']
    assert ctx.model_target_label == 'models/orders.sql'
    proposal = ctx.read_proposal('Ready.')
    assert proposal is not None and len(proposal.dbt_drafts) == 2
    assert not list((home / 'models').iterdir())


def test_invalid_singular_test_blocks_the_entire_model_edit(tmp_path):
    home = project(tmp_path)
    path = 'models/orders.sql'
    model_file = put(home, path, 'select 1 as id\n')
    files = DbtFiles(home)
    model = files.model(path)
    assert model is not None
    session = scratch(tmp_path, home).session
    ctx = DbtAIContext(session, session.active_id, path, files, files.read(path), model, None,
                       ask_user=None, save_guard=lambda: None, move_request=None,
                       read_file=lambda p, name: p.read(name, missing=True))
    assert ctx.model_target_label == path
    fields = {'kind': 'dbt', 'edit_model': True, 'tests': ['orders_required']}
    sql = "select * from {{ ref('orders') }} where id is null"
    response = '```sql\nselect 2 as id\n```\n```sql\n' + sql + '\n```\n```json\n' + json.dumps(fields) + '\n```'
    invalid = sql.replace("{{ ref('orders') }}", "'{{ ref('orders') }}'")
    with pytest.raises(DbtJinjaError):
        ctx.read_proposal(response.replace(sql, invalid))
    proposal = ctx.read_proposal(response)
    assert proposal is not None and len(proposal.dbt_drafts) == 2
    test = next(d for d in proposal.dbt_drafts if d.path.startswith('tests/'))
    assert ctx.validate_replacement(replace(proposal, dbt_drafts=(replace(test, text=invalid),)))
    assert model_file.read_text() == 'select 1 as id\n' and not (home / test.path).exists()


def test_scratch_isolates_whole_call_from_opaque_markers():
    sql = "select '{# this is plain text', ' {{ var(\"name\") }} '"
    with pytest.raises(DbtJinjaError, match='surrounding SQL quotes'):
        validate_dbt_sql(sql, 'postgres', dbt_file=False)
    malformed = "select '-- {{', ' {{ var(\"name\") } '"
    with pytest.raises(DbtJinjaError, match='Invalid dbt Jinja'):
        validate_dbt_sql(malformed, 'postgres', dbt_file=False)
    interpolated = "select '{# just text', '{{ var(\"name\") | upper }} suffix'"
    assert validate_dbt_sql(interpolated, 'postgres', dbt_file=False) is None


@pytest.mark.parametrize('automatic', [False, True])
def test_rejected_dbt_answer_is_never_applicable(tmp_path, monkeypatch, automatic):
    home = project(tmp_path)
    original = 'select 1 as id\n'
    path = 'models/orders.sql'
    model = put(home, path, original)
    bad = "```sql\nselect * from '{{ ref(\"other\") }}'\n```"

    def respond(messages, tools):
        assert 'escape_single_quotes' in messages[0]['content']
        return stream_response(completed(bad))

    provider(monkeypatch, respond)

    async def scenario():
        app = project_app(tmp_path, home)
        app.session.update_settings(ai_auto_accept=automatic)
        async with app.run_test(size=(150, 58)) as pilot:
            app.open_dbt_file(str(home), path)
            await send(app, pilot, 'Edit this model to read the other model')
            chat = app.ai_panel.chat
            assert chat.status == 'error' and 'surrounding SQL quotes' in chat.status_text
            assert chat.proposal is None and app.query_one('#ai-apply', Button).disabled
            assert model.read_bytes() == original.encode() and app.editor.text == original
            assert not app.session.history

    asyncio.run(scenario())


@pytest.mark.parametrize('extra', [
    '  ```sql\nselect \'{{ ref("bad") }}\'\n  ```',
    '~~~sql\nselect {{ var(\n~~~',
    '```python\nprint(1)\n```',
])
def test_unrecognized_companion_cannot_publish_the_rest_of_a_dbt_bundle(tmp_path, extra):
    home = project(tmp_path)
    ctx = scratch(tmp_path, home)
    assert asyncio.run(invoke(ctx, 'stage_dbt_source', schema='raw', table='orders'))['pending_apply']
    answer = "```sql\nselect * from {{ source('raw', 'orders') }}\n```\n" + extra
    with pytest.raises(DbtError, match='fence'):
        ctx.read_proposal(answer)
    assert not list((home / 'models').iterdir())


def test_scratch_call_exceeding_tag_scan_limit_cannot_be_proposed():
    sql = "select '{{ var(" + '(' * 130 + '1' + ')' * 130 + ") }}'"
    with pytest.raises(DbtJinjaError, match='too complex'):
        validate_dbt_sql(sql, 'postgres', dbt_file=False)
