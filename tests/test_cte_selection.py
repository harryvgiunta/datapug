"""Run only the CTE at the actual selection, without changing its authored document."""
import asyncio
import sqlite3
from contextlib import closing

import pytest
from textual.widgets.text_area import Selection

from pugtui.cte_selection import selected_cte_query
from pugtui.sql import SqlError
from pugtui.tui.app import PugTUIApp
from pugtui.tui.session import Session


def selected(text, highlight, dialect="postgres", *, last=False, dbt=False):
    start = (text.rindex if last else text.index)(highlight)
    result = selected_cte_query(text, start + len(highlight), start, dialect=dialect, dbt=dbt)
    return result.sql if result is not None else None


@pytest.mark.parametrize("highlight", [
    '"Next Rows"',
    '"Next Rows"(n) AS NOT MATERIALIZED (SELECT n + 2 FROM seed)',
    '"Next Rows"(n) AS NOT MATERIALIZED (SELECT n + 2 FROM seed),',
    'SELECT n + 2 FROM seed',
    '(SELECT n + 2 FROM seed)',
])
def test_selected_query_returns_target(highlight):
    document = ('CREATE TABLE unrelated(y);\nWITH RECURSIVE seed(n) AS MATERIALIZED (VALUES (40)),\n'
                '"Next Rows"(n) AS NOT MATERIALIZED (SELECT n + 2 FROM seed),\n'
                'later AS (SELECT 100) SELECT * FROM later; DROP TABLE unrelated;')
    query = selected(document, highlight, dialect="sqlite")
    assert query == (document[document.index("WITH"):document.index(",\nlater")]
                     + '\nSELECT * FROM "Next Rows"')
    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute(query).fetchall() == [(42,)]


def test_recursive_body_self_reference_and_real_reference():
    sql = ("WITH RECURSIVE seq(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM seq WHERE n<3) "
           "SELECT 0 FROM seq")
    ref = sql.index("seq WHERE")
    query = selected_cte_query(sql, ref, ref + 3, dialect="sqlite")
    assert query is not None and query.sql == selected(sql, "seq", "sqlite", last=True)
    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute(query.sql).fetchall() == [(1,), (2,), (3,)]


def test_uses_exact_statement_and_dialect_and_can_drop_later_writes():
    sql = ('WITH x AS (SELECT $$ ); DELETE; $$ AS s) SELECT 1;\n'
           'WITH x AS (SELECT E\'quote\\\';)\' AS s), changed AS (DELETE FROM t) DELETE FROM t; SELECT 0')
    expected = sql[sql.index("WITH", 2):sql.index(", changed")] + "\nSELECT * FROM x"
    assert selected(sql, "x", last=True) == expected
    sqlite = "WITH [X;)] AS (SELECT 2), y AS (SELECT 3) SELECT * FROM [x;)]"
    assert selected(sqlite, "[x;)]", "sqlite") == "WITH [X;)] AS (SELECT 2)\nSELECT * FROM [X;)]"


@pytest.mark.parametrize("body", ["DELETE FROM t RETURNING id", "INSERT INTO t VALUES(1) RETURNING id",
                                  "WITH mutated AS (UPDATE t SET id=0 RETURNING id) SELECT * FROM mutated",
                                  "SELECT 1 INTO temp_table"])
def test_retained_writes_fail_closed(body):
    sql = f"WITH first AS ({body}), picked AS (SELECT 2) SELECT 0;"
    with pytest.raises(SqlError, match="read-only"):
        selected(sql, "picked")
    with pytest.raises(SqlError, match="read-only"):
        selected(sql, body)


@pytest.mark.parametrize(("sql", "reason"), [
    ("WITH RECURSIVE picked AS (TABLE later), later AS (SELECT 1) SELECT 0", "later CTE"),
    ("WITH picked AS (SELECT 1), picked AS (SELECT 2) SELECT 0", "unambiguously"),
    ("WITH RECURSIVE picked(n) AS (VALUES(1)) SEARCH DEPTH FIRST BY n SET ord SELECT 0", "boundary"),
])
def test_uncertain_bindings_fail_closed(sql, reason):
    with pytest.raises(SqlError, match=reason):
        selected(sql, "picked")


@pytest.mark.parametrize(("sql", "highlight"), [
    ("WITH x AS (SELECT 1) SELECT * FROM main.x", "x"),
    ("WITH x AS (SELECT 1) SELECT * FROM x(2)", "x"),
    ("WITH x AS (SELECT 1) SELECT 'x'", "x"),
    ("WITH x AS (SELECT 1) SELECT x", "x"),
    ("WITH x AS (SELECT * FROM x) SELECT 1", "x"),
    ("WITH x AS (SELECT 1) SELECT * FROM (WITH x AS (SELECT 2) SELECT * FROM x)", "x"),
    ("WITH x AS (SELECT 2+3) SELECT * FROM x; SELECT 9;", "2+3"),
    ("WITH x AS (SELECT 2+3) SELECT * FROM x; SELECT 9;", "SELECT * FROM x; SELECT 9;"),
    ("WITH x AS (SELECT 2+3) SELECT * FROM x", "WITH x AS (SELECT 2+3) SELECT * FROM x"),
    ("SELECT 1; SELECT 'unfinished", "SELECT 1"),
])
def test_ordinary_selection_stays_ordinary(sql, highlight):
    assert selected(sql, highlight, last=True) is None
    assert selected_cte_query(sql, 0, 0, dialect="postgres") is None


def test_dbt_prefix_keeps_source_spelling_and_safe_relation_tags():
    sql = ("SELECT 99;\n{{ config(materialized='view') }}\nWITH source_rows AS "
           "(SELECT id FROM {{ source('raw', 'orders') }}),\n"
           "picked AS (SELECT * FROM source_rows UNION ALL SELECT * FROM {{ ref('other') }}),\n"
           "ignored AS (SELECT false) SELECT * FROM ignored")
    assert selected(sql, "picked", dbt=True) == sql[10:sql.index(",\nignored")] + "\nSELECT * FROM picked"


def test_integer_filtered_var_retains_safe_authored_value():
    sql = "WITH picked AS (SELECT {{ var('count') | int }}) SELECT 0"
    assert selected(sql, "picked", dbt=True) == sql[:sql.index(" SELECT 0")] + "\nSELECT * FROM picked"


@pytest.mark.parametrize("sql", [
    "{% if execute %} WITH picked AS (SELECT 1) SELECT 0 {% endif %}",
    "WITH picked AS (SELECT {{ custom_macro() }}) SELECT 0",
    "WITH picked AS (SELECT {{ var('unconstrained_sql') }}) SELECT 0",
    "WITH picked AS (SELECT '{{ ref(\"model\") }}') SELECT 0",
    "WITH picked AS (SELECT * FROM {{- ref('model') -}}) SELECT 0",
])
def test_template_controlled_highlight_refuses_instead_of_guessing(sql):
    with pytest.raises(SqlError, match="Preview CTE"):
        selected(sql, "picked", dbt=True)


def test_dml_relation_targets_are_not_cte_references():
    sql = "WITH named AS (SELECT 1) DELETE FROM named"
    assert selected(sql, "named", last=True) is None


def test_run_selected_cte_preserves_editor_and_skips_unselected_writes(d1_source, d1_harness):
    async def exercise():
        con = d1_harness.connection
        con.execute("CREATE TABLE cte_effects(n INTEGER)")
        document = ("INSERT INTO cte_effects VALUES(1);\n"
                    "WITH seed(n) AS (VALUES(40)),\n"
                    "[picked](n) AS (\n  SELECT n+2 FROM seed),\n"
                    "ignored AS (VALUES(100)) INSERT INTO cte_effects SELECT * FROM ignored;\n"
                    "INSERT INTO cte_effects VALUES(2);")
        app = PugTUIApp(Session({d1_source.id: d1_source}))
        async with app.run_test(size=(120, 40)) as pilot:
            app.editor.load_text(document)
            selection = Selection((3, len("  SELECT n+2 FROM seed),")), (2, 0))
            app.editor.selection = selection
            await pilot.press("f5")
            await app.workers.wait_for_complete()
            assert app._main_outcome.rows == [[42]]
            assert app.editor.text == document and app.editor.selection == selection
            assert con.execute("SELECT n FROM cte_effects").fetchall() == []

    asyncio.run(exercise())



def test_unfinished_next_statement_cannot_turn_a_cte_body_into_a_native_write(d1_source, d1_harness):
    async def exercise():
        app = PugTUIApp(Session({d1_source.id: d1_source}))
        async with app.run_test(size=(120, 40)) as pilot:
            body = "DELETE FROM records RETURNING id"
            prefix = "WITH removed AS ("
            app.editor.load_text(prefix + body + ") SELECT * FROM removed;\nSELECT 'still drafting")
            app.editor.selection = Selection((0, len(prefix)), (0, len(prefix + body)))
            before = len(d1_harness.requests)
            await pilot.press("f5")
            await app.workers.wait_for_complete()
            assert d1_harness.connection.execute("SELECT count(*) FROM records").fetchone() == (3,)
            assert len(d1_harness.requests) == before and not app.session.history

    asyncio.run(exercise())


@pytest.mark.parametrize("tail", ["", " RETURNING id)", " RETURNING id) SELECT 0;\nSELECT 'unfinished"])
def test_write_inside_incomplete_or_partially_selected_cte_is_not_dispatched(tail):
    sql = "WITH c AS (DELETE FROM records" + tail
    with pytest.raises(SqlError, match="write"):
        selected(sql, "DELETE FROM records")


def test_nested_cte_write_and_unfinished_read_body_do_not_fall_back():
    with pytest.raises(SqlError, match="write"):
        selected("SELECT * FROM (WITH c AS (DELETE FROM t RETURNING id) SELECT * FROM c) sub", "DELETE FROM t RETURNING id")
    with pytest.raises(SqlError, match="closing parenthesis"):
        selected("WITH pending AS (SELECT change_state()", "SELECT change_state()")


def test_later_cte_name_used_as_a_projection_alias_is_not_a_forward_reference():
    doc = "WITH picked AS (SELECT 7 AS total), total AS (SELECT 99) SELECT * FROM total"
    sql = selected(doc, "picked", dialect="sqlite")
    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute(sql).fetchall() == [(7,)]


def test_unrelated_literal_dbt_tag_does_not_block_later_cte():
    prefix = "SELECT * FROM {{ ref('earlier') }};\r\n"
    doc = prefix + "WITH chosen AS (SELECT 7) SELECT 9"
    assert selected(doc, "chosen", dbt=True).strip() == "WITH chosen AS (SELECT 7)\nSELECT * FROM chosen"


def test_cte_following_multiline_jinja_comment_keeps_sql_line_boundary():
    doc = "-- note {# first\nsecond #}\nWITH chosen AS (SELECT 7) SELECT 9"
    assert selected(doc, "chosen", dbt=True).endswith("WITH chosen AS (SELECT 7)\nSELECT * FROM chosen")
