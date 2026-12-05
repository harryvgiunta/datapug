"""A folder generation request may produce one complete, reviewable dbt artifact."""
import asyncio
import json

import httpx
import pytest

from datapug.ai import client
from datapug.ai.dbt_artifact import ArtifactAttachment, generate_dbt_artifact
from datapug.dbt_preferences import DbtPreferences
from tests.test_ai_client import CONFIG, completed, delta, event, stream_response


PROMPT = "Use the orders model."


def provider(monkeypatch, response, prompt=PROMPT):
    def answer(request):
        payload = json.loads(request.content)
        assert "tools" not in payload
        assert json.loads(payload["messages"][-1]["content"]) == {
            "path": "custom/orders.sql", "dialect": "postgres", "prompt": prompt,
        }
        return stream_response(response)

    monkeypatch.setattr(client, "create_client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(answer)))


def generate(kind, prompt=PROMPT, **kwargs):
    return asyncio.run(generate_dbt_artifact(CONFIG, kind, "custom/orders.sql", prompt, "postgres", **kwargs))


@pytest.mark.parametrize("kind,sql", [
    ("model", "select * from {{ ref('orders') }}"),
    ("test", "select id from {{ ref('orders') }} where id is null"),
    ("macro", "{% macro orders(value) %}\n  coalesce({{ value }}, 0)\n{% endmacro %}"),
])
def test_receives_complete_file_without_tools(monkeypatch, kind, sql):
    provider(monkeypatch, completed(f"```sql\n{sql}\n```"))
    assert generate(kind) == sql + "\n"


@pytest.mark.parametrize("inline", [False, True])
def test_generated_model_respects_workspace_config(monkeypatch, inline):
    header = "{{ config(materialized='table') }}\n"
    sql = "select * from {{ ref('orders') }}\n"
    provider(monkeypatch, completed(f"```sql\n{header}{sql}```"))
    assert generate("model", preferences=DbtPreferences(config_header=inline)) == (header if inline else "") + sql


def test_authored_header_survives_in_fenced_prompt(monkeypatch):
    code = "{{ config(materialized='incremental') }}\nselect * from {{ ref('orders') }}\n"
    prompt = f"Use this query in the new model:\n```sql\n{code}```"
    provider(monkeypatch, completed(f"```sql\n{code}```"), prompt)
    assert generate("model", prompt) == code


@pytest.mark.parametrize("kind,answer", [
    ("model", "```sql\nselect 1\n```\n```yaml\nversion: 2\n```"),
    ("test", "```sql\n{% test broken(model) %}select 1{% endtest %}\n```"),
    ("macro", "```sql\n{# {% macro ghost() %}{% endmacro %} #}\nselect 1\n```"),
    ("model", "```sql\nselect * from {{ ref('not_closed')\n```"),
])
def test_does_not_offer_wrong_artifact_or_incomplete_jinja(monkeypatch, kind, answer):
    provider(monkeypatch, completed(answer))
    with pytest.raises(client.AIError):
        generate(kind)


def test_interrupted_stream_offers_no_partial_file(monkeypatch):
    provider(monkeypatch, event(delta("```sql\nselect 1\n```")))
    with pytest.raises(client.AIError, match="interrupted"):
        generate("model")


def test_sends_only_selected_resource_metadata_and_never_revision_inputs(monkeypatch):
    selected = ArtifactAttachment('model.finance.orders.v2', "ref('finance', 'orders', version=2)",
                                  (('id', 'integer'),), ('local-guard-only',))
    answer = 'select id from {{ ' + selected.call + ' }} where id is null'

    def respond(request):
        payload = json.loads(request.content)
        assert 'tools' not in payload and 'local-guard-only' not in request.content.decode()
        context = json.loads(payload['messages'][-1]['content'])
        assert context['selected_resource'] == {'unique_id': selected.unique_id, 'call': selected.call,
                                                'known_columns': [{'name': 'id', 'type': 'integer'}]}
        return stream_response(completed(f'```sql\n{answer}\n```'))

    monkeypatch.setattr(client, 'create_client', lambda _: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    assert generate('test', attachment=selected).strip() == answer
