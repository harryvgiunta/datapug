"""Run only the CTE at the actual selection, without changing its authored document."""
import asyncio
import sqlite3
from contextlib import closing

import pytest
from textual.widgets.text_area import Selection

from datapug.cte_selection import rendered_cte_query, selected_cte_query
from datapug_dbt.dbt import DbtError, DbtProject
from datapug.sql import SqlError
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_exchange import manifest, node, project, source


@pytest.fixture
def dbt(tmp_path):
    root = project(tmp_path, extra={"vars": {"count": 4}})
    source(root)
    manifest(root, {"model.demo.other": node("other", '"other_table"')})
    return DbtProject(root)


def selected(text, highlight, dialect="postgres", *, last=False, dbt=None):
    start = (text.rindex if last else text.index)(highlight)
    result = selected_cte_query(text, start + len(highlight), start, dialect=dialect, dbt=dbt is not None)
    if result is not None and result.needs_render:
        native = dbt.render_query(result.sql, database="")
        result = rendered_cte_query(native, result.name, dialect=dialect)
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
    assert selected(sql, "picked") == "WITH picked AS (SELECT 2)\nSELECT * FROM picked"
    with pytest.raises(SqlError, match="read-only"):
        selected(sql.replace("picked AS (SELECT 2)", "picked AS (SELECT * FROM first)"), "picked")
    with pytest.raises(SqlError, match="read-only"):
        selected(sql, body)


@pytest.mark.parametrize(("sql", "reason"), [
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


def test_dbt_statement_preserves_resolved_relation_dependencies(dbt):
    sql = ("SELECT 99;\n{{ config(materialized='view') }}\nWITH source_rows AS "
           "(SELECT id FROM {{ source('landing', 'orders') }}),\n"
           "picked AS (SELECT * FROM source_rows UNION ALL SELECT * FROM {{ ref('other') }}),\n"
           "ignored AS (SELECT false) SELECT * FROM ignored")
    query = selected(sql, "picked", dbt=dbt)
    with closing(sqlite3.connect(":memory:")) as con:
        con.execute("ATTACH ':memory:' AS raw")
        con.execute("CREATE TABLE raw.orders AS SELECT 4 AS id")
        con.execute("CREATE TABLE other_table AS SELECT 7 AS id")
        assert con.execute(query).fetchall() == [(4,), (7,)]


@pytest.mark.parametrize("expression", ["var('count') | int", "var('count')", "var('missing', 4)"])
def test_dbt_variable_selection_runs_with_list_comma(dbt, expression):
    sql = "WITH data AS (SELECT {{ " + expression + " }} AS n), y AS (SELECT n+1 FROM data), "
    with closing(sqlite3.connect(":memory:")) as con:
        assert con.execute(selected(sql, " y AS (SELECT n+1 FROM data), ", dbt=dbt)).fetchall() == [(5,)]


@pytest.mark.parametrize("sql", [
    "{% if execute %} WITH picked AS (SELECT 1) SELECT 0 {% endif %}",
    "WITH picked AS (SELECT '{{ var(\"count\") }}') SELECT 0",
    "WITH picked AS (SELECT id FROM {{ ref('other') -}}) SELECT 0",
])
def test_template_context_is_rendered_before_choosing_cte(dbt, sql):
    with closing(sqlite3.connect(":memory:")) as con:
        con.execute("CREATE TABLE other_table AS SELECT 1 AS id")
        assert con.execute(selected(sql, "picked", dbt=dbt)).fetchall() == [("4" if "var(" in sql else 1,)]


def test_template_generated_sibling_does_not_hide_literal_highlight(dbt):
    sql = "WITH {{ var('prefix', 'base AS (SELECT 4 AS n)') }}, picked AS (SELECT n+1 FROM base), "
    with closing(sqlite3.connect(":memory:")) as con:
        assert con.execute(selected(sql, " picked AS (SELECT n+1 FROM base), ", dbt=dbt)).fetchall() == [(5,)]


def test_highlight_cannot_bind_to_namesake_in_the_other_jinja_branch(dbt):
    sql = "WITH {% if false %} y AS (SELECT 1) {% else %} y AS (SELECT 2) {% endif %} SELECT * FROM y"
    with pytest.raises(SqlError, match="literal top-level CTE"):
        selected(sql, "y AS (SELECT 1)", dbt=dbt)


@pytest.mark.parametrize("expression", ["custom_macro()", "var('undefined')"])
def test_unrenderable_template_never_falls_back_to_model_sql(dbt, expression):
    sql = "WITH picked AS (SELECT {{ " + expression + " }}) SELECT 0"
    with pytest.raises(DbtError):
        selected(sql, "picked", dbt=dbt)


def test_dml_relation_targets_are_not_cte_references():
    sql = "WITH named AS (SELECT 1) DELETE FROM named"
    assert selected(sql, "named", last=True) is None


def test_run_selected_cte_preserves_editor_and_skips_unselected_writes(d1_source, d1_harness):
    async def exercise():
        con = d1_harness.connection
        con.execute("CREATE TABLE cte_effects(n INTEGER)")
        document = ("INSERT INTO cte_effects VALUES(1);\n"
                    "WITH seed(n) AS (VALUES(40)),\n"
                    "unused AS (SELECT FROM missing),\n"
                    "step(n) AS (SELECT n+1 FROM seed),\n"
                    "removed AS (DELETE FROM cte_effects RETURNING n),\n"
                    "[picked](n) AS (SELECT n+1 FROM step),\n"
                    "ignored AS (VALUES(100)) INSERT INTO cte_effects SELECT * FROM ignored;\n"
                    "INSERT INTO cte_effects VALUES(2);")
        app = DataPugApp(Session({d1_source.id: d1_source}))
        async with app.run_test(size=(120, 40)) as pilot:
            app.editor.load_text(document)
            app.editor.focus()
            selection = Selection((5, len("[picked](n) AS (SELECT n+1 FROM step),")), (2, 0))
            app.editor.selection = selection
            await pilot.press("ctrl+enter")
            await app.workers.wait_for_complete()
            assert app._main_outcome.rows == [[42]]
            assert app.editor.text == document and app.editor.selection == selection
            assert con.execute("SELECT n FROM cte_effects").fetchall() == []

    asyncio.run(exercise())



def test_unfinished_next_statement_cannot_turn_a_cte_body_into_a_native_write(d1_source, d1_harness):
    async def exercise():
        app = DataPugApp(Session({d1_source.id: d1_source}))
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


def test_unrelated_literal_dbt_tag_does_not_block_later_cte(dbt):
    prefix = "SELECT * FROM {{ ref('earlier') }};\r\n"
    doc = prefix + "WITH chosen AS (SELECT 7) SELECT 9"
    assert selected(doc, "chosen", dbt=dbt).strip() == "WITH chosen AS (SELECT 7)\nSELECT * FROM chosen"


def test_cte_following_multiline_jinja_comment_keeps_sql_line_boundary(dbt):
    doc = "-- note {# first\nsecond #}\nWITH chosen AS (SELECT 7) SELECT 9"
    assert selected(doc, "chosen", dbt=dbt).endswith("WITH chosen AS (SELECT 7)\nSELECT * FROM chosen")


@pytest.mark.parametrize("start", ["WITH", "RECURSIVE", "unused", ",\nnext_one", "next_one"])
def test_multi_selection_reads_only_the_last_highlighted_declaration(start):
    doc = ("WITH RECURSIVE unused AS (),\nnext_one AS (SELECT missing),\n"
           "picked AS (VALUES(7)),\nafterwards AS (SELECT 3) SELECT * FROM afterwards")
    highlight = doc[doc.index(start):doc.index("\nafterwards")]
    assert selected(doc, highlight, "sqlite") == "WITH RECURSIVE picked AS (VALUES(7))\nSELECT * FROM picked"


def test_forward_bindings_keep_original_order_and_name():
    sql = 'WITH RECURSIVE picked AS (TABLE "Later"), unused AS (), "Later" AS (VALUES(3)) SELECT 1'
    assert selected(sql, "picked") == ('WITH RECURSIVE picked AS (TABLE "Later"), "Later" AS (VALUES(3))'
                                       '\nSELECT * FROM picked')
    sql = "WITH picked AS (SELECT * FROM later), later AS (VALUES(8)) SELECT 1"
    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute(selected(sql, "picked", "sqlite")).fetchall() == [(8,)]
    assert selected(sql, "picked", "postgres") == "WITH picked AS (SELECT * FROM later)\nSELECT * FROM picked"


def test_local_ctes_shadow_only_in_their_own_query():
    sql = ("WITH x(n) AS (VALUES(30)), unused AS (DELETE FROM t), picked AS ("
           "SELECT n FROM (WITH x(n) AS (VALUES(12)) SELECT * FROM x) "
           "UNION ALL SELECT * FROM x) SELECT 0")
    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute(selected(sql, "picked", "sqlite")).fetchall() == [(12,), (30,)]
        assert connection.execute(selected(sql, "x", "sqlite", last=True)).fetchall() == [(30,)]
        shadowed = sql.replace("UNION ALL SELECT * FROM x", "")
        assert "VALUES(30)" not in selected(shadowed, "picked", "sqlite")
        assert connection.execute(selected(shadowed, "picked", "sqlite")).fetchall() == [(12,)]


def test_nested_non_recursive_name_uses_outer_binding_until_its_body_closes():
    sql = ("WITH x AS (VALUES(5)), picked AS (WITH x AS (SELECT * FROM x) SELECT * FROM x) "
           "SELECT * FROM picked")
    assert selected(sql, "picked").startswith("WITH x AS (VALUES(5)), picked")


def test_qualified_table_alias_and_function_do_not_create_dependencies():
    sql = ('WITH x AS (DELETE FROM t), db AS (), f AS (), picked AS '
           '(SELECT x.id AS f FROM db.x AS x JOIN f(1) ON true) SELECT 0')
    assert selected(sql, "picked") == ("WITH picked AS (SELECT x.id AS f FROM db.x AS x JOIN f(1) ON true)"
                                       "\nSELECT * FROM picked")


def test_sqlite_in_table_shorthand_is_a_dependency():
    doc = "WITH allowed AS (VALUES(7)), chosen AS (SELECT 7 IN allowed) SELECT 0"
    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute(selected(doc, "chosen", "sqlite")).fetchall() == [(1,)]


def test_rendered_cte_edits_map_only_copied_characters_between_omissions():
    sql = ('WITH unused AS (), base AS (SELECT * FROM "base_table"), skipped AS (SELECT 4), '
           'picked AS (SELECT * FROM base) SELECT 0')
    result = rendered_cte_query(sql, 'picked', dialect='postgres')
    assert "unused" not in result.sql and "skipped" not in result.sql
    for marker in ('"base_table"', "picked AS", "FROM base"):
        i = result.sql.index(marker)
        assert result.editor_span(i, i + len(marker)) == (sql.index(marker), sql.index(marker) + len(marker))
    boundary = result.sql.index("picked AS")
    assert result.editor_span(boundary - 1, boundary + 1) is None
    assert result.editor_span(result.sql.rindex("SELECT"), len(result.sql)) is None


@pytest.mark.parametrize(("body", "highlight"), [
    ("DELETE FROM records_archive RETURNING id", "DELETE FROM records"),
    ("SELECT 1 /* DELETE FROM records */", "DELETE FROM records"),
    ("SELECT 'DELETE FROM records'", "DELETE FROM records"),
    ("SELECT 'DELETE FROM records", "DELETE FROM records"),
    ("REPLACE INTO records VALUES(1)", "REPLACE INTO records"),
])
def test_partial_write_cannot_escape_through_native_selection(body, highlight):
    with pytest.raises(SqlError, match="write"):
        selected(f"WITH a AS ({body}) SELECT 1", highlight, "sqlite")


def test_dynamic_duckdb_relation_refuses_instead_of_binding_a_physical_table():
    doc = "WITH x AS (SELECT 8), chosen AS (SELECT * FROM query_table('x')) SELECT 0"
    with pytest.raises(SqlError, match="bindings safely"):
        selected(doc, "chosen", "duckdb")


def test_sqlite_legacy_quoted_relation_names_keep_their_bindings():
    doc = "WITH 'allowed' AS (VALUES(7)), chosen AS (SELECT * FROM 'allowed') SELECT 0"
    with closing(sqlite3.connect(":memory:")) as connection:
        assert connection.execute(selected(doc, "chosen", "sqlite")).fetchall() == [(7,)]


def test_complete_definition_at_a_draft_list_comma():
    doc = "WITH ignored AS (), chosen AS (VALUES(4)),"
    assert selected(doc, doc) == "WITH chosen AS (VALUES(4))\nSELECT * FROM chosen"
    assert selected(doc + " SELECT * FROM ignored", " chosen AS (VALUES(4)), ") == selected(doc, doc)
    with pytest.raises(SqlError, match="boundary"):
        selected(doc + " unfinished AS (", "chosen")
