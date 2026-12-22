"""Offline edit contracts at every typing boundary of dbt relation completions."""
from __future__ import annotations

import pytest

from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug.sql import SchemaContext
from datapug_dbt.tui.dbt_completion import complete_dbt_sql
from datapug_dbt.tui.dbt_model_completion import complete_dbt
from tests.test_dbt_exchange import project, put

pytestmark = pytest.mark.intellisense


@pytest.fixture(scope="module")
def catalog(tmp_path_factory):
    home = project(tmp_path_factory.mktemp("completion-project"))
    put(home, "models/schema.yml", """sources:
- name: raw_sales
  tables: [{name: sales_attainment}, {name: attain}, {name: attainment_plan}, {name: a_salesattainment}]
- name: other
  tables: [{name: secret_attainment}]
""")
    for name in ("sales_attainment", "attain", "attainment_plan", "a_salesattainment"):
        put(home, f"models/{name}.sql", "select 1 as id")
    put(home, "macros/sales.sql", "{% macro sales_attainment_ratio() %}1{% endmacro %}")
    return DbtIndex(DbtFiles(home), {}, include_artifact=False)


def offer(catalog, marked, *, manual=False):
    head, tail = marked.split("^")
    return complete_dbt(catalog, head + tail, len(head), manual)


def accept(catalog, marked, label):
    result = offer(catalog, marked)
    assert result is not None and label in [item.label for item in result.items]
    item = next(item for item in result.items if item.label == label)
    start = result.context.start if item.start is None else item.start
    end = result.context.end if item.end is None else item.end
    text = marked.replace("^", "")
    edited = text[:start] + item.insert + text[end:]
    caret = start + len(item.insert) - item.cursor_back
    return edited[:caret] + "^" + edited[caret:]


@pytest.mark.parametrize("call", ["ref('", "source('raw_sales', '"])
def test_substrings_rank_after_exact_and_prefix_before_interior(catalog, call):
    offers = offer(catalog, "select * from {{ " + call + "aTtAiN^")
    assert [s.label for s in offers.items] == ["attain", "attainment_plan", "sales_attainment", "a_salesattainment"]


def test_macro_names_allow_an_interior_search(catalog):
    offers = offer(catalog, "select {{ tainm^")
    assert "sales_attainment_ratio" in [s.label for s in offers.items]
    assert accept(catalog, "select {{ tainm^", "sales_attainment_ratio") == "select {{ sales_attainment_ratio(^)"


@pytest.mark.parametrize("tail,ending", [
    ("^", " }} AS sa^"), ("^'", " }} AS sa^"), ("^')", " }} AS sa^"),
    ("^') }", " }} AS sa^"), ("^') }}", " }} AS sa^"), ("^') -}}", " -}} AS sa^"),
    ("^') }} AS", " }} AS sa^"), ("^') }} AS \"Authored Alias\"", ' }} AS "Authored Alias"^'),
    ("^') }} /* keep */ s", " }} /* keep */ s^"), ("^') }}WHERE true", " }} AS sa^ WHERE true"),
    ("^\r\nWHERE active = 'yes'", " }} AS sa^\r\nWHERE active = 'yes'"),
    ("^; -- keep", " }} AS sa^; -- keep"),
    ("^--keep-notes\r\nWHERE true", " }} AS sa^--keep-notes\r\nWHERE true"),
    ("^-}", "-}} AS sa^"),
    ("^') }} AS a(\"Quota ID\", note) ON true", ' }} AS a("Quota ID", note)^ ON true'),
])
def test_source_table_finishes_only_its_own_relation(catalog, tail, ending):
    before = "select * from {{ source('raw_sales', 'sales_at"
    assert accept(catalog, before + tail, "sales_attainment") == (
        "select * from {{ source('raw_sales', 'sales_attainment')" + ending)


def test_source_group_accept_enters_next_argument_then_finishes_table(catalog):
    group = accept(catalog, "select * from {{ source('sale^)", "raw_sales")
    assert group == "select * from {{ source('raw_sales', ^)"
    assert accept(catalog, group.replace("^", "attain^"), "sales_attainment") == (
        "select * from {{ source('raw_sales', 'sales_attainment') }} AS sa^")


@pytest.mark.parametrize(('suffix', 'finished'), [
    ("', \"^obsolete\") }}", "', \"sales_attainment\") }} AS sa^"),
    ("'  ,   ^) }}", "'  ,   'sales_attainment') }} AS sa^"),
])
def test_group_accept_reuses_existing_table_slot(catalog, suffix, finished):
    head = "SELECT * FROM {{ source('"
    group = accept(catalog, head + 'sale^' + suffix.replace('^', ''), 'raw_sales')
    assert group == head + 'raw_sales' + suffix
    assert accept(catalog, group.replace('^', 'attain^'), 'sales_attainment') == head + 'raw_sales' + finished


@pytest.mark.parametrize('call', ["ref(attain^", "ref('attain^", "source(raw_sales, attain^"])
def test_adjacent_line_comment_is_not_an_identifier_tail(catalog, call):
    marked = accept(catalog, 'SELECT * FROM {{ ' + call + '--retain', 'sales_attainment')
    assert marked.endswith("'sales_attainment') }} AS sa^--retain")


@pytest.mark.parametrize('expression', ["wrapper(ref('attain^'))", "ref('attain^')()", "ref('attain^') if enabled else none"])
def test_incomplete_compound_expression_only_replaces_inner_argument(catalog, expression):
    marked = 'SELECT * FROM {{ ' + expression
    assert accept(catalog, marked, 'sales_attainment') == marked.replace("attain^'", "sales_attainment'^")


@pytest.mark.parametrize('tail', [' {% if enabled %} AS sa {% else %} AS "other" {% endif %}',
                                  ' AS {% if enabled %} sa {% else %} "other" {% endif %}'])
def test_conditional_alias_is_not_duplicated(catalog, tail):
    assert accept(catalog, "SELECT * FROM {{ ref('attain^') }}" + tail, 'sales_attainment') == (
        "SELECT * FROM {{ ref('sales_attainment') }}^" + tail)


@pytest.mark.parametrize("call", ["ref('sales_attainment')", "source('raw_sales', 'sales_attainment')"])
@pytest.mark.parametrize("tail", ["^", " ^", " }^", " ^}}"])
def test_can_finish_a_literal_call_after_typing_its_parenthesis(catalog, call, tail):
    assert accept(catalog, "select * from {{ " + call + tail, "sales_attainment") == (
        "select * from {{ " + call + " }} AS sa^")


@pytest.mark.parametrize("marked", [
    "SELECT * FROM {{ ref(var('dynamic'))^", "SELECT * FROM {{ custom.ref('sales_attainment')^",
    "SELECT * FROM {{ ref('absent')^", "SELECT {{ wrapper(source('raw_sales','sales_attainment'))^",
    "SELECT * FROM {{ ref('sales_attainment')^ | upper }}", "SELECT '{{ ref(\"sales_attainment\")^'",
    "-- {{ source('raw_sales', 'sales_attainment')^", "{% raw %}{{ ref('sales_attainment')^ {% endraw %}",
])
def test_closing_suggestion_never_claims_an_unrelated_expression(catalog, marked):
    result = offer(catalog, marked, manual=True)
    assert result is None or not any(item.label == "sales_attainment" for item in result.items)


@pytest.mark.parametrize("join,want_on", [("JOIN", True), ("LEFT OUTER JOIN", True),
                                         ("CROSS JOIN", False), ("NATURAL JOIN", False)])
def test_accepted_source_returns_to_legal_native_continuations(catalog, join, want_on):
    head = "select * from unknown_relation sa " + join + " "
    tail = "\r\nwhere true"
    marked = accept(catalog, head + "{{ source(raw_sales, \"attain^\") }" + tail, "sales_attainment")
    expected = head + "{{ source('raw_sales', \"sales_attainment\") }} AS sa2"
    assert marked == expected + "^" + tail
    result = complete_dbt_sql(catalog, expected + tail, len(expected), SchemaContext(), dialect="postgres", manual=False)
    assert result is not None
    assert ("ON" in [item.label for item in result.items]) == want_on
    assert not any(item.kind == "join" for item in result.items)  # No columns establish a condition here.


def test_incremental_branch_keeps_plain_on_without_inventing_keys(catalog):
    head = "{% set mode = 'daily' %}\nSELECT * FROM {{ ref('sales_attainment') }} x LEFT JOIN "
    tail = "\n{% if is_incremental() %} WHERE true {% endif %}"
    marked = accept(catalog, head + "{{ source('raw_sales', 'attain^" + tail, "sales_attainment")
    before, after = marked.split('^')
    assert before.endswith("{{ source('raw_sales', 'sales_attainment') }} AS sa") and after == tail
    result = complete_dbt_sql(catalog, before + after, len(before), SchemaContext(), dialect='postgres', manual=False)
    assert result is not None and [item.label for item in result.items] == ['ON', 'USING']
    on = result.items[0]
    edited = (before + after)[:on.start] + on.insert + (before + after)[on.end:]
    assert edited.removesuffix(tail).rstrip() == before + ' ON' and edited.endswith(tail)
