"""Format JOIN conditions in actual statements, selected fragments and authored models."""
from __future__ import annotations

from dataclasses import replace

import pytest
from textual.widgets.text_area import Selection

from datapug.formatting import DEFAULT_FORMATTING
from datapug.sql import lex_sql
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from datapug.tui.sql_layout import format_sql
from tests.test_completion_tui import async_test
from tests.test_dbt_formatting import formatted


@pytest.mark.parametrize(('dialect', 'join'), [
    ('postgres', 'Left join'), ('postgres', 'LEFT OUTER JOIN'), ('postgres', 'JOIN'),
    ('sqlite', 'inner join'), ('sqlite', 'RIGHT JOIN'), ('duckdb', 'FULL OUTER JOIN'),
    ('duckdb', 'ASOF LEFT JOIN'), ('duckdb', 'SEMI JOIN'), ('duckdb', 'ANTI JOIN'),
])
def test_standalone_join_breaks_before_on(dialect, join):
    sql = f'{join} rates AS r on e.id = r.id and e.store = r.store'
    expected = f'{join} rates AS r\n    on e.id = r.id\n    and e.store = r.store'
    assert format_sql(sql, dialect) == expected
    assert format_sql(expected, dialect) == expected


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_ordinary_query_on_and_non_join_on_tokens(dialect):
    sql = "SELECT a.id FROM a LEFT JOIN b ON a.id = b.id AND b.note = 'join c on false'"
    expected = "SELECT a.id\nFROM a\nLEFT JOIN b\n    ON a.id = b.id\n    AND b.note = 'join c on false'"
    assert format_sql(sql, dialect) == expected
    assert format_sql(expected, dialect) == expected
    sql = 'SELECT left_col, "ON" FROM parent CROSS JOIN child NATURAL JOIN tags -- ON remains text'
    assert format_sql(sql, dialect) == 'SELECT left_col, "ON"\nFROM parent\nCROSS JOIN child\nNATURAL JOIN tags -- ON remains text'


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_from_fragment_and_parenthesized_table_joins_have_their_own_on(dialect):
    sql = 'FROM (a LEFT JOIN b ON a.id = b.id) JOIN c ON b.id = c.id'
    expected = 'FROM (a\n    LEFT JOIN b\n        ON a.id = b.id)\nJOIN c\n    ON b.id = c.id'
    assert format_sql(sql, dialect) == expected
    assert format_sql('SELECT a.id ' + sql, dialect) == 'SELECT a.id\n' + expected
    assert format_sql(expected, dialect) == expected


def test_join_conditions_follow_independent_profile_settings():
    sql = 'from a left join b on a.k=b.k and b.ok right join c using (k)'
    profile = replace(DEFAULT_FORMATTING, keyword_case='upper', wrap_joins=False,
                      wrap_join_conditions=True, predicate_break='preserve', continuation_indent=2)
    assert format_sql(sql, profile=profile) == 'FROM a LEFT JOIN b\n  ON a.k=b.k AND b.ok RIGHT JOIN c\n  USING (k)'
    profile = replace(profile, wrap_joins=True, wrap_join_conditions=False)
    assert format_sql(sql, profile=profile) == 'FROM a\nLEFT JOIN b ON a.k=b.k AND b.ok\nRIGHT JOIN c USING (k)'


def test_distinct_on_upsert_and_aliases_are_not_join_conditions():
    sql = ('INSERT INTO dst SELECT DISTINCT ON (a.k) a.k FROM a LEFT JOIN b ON a.k = b.k '
           'WHERE b.enabled ON CONFLICT (k) DO NOTHING')
    output = format_sql(sql, 'postgres')
    assert 'DISTINCT ON (a.k)' in output and 'LEFT JOIN b\n    ON a.k = b.k' in output
    assert 'WHERE b.enabled ON CONFLICT (k) DO NOTHING' in output
    assert [(t.kind,t.text) for t in lex_sql(sql) if t.kind != 'whitespace'] == [
        (t.kind,t.text) for t in lex_sql(output) if t.kind != 'whitespace']


def test_dbt_join_fragments_keep_tag_spelling_and_authored_indentation():
    call = "{{ ref( 'rates' ) }}"
    sql = f'    Left join {call} AS r on e.id=r.id\r\n    Left join extra AS s on r.code=s.code'
    expected = (f'    Left join {call} AS r\r\n        on e.id=r.id\r\n'
                '    Left join extra AS s\r\n        on r.code=s.code')
    assert formatted(sql, profile=DEFAULT_FORMATTING) == expected
    assert formatted(expected, profile=DEFAULT_FORMATTING) == expected


def test_dbt_control_branch_join_stays_at_the_authored_query_depth():
    header = "WITH enriched AS (\n    SELECT e.id\n    FROM {{ source('raw', 'events') }} AS e\n    {% if enabled %}\n"
    join = "    LEFT JOIN {{ ref('rates') }} AS r"
    tail = '\n    {% endif %}\n)\nSELECT *\nFROM enriched'
    sql = header + join + ' ON e.id=r.id' + tail
    expected = header + join + '\n        ON e.id=r.id' + tail
    assert formatted(sql, profile=DEFAULT_FORMATTING) == expected
    assert formatted(expected, profile=DEFAULT_FORMATTING) == expected


def test_conditional_standalone_joins_format_each_arm_without_rendering():
    sql = ("{% if flag %}\n    LEFT JOIN {{ ref('rates') }} AS r ON a.id = r.id\n"
           "{% else %}\n    INNER JOIN {{ ref('archive') }} AS r USING (id)\n{% endif %}")
    expected = sql.replace(' AS r ON', ' AS r\n        ON').replace(' AS r USING', ' AS r\n        USING')
    assert formatted(sql, profile=DEFAULT_FORMATTING) == expected
    assert formatted(expected, profile=DEFAULT_FORMATTING) == expected


@async_test
async def test_format_join_in_query_editor_and_reverse_selection_is_one_undo():
    app = DataPugApp(Session())
    async with app.run_test(size=(120, 40)) as pilot:
        editor = app.editor
        fragment = 'Left join audit AS a on a.id = b.id'
        editor.load_text(fragment)
        editor.focus()
        await pilot.press('ctrl+shift+f')
        assert editor.text == 'Left join audit AS a\n    on a.id = b.id'
        await pilot.press('ctrl+z')
        assert editor.text == fragment
        doc = 'SELECT *  FROM base b\r\n' + fragment + '\r\nWHERE  b.ok'
        editor.load_text(doc)
        editor.selection = Selection((1, len(fragment)), (1, 0))
        await pilot.press('ctrl+shift+f')
        assert editor.text == doc.replace('a on a.id', 'a\r\n    on a.id')
        assert editor.selected_text == fragment.replace('a on a.id', 'a\r\n    on a.id')
        await pilot.press('ctrl+z')
        assert editor.text == doc and editor.has_focus and not app.session.history
