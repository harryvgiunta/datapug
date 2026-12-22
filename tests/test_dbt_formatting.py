"""Formatting edits are always expressed in the authored dbt document's coordinates."""
from __future__ import annotations

from dataclasses import replace

import pytest

from datapug.formatting import DEFAULT_FORMATTING
from datapug_dbt.tui.dbt_layout import DbtFormatError, dbt_layout_edits
from datapug.tui.sql_layout import format_sql


PROFILE = replace(DEFAULT_FORMATTING, keyword_case="upper", predicate_break="preserve")


def formatted(sql, dialect="postgres", profile=PROFILE, start=0, end=None):
    limit = len(sql) if end is None else end
    parts = []
    pos = 0
    for edit in dbt_layout_edits(sql, dialect, start, limit, profile):
        assert pos <= edit.start <= edit.end <= limit and start <= edit.start
        parts.extend((sql[pos:edit.start], edit.replacement))
        pos = edit.end
    return "".join((*parts, sql[pos:]))


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite"])
def test_authored_predicate_uses_native_profile_around_dbt_tags(dialect):
    header = "{{ config( materialized='table' ) }}\r\n{# keep  THIS  note #}\r\n"
    ref = "{{ ref('P\N{LATIN SMALL LETTER E WITH ACUTE}ople', version=2) }}"
    source = "{{ source( 'hr', 'pay' ) }}"
    var = "{{ var('min}}wage', 10) }}"
    sql = (header + f"select p.emp from {ref} as p join {source} as s on p.emp=s.emp "
           f"where emp = 123 and      this = 'that' and s.wage > {var}")
    result = formatted(sql, dialect)
    assert result.startswith(header + "SELECT p.emp\r\nFROM ")
    assert f"{ref} AS p" in result and f"{source} AS s" in result
    assert "\r\nWHERE emp = 123 AND this = 'that' AND s.wage > " + var in result
    assert formatted(result, dialect) == result
    legacy = replace(PROFILE, normalize_spacing=False)
    assert "AND      this" in formatted(sql, dialect, legacy)


def test_case_branches_preserve_jinja_and_model_aliases():
    var = "{{ var('kind', 'when  else') }}"
    ref = "{{ ref('events') }}"
    sql = f"select case when e.kind = {var} then 'OK' else 'CHECK' end as grade from {ref} as e"
    expected = (f"SELECT\n    CASE\n        WHEN e.kind = {var} THEN 'OK'\n"
                f"        ELSE 'CHECK'\n    END AS grade\nFROM {ref} AS e")
    assert formatted(sql) == expected
    assert formatted(expected) == expected


def test_case_with_conditional_arms_formats_the_query_on_both_sides():
    opening = "{% if var('include_old', none) %}"
    date = '{{ var("cutoff") }}::date'
    ref = "{{ ref('events') }}"
    sql = (f"select case\n        {opening}\nwhen e.day < {date}\nthen 'a  b'\n"
           '        {% endif %}\nwhen e.done then \'done\' end as "Status %" '
           f"from {ref} as e left join flags f on e.id=f.id -- keep  spacing")
    expected = (f"SELECT\n    CASE\n        {opening}\n        WHEN e.day < {date} THEN 'a  b'\n"
                '        {% endif %}\n        WHEN e.done THEN \'done\'\n    END AS "Status %"\n'
                f"FROM {ref} AS e\nLEFT JOIN flags f\n    ON e.id=f.id -- keep  spacing")
    assert formatted(sql) == expected
    assert formatted(expected) == expected


def test_partial_selection_keeps_crlf_unicode_and_uses_full_query_context():
    model = "select '\N{SNOWMAN}' from {{ ref('x') }}\r\nwhere emp=123 and\t     this='that'"
    start = model.index("emp=")
    profile = replace(PROFILE, operator_spacing="space")
    assert formatted(model, profile=profile, start=start) == (
        model[:start] + "emp = 123 AND this = 'that'")
    inside = model.index("ref")
    assert formatted(model, start=inside, end=inside + 2) == model


def test_branches_and_loop_predicates_are_independent_sql_fragments():
    model = ("select emp from {{ ref('t') }}\r\n{% if incremental %}\r\n"
             "where emp = 123 and      this = 'that'\r\n{% else %}\r\n"
             "where  emp = 1 and     active = true\r\n{% endif %}\r\n"
             "{% for col in cols %}\r\nand      {{ col }} is not null\r\n{% endfor %}")
    result = formatted(model)
    assert "WHERE emp = 123 AND this = 'that'\r\n{% else %}\r\nWHERE emp = 1 AND active = TRUE" in result
    assert "{{ col }} is not null\r\n{% endfor %}" in result
    assert formatted(result) == result


def test_trim_controls_raw_and_buffered_blocks_are_byte_for_byte_opaque():
    header = ("{% raw -%}\r\n  select  'unbalanced '  {{ nonsense( }}  \r\n{%- endraw %}\r\n"
              "{% set captured | trim %}  select  '{{ var(\"x\") }}'   from  q\r\n{% endset %}\r\n"
              "{% macro helper() %}{% set x = 1 %}   select x  from t  {% endmacro %}\r\n")
    atom = "{{- var( 'x', 10 ) -}}"
    model = header + f"select (  {atom}\t ) as a from t where emp=1 and    this='that'"
    result = formatted(model, profile=replace(PROFILE, parenthesis_spacing="space", operator_spacing="space"))
    assert result.startswith(header + f"SELECT (  {atom}\t ) AS a")
    assert "WHERE emp = 1 AND this = 'that'" in result


def test_sql_literals_comments_and_glued_identifiers_remain_authored():
    literal = "'x {{ var(\"a'b\") }}  -- y'"
    dollar = "$q${{ ref('a') }} '  --  /*$q$"
    quoted = '"Q{{ var(\'a\"b\') }}  Q"'
    comment = "/* outer /* {{ var('*/') }} */ keep  */"
    line = "-- {{ var(\"--\") }}   preserve  me"
    glued = "partial{# no emitted space #}name"
    model = (f"select {literal}, {dollar}, {quoted}, {glued} from t {comment} {line}\n"
             "where emp = 123 and      this = 'that'")
    result = formatted(model, profile=replace(PROFILE, identifier_case="upper", always_as=True))
    for authored in (literal, dollar, quoted, comment, line, glued):
        assert authored in result
    assert "WHERE EMP = 123 AND THIS = 'that'" in result


def test_dynamic_boundaries_do_not_invent_aliases_or_export_surrogates():
    expr = "{{ arbitrary_output( 'SELECT' ) }}"
    model = f"select a   {expr}    mysterious from t; select 1 from {{{{ ref('x') }}}} where id=1"
    result = formatted(model, profile=replace(PROFILE, always_as=True))
    assert f"a   {expr}    mysterious" in result
    assert "AS" not in result and "xxxx" not in result
    assert "SELECT 1\nFROM {{ ref('x') }}\nWHERE id=1" in result


def test_sql_comment_with_control_flow_is_not_a_branch_boundary():
    comment = "/*{% if x %}select  'unchanged'  from y{% endif %}*/"
    model = "{% if ready %}select a from t" + comment + "where emp=1 and    ok{% endif %}"
    result = formatted(model)
    assert comment in result and "WHERE emp=1 AND ok" in result


def test_only_real_relations_prove_an_implicit_table_alias():
    profile = replace(PROFILE, always_as=True)
    value = "{{ var('partial_expr') }} /*keep*/ col_label"
    model = f"select {value} from {{{{ ref('t') }}}} r"
    result = formatted(model, profile=profile)
    assert value in result and "FROM {{ ref('t') }} AS r" in result


def test_untrimmed_atom_obeys_parenthesis_and_comma_spacing():
    var = "{{ var('value') }}"
    model = f"select coalesce({var},{var}) from t"
    profile = replace(PROFILE, comma_spacing="space", parenthesis_spacing="space")
    result = formatted(model, profile=profile)
    assert f"coalesce( {var}, {var} )" in result
    compact = replace(PROFILE, comma_spacing="compact", parenthesis_spacing="compact")
    assert f"coalesce({var},{var})" in formatted(result, profile=compact)


@pytest.mark.parametrize("broken", ["{{ ref('secret')", "{% if secret %}", "{# secret", "{{ secret + }}",
                                    "{% raw %} secret", "{% if secret %}{% endfor %}"])
def test_malformed_template_fails_before_any_edit_without_echoing_source(broken):
    model = "select a from b;\r\n" + broken
    with pytest.raises(DbtFormatError, match=r"line \d+") as error:
        next(dbt_layout_edits(model, "postgres", 0, len(model), PROFILE))
    assert "secret" not in str(error.value)


def test_incomplete_sql_in_template_reports_authored_position_without_partial_edits():
    model = "select * from {{ ref('base') }};\nselect 'unfinished"
    with pytest.raises(DbtFormatError, match="line 2, column 8"):
        next(dbt_layout_edits(model, "postgres", 0, len(model), PROFILE))


def test_size_and_nesting_limits_do_not_emit_partial_edits():
    for model in ("x" * 128_001, "{{" + "(" * 160 + "x" + ")" * 160 + "}}"):
        with pytest.raises(DbtFormatError, match="limit"):
            next(dbt_layout_edits(model, "postgres", 0, len(model), PROFILE))


@pytest.mark.parametrize(("dialect", "model"), [
    ("duckdb", "from objects select id where id = 1 and    ok"),
    ("postgres", "select $$select  1  --$$, 1::integer from things"),
    ("sqlite", "select [odd  name] from `data` where value=$ns::x(suffix)"),
])
def test_models_without_jinja_use_the_native_formatter(dialect, model):
    assert formatted(model, dialect) == format_sql(model, dialect, PROFILE)
