"""Analysis-only dbt parameter proofs: no project, warehouse, rendering or provider."""
import pytest

from datapug.ai.dbt_workflow_sql import grain_signature, incremental_variants, proof_index_sql, protected_sections
from datapug.dbt import DbtError


SET = "{% set cutoff = var('cutoff', '2026-12-18') %}"
ESCAPED = "{{ dbt.escape_single_quotes(cutoff | string) }}"
DATE = "'" + ESCAPED + "'::date"
INT = "{{ var('days', 7) | int }}"


def test_cutoff_preserves_relations_filters_and_both_incremental_modes():
    config = "{{ config(materialized='incremental', tags=['dated']) }}"
    base = config + "\nselect event_day from {{ ref('events') }} where event_day <= '2026-12-18'::date"
    tail = " and event_day > (select max(event_day) from {{ this }})"
    sql = SET + config + "\nselect event_day from {{ ref('events') }} where event_day <= " + DATE + (
        "{% if is_incremental() %}" + tail + "{% else %} and event_day is not null{% endif %}")
    assert incremental_variants(sql) == (base + ' and event_day is not null', base + tail)
    sections = protected_sections(sql, 'postgres')
    assert SET in sections and ESCAPED in sections and config in sections
    assert proof_index_sql(sql, 'postgres') == base + ' and event_day is not null'


def test_literal_projection_does_not_introduce_sql_or_lose_grain():
    direct = '''{{ dbt.escape_single_quotes(var("name", "O'Brien")) }}'''
    assert incremental_variants("select '" + direct + "' as name limit " + INT) == (
        "select 'O''Brien' as name limit 7",)
    query = SET + 'select ' + DATE + ' as day, count(*) as n group by 1'
    assert grain_signature(query, 'postgres') != grain_signature(query.replace(' group by 1', ''), 'postgres')


@pytest.mark.parametrize('use', [
    '{{ cutoff }}::date', "'{{ cutoff }}'::date", ESCAPED + '::date', 'E\'' + ESCAPED + "'",
    "'prefix " + ESCAPED + "'", '"' + ESCAPED + '"', '$tag$' + ESCAPED + '$tag$',
    "U&'" + ESCAPED + "'",
])
def test_only_a_whole_escaped_ordinary_string_is_a_scalar(use):
    with pytest.raises(DbtError, match='date literal.*escape_single_quotes'):
        incremental_variants(SET + 'select ' + use + ' as day')


@pytest.mark.parametrize('sql', [
    SET + "select 1 from '" + ESCAPED + "'", SET + "select 1 as '" + ESCAPED + "'",
    SET + "select 1 -- '" + ESCAPED + "'", SET + 'select 1 from {{ ref(cutoff) }}',
    'select {{ env_var("days") | int }}', 'select {{ var("days", 7) }}',
    'select {{ var("days", 9999999999) | int }}', 'select 1-' + INT,
    'select 1 as id order by ' + INT, 'select 1 group by ' + INT,
    '{% set cutoff = env_var("cutoff") %}select 1',
    '{% set dbt = var("dbt", "bad") %}select 1', SET + SET + 'select 1',
    '{% if var("enabled", 1) %}select 1{% endif %}',
    'select 1{% if is_incremental() %} where id = {{ unknown() }}{% endif %}',
    '{{ config(tags=[env_var("tag")]) }}select 1',
    '{% if is_incremental() %}{{ config(materialized="table") }}{% endif %}select 1',
])
def test_dynamic_bindings_and_non_scalar_positions_fail_closed(sql):
    with pytest.raises(DbtError):
        incremental_variants(sql, 'postgres')
    assert not proof_index_sql(sql, 'postgres').strip()
