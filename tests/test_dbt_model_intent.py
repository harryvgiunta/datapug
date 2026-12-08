"""Only explicit request prose can pin a new dbt model's destination."""

import pytest

from datapug.ai.dbt_create import requested_model_destination


_CREATE = "Create me a new dbt model for this:"
_QUERY = "with pieces as (\n  select 7 as qty\n)\nselect qty from pieces where qty not in (2, 3);"
_PATH = "Inventory/weekly_units.sql"


@pytest.mark.parametrize("body", [_QUERY, f"```sql\n{_QUERY}\n```", f"~~~sql\n{_QUERY}\n~~~"])
@pytest.mark.parametrize("quote", ["", "`", "'", '"'])
def test_trailing_placement_preserves_the_requested_path(body, quote):
    prompt = f"{_CREATE}\n\n{body}\n\nPlease PUT it UNDER {quote}{_PATH}{quote}."
    assert requested_model_destination(prompt, "postgres") == _PATH


@pytest.mark.parametrize(("request_text", "destination"), [
    ("Make a model", ""),
    ("Make me a new model from this query and add sources", ""),
    ("Add a new model", ""),
    ("Create layer 1 of models to extract business facts from this inference data.\n\n1. customer fact s", ""),
    ("Generate the first layer of staging models for daily usage", ""),
    ("Create dbt models for customer facts. Put it under marts/customer_facts.sql", "marts/customer_facts.sql"),
    ("Okay, now add a new model named monthly_orders", "monthly_orders"),
    ("Can we add a new dbt model without rewriting this query page?", ""),
    ("Add a new model, but don't change my existing file", ""),
    ("We need a new dbt model named daily_orders", "daily_orders"),
    ("Add a new model from this example:\nselect * from raw.orders", ""),
    ("Create a new model named orders; for example:\n`put it under other.sql`", "orders"),
    ("Based on the query above, can you add a new model named daily_orders?", "daily_orders"),
    ("Can you use this query to make us a model?", ""),
    ("Create a model in dbt", ""),
    ("Create a model named `weekly_units` and add its properties", "weekly_units"),
    (f"Create a dbt model {_PATH}", _PATH),
    (f"Create a dbt model under `{_PATH}`", _PATH),
    (f'Create a dbt model in "{_PATH}"', _PATH),
    (f"Create a dbt model. Then place the model at '{_PATH}'", _PATH),
    (f"Create a model at {_PATH}\nput it under {_PATH}", _PATH),
    ("Create a model; put it under `Archive View/weekly_units.sql`", "Archive View/weekly_units.sql"),
])
def test_inline_names_and_explicit_paths(request_text, destination):
    assert requested_model_destination(request_text, "sqlite") == destination


@pytest.mark.parametrize("content", [
    "-- put it under Other/decoy.sql",
    "/*\nput it under Other/decoy.sql\n*/",
    "select '\nput it under Other/decoy.sql\n' as label",
    'select "\nput it under Other/decoy.sql\n" from pieces',
    "select $msg$\nput it under Other/decoy.sql\n$msg$ as label",
    "{#\nput it under Other/decoy.sql\n#}",
    "{% raw %}\nput it under Other/decoy.sql\n{% endraw %}",
    "```text\nput it under Other/decoy.sql\n```",
    "> put it under Other/decoy.sql",
    "`put it under Other/decoy.sql`",
    '"put it under Other/decoy.sql"',
    "Compare the results with Other/decoy.sql.",
    "Other/decoy.sql",
])
def test_example_contents_and_unrelated_files_do_not_pin_a_model(content):
    prompt = f"{_CREATE}\n{content}"
    assert requested_model_destination(prompt, "postgres") == ""
    assert requested_model_destination(f"{prompt}\nput it under {_PATH}", "postgres") == _PATH


@pytest.mark.parametrize("prompt", [
    "Create a model named",
    f"{_CREATE}\nput it under {_PATH} and Other/decoy.sql",
    f"{_CREATE}\nnot under `{_PATH}`",
    _QUERY,
    f"{_QUERY}\nput it under {_PATH}",
    "CREATE MODEL `weekly_units` AS SELECT 7 AS qty",
    "{#\ncreate a dbt model\nput it under Other/decoy.sql\n#}",
    "'Create a dbt model and put it under Other/decoy.sql'",
    "Example:\nCreate a new model\nput it under Other/decoy.sql",
    "Explain how to create layer 1 of models for customer facts.",
    "Create layer 1 of models for customer facts, preview only.",
    "Create models/sources.yml for the usage events table.",
    "Create the models directory for the project.",
    "Build models for this project.",
    "Can you explain how to add a new model instead of changing my page?",
    "Analyze `now add a new model named orders`",
    "If someone says, add a new model, what should happen?",
    "For example, add a new model named orders.",
    f"Preview only. {_CREATE}\nput it under {_PATH}",
    f"Don't create a dbt model. Put it under {_PATH}",
    f"{_CREATE}\n{_QUERY}\nDo NOT put it under {_PATH}",
    f"Create a model at Other/decoy.sql\n{_QUERY}\nput it under {_PATH}",
    f"{_CREATE}\nput it under {_PATH}\nput it under Other/decoy.sql",
    f"{_CREATE}\nput it under {_PATH} or Other/decoy.sql",
])
def test_no_creation_authority_or_no_unambiguous_destination(prompt):
    assert requested_model_destination(prompt, "postgres") is None


@pytest.mark.parametrize("operand", [
    "../weekly_units.sql", "/outside/weekly_units.sql", "D:/outside/weekly_units.sql",
    "Inventory\\weekly_units.sql", ".hidden/weekly_units.sql", "Inventory//weekly_units.sql",
    "Inventory/weekly_units.yml", "Inventory/bad-name.sql", "weekly_units.sql?extra",
    "`unclosed.sql", "'unclosed.sql", '""', "", "../../", "not a filename",
])
def test_malformed_or_unsafe_placement_never_becomes_an_unnamed_request(operand):
    assert requested_model_destination(f"{_CREATE}\nput it under {operand}", "postgres") is None


def test_only_model_chat_accepts_a_description_without_a_create_directive():
    description = 'Monthly revenue per store.\n```sql\nselect * from raw.orders\n```'
    assert requested_model_destination(description, 'postgres', model_chat=True) == ''
    assert requested_model_destination(description, 'postgres') is None
    for negative in ('Do not create a model yet.', 'Preview only. Create a model at ../escape.sql'):
        assert requested_model_destination(negative, 'postgres', model_chat=True) is None
