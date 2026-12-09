"""SQL layout invariants and find navigation through real Textual editors."""
import asyncio
from dataclasses import replace

import pytest
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TextArea
from textual.widgets.text_area import Selection

from datapug.engine.datasources import load
from datapug.formatting import DEFAULT_FORMATTING
from datapug.sql import lex_sql
from datapug.tui.app import DataPugApp
from datapug.tui.editor_tools import FindBar, format_editor
from datapug.tui.query_editor import QueryTextArea
from datapug.tui.session import Session
from datapug.tui.settings import SettingsScreen
from datapug.tui.sql_layout import format_sql


def test_readable_cte_join_and_predicates_without_changing_spelling():
    sql = ("with a(i) AS MATERIALIZED (select i from t), b as (select i from a) "
           "select a.i from a left outer join b on a.i = b.i and b.i > 0 "
           "where a.i between 1 and 9 and a.i is distinct from 3;")
    expected = """with a(i) AS MATERIALIZED (
    select i
    from t
),
b as (
    select i
    from a
)
select a.i
from a
left outer join b
    on a.i = b.i
    and b.i > 0
where a.i between 1 and 9
    and a.i is distinct from 3;"""
    assert format_sql(sql) == expected
    assert format_sql(expected) == expected
    assert format_sql("WITH u AS (SELECT\nid,\nname FROM\nusers) SELECT * FROM u") == (
        "WITH u AS (\n    SELECT\n        id,\n        name\n    FROM\n        users\n)\nSELECT *\nFROM u"
    )


def test_long_second_cte_expands_only_its_projection_list():
    items = [
        "x",
        "y",
        "COALESCE(y, z) AS fallback",
        "ARRAY[1, 2] AS pair",
        "CASE WHEN x > 0 THEN 'a,b' ELSE 'c' END AS flag",
        "x IS NOT DISTINCT FROM y AS same",
        "ROW(x, y) AS coords",
        *(f"{i} AS c{i}" for i in range(8, 22)),
    ]
    sql = (
        "WITH base AS (SELECT x, y, z FROM records), "
        f"report AS (SELECT DISTINCT ON (x, y) {', '.join(items)} FROM base ORDER BY x, y) "
        "SELECT * FROM report;"
    )
    vertical = ",\n        ".join(items).replace(items[4], "CASE\n            WHEN x > 0 THEN 'a,b'\n"
                                                         "            ELSE 'c'\n        END AS flag")
    expected = (
        "WITH base AS (\n    SELECT x, y, z\n    FROM records\n),\n"
        f"report AS (\n    SELECT DISTINCT ON (x, y)\n        {vertical}\n    FROM base\n    ORDER BY x, y\n)\n"
        "SELECT *\nFROM report;"
    )
    assert format_sql(sql) == expected
    assert format_sql(expected) == expected


@pytest.mark.parametrize(("dialect", "sql", "expected"), [
    ("postgres", "SELECT * FROM (SELECT a,b,c,d,e FROM t UNION ALL SELECT DISTINCT f,g,h,i,j FROM u) s;",
     "SELECT *\nFROM (\n    SELECT\n        a,\n        b,\n        c,\n        d,\n        e\n    FROM t\n"
     "    UNION ALL\n    SELECT DISTINCT\n        f,\n        g,\n        h,\n        i,\n        j\n    FROM u\n) s;"),
    ("postgres", "(SELECT a,b,c,d,e) UNION SELECT f,g,h,i,j;",
     "(\n    SELECT\n        a,\n        b,\n        c,\n        d,\n        e\n)\n"
     "UNION\nSELECT\n    f,\n    g,\n    h,\n    i,\n    j;"),
    ("postgres", "SELECT a, b::timestamp with time zone, c, d, e FROM t;",
     "SELECT\n    a,\n    b::timestamp with time zone,\n    c,\n    d,\n    e\nFROM t;"),
    ("sqlite", "SELECT:from,$where,@arg,/* keep */[x,y],window FROM data LIMIT 1 OFFSET 0;",
     "SELECT\n    :from,\n    $where,\n    @arg,/* keep */\n    [x,y],\n    window\nFROM data\nLIMIT 1\nOFFSET 0;"),
    ("duckdb", "FROM t SELECT ALL a, {'k': [1, 2]}, coalesce(b, c), d, e, ORDER BY a, b;",
     "FROM t\nSELECT ALL\n    a,\n    {'k': [1, 2]},\n    coalesce(b, c),\n    d,\n    e,\nORDER BY a, b;"),
    ("duckdb", "SELECT a, {'k': [1, 2]}, coalesce(b, c), d, FROM t;",
     "SELECT a, {'k': [1, 2]}, coalesce(b, c), d,\nFROM t;"),
])
def test_projection_boundaries_are_local_to_each_select(dialect, sql, expected):
    assert format_sql(sql, dialect) == expected
    assert format_sql(expected, dialect) == expected
    assert [(t.kind, t.text) for t in lex_sql(expected, dialect=dialect) if t.kind != "whitespace"] == [
        (t.kind, t.text) for t in lex_sql(sql, dialect=dialect) if t.kind != "whitespace"
    ]


@pytest.mark.parametrize(("dialect", "sql"), [
    ("postgres", "/* SELECT x FROM y */; SELECT x FROM y; "
     "WITH q AS (SELECT $tag$ select ' from (\n) $tag$, E'a\\' from', @name::text "
     "/* outer /* from */ inner */ FROM t -- keep )\r\nWHERE t.x <@ '{2}') SELECT * FROM q;"),
    ("sqlite", "WITH x AS(SELECT [a from b], `order by`, '@p AND', :from, $where, @and "
     "FROM `left join` -- comment\rnot terminated by CR\nWHERE [k] != 0) SELECT * FROM x;"),
    ("duckdb", "WITH a AS (FROM read_parquet('FROM --.parquet') SELECT {'and': [1, 2]}) "
     "SELECT COLUMNS('.*') FROM a ASOF LEFT JOIN b ON a.t >= b.t AND b.i = 5;"),
])
def test_lexical_invariants(dialect, sql):
    def concrete(text):
        return [(token.kind, token.text) for token in lex_sql(text, dialect=dialect)
                if token.kind != "whitespace"]

    formatted = format_sql(sql, dialect)
    assert formatted != sql
    assert concrete(formatted) == concrete(sql)  # Includes comments and their exact contents.
    assert format_sql(formatted, dialect) == formatted


def test_only_real_clause_boundaries_and_keep_newline_literal_concatenation():
    sql = ("select 'a'\r\n  'b', extract(year from t.x), case when a and b then 1 end "
           "from t where t.i between (1 + 1) and 8 and t.p")
    assert format_sql(sql) == ("select 'a'\r\n  'b', extract(year from t.x),\r\n    case\r\n"
                               "        when a and b then 1\r\n    end\r\nfrom t\r\nwhere t.i between (1 + 1) and 8\r\n    and t.p")


@pytest.mark.parametrize(("dialect", "sql"), [
    ("postgres", "SELECT 'unterminated FROM foo"),
    ("postgres", "WITH a AS (SELECT foo FROM bar"),
    ("postgres", "CREATE FUNCTION f() RETURNS int LANGUAGE SQL BEGIN ATOMIC\n"
     "SELECT a FROM t; SELECT b FROM u; END;"),
    ("postgres", "COPY t FROM STDIN;\nselect a from raw;\n\\.\n"),
    ("postgres", "SELECT 'a' /* unterminated FROM t"),
    ("postgres", r"SELECT 'a\' FROM t"),
    ("sqlite", "CREATE TRIGGER z AFTER UPDATE ON t BEGIN SELECT a FROM x; SELECT b FROM y; END;"),
    ("sqlite", "SELECT $ns::value(select a from t) FROM records"),
    ("unknown", "SELECT * FROM t"),
])
def test_uncertain_native_constructs_are_not_rewritten(dialect, sql):
    assert format_sql(sql, dialect) == sql
    profile = replace(DEFAULT_FORMATTING, keyword_case="lower", identifier_case="upper", always_as=True,
                      operator_spacing="compact", comma_placement="leading")
    assert format_sql(sql, dialect, profile) == sql


@pytest.mark.parametrize("projection", ["'$name::part(x)'", '1 as "@param(x)"', '1 /* :param(x) */'])
def test_sqlite_formats_around_parameter_lookalikes(projection):
    assert format_sql(f"select {projection} from records", "sqlite") == f"select {projection}\nfrom records"


def test_format_keeps_atomic_body_and_formats_only_the_following_query():
    body = ("/* select a from t */;\r\nCREATE FUNCTION f() RETURNS int LANGUAGE SQL BEGIN ATOMIC\r\n"
            "select 1 AS end; select a from t; END  ;\r\n")
    assert format_sql(body + "select a from t;") == body + "select a\r\nfrom t;"


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite"])
def test_profile_casing_and_explicit_aliases_are_native_span_edits(dialect):
    profile = replace(DEFAULT_FORMATTING, keyword_case="upper", alias_case="upper", identifier_case="lower",
                      type_case="lower", always_as=True)
    sql = ('SeLeCt src.Foo "Keep", cast(src.Bar as INTEGER) amount, \'Case\' note '
           'FrOm OrdErs src /* From AS */ wHeRe src.Foo>0 oRdEr By amount')
    expected = ('SELECT SRC.foo AS "Keep", CAST(SRC.bar AS integer) AS AMOUNT, \'Case\' AS NOTE'
                '\nFROM orders AS SRC /* From AS */\nWHERE SRC.foo>0\nORDER BY AMOUNT')
    assert format_sql(sql, dialect, profile) == expected
    assert format_sql(expected, dialect, profile) == expected
    assert format_sql("create table T (Value INTEGER, Body TEXT default 'DATA')", dialect, profile) == (
        "CREATE TABLE t (value integer, body text DEFAULT 'DATA')"
    )


@pytest.mark.parametrize(("dialect", "projection"), [
    ("postgres", "@Param, $1, $tag$KeEp AS\nFrOm$tag$"),
    ("duckdb", "@Param, $1, 'KeEp AS\nFrOm'"),
    ("sqlite", ":Param, $Named, @Other"),
])
def test_opt_in_styling_preserves_native_parameters_and_literals(dialect, projection):
    profile = replace(DEFAULT_FORMATTING, keyword_case="upper", identifier_case="upper", always_as=True)
    assert format_sql(f"select {projection} from Tbl", dialect, profile) == f"SELECT {projection}\nFROM TBL"


def test_profile_aligns_first_words_and_places_commas_per_list():
    alignment = replace(DEFAULT_FORMATTING, clause_alignment="right")
    sql = "select a from t where a > 0 order by a"
    expected = "    select a\n      from t\n     where a > 0\n     order by a"
    assert format_sql(sql, profile=alignment) == expected
    assert format_sql(expected, profile=alignment) == expected
    indented = replace(alignment, clause_alignment="indented", indent_size=2)
    assert format_sql(sql, profile=indented) == "select a\n  from t\n  where a > 0\n  order by a"

    profile = replace(DEFAULT_FORMATTING, comma_placement="auto", projection_wrap=4)
    sql = "select a\n , b\n , c, d from t"
    expected = "select\n    a\n    , b\n    , c\n    , d\nfrom t"
    assert format_sql(sql, profile=profile) == expected
    assert format_sql(expected, profile=profile) == expected
    trailing = replace(profile, comma_placement="trailing")
    assert format_sql(expected, profile=trailing) == "select\n    a,\n    b,\n    c,\n    d\nfrom t"
    assert format_sql("select a, -- stays here\n b from t", profile=replace(profile, comma_placement="leading")) == (
        "select a, -- stays here\n    b\nfrom t"
    )


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_case_fragment_keeps_each_branch_and_end_alias_together(dialect):
    sql = 'CASE WHEN\nx = y\nTHEN\nZ WHEN p THEN q ELSE\notherwise_value END\nAS\nfieldname'
    expected = 'CASE\n    WHEN x = y THEN Z\n    WHEN p THEN q\n    ELSE otherwise_value\nEND AS fieldname'
    assert format_sql(sql, dialect) == expected
    assert format_sql(expected, dialect) == expected
    # The formatter may lay out a draft, but must not invent a value for its empty ELSE.
    assert format_sql('CASE WHEN x = y THEN Z ELSE END AS fieldname', dialect) == (
        'CASE\n    WHEN x = y THEN Z\n    ELSE\nEND AS fieldname')
    assert format_sql('CASE WHEN p THEN 1 END', dialect) == 'CASE\n    WHEN p THEN 1\nEND'
    assert format_sql(sql, dialect, replace(DEFAULT_FORMATTING, wrap_case=False)) == sql


def test_nested_simple_case_uses_profile_indent_and_preserves_line_comments_and_literals():
    profile = replace(DEFAULT_FORMATTING, indent_size=2, keyword_case='upper')
    sql = "case code when 1 then case when flag then 'when  then' else  'low' end else 'x' end as tag"
    expected = ("CASE code\n  WHEN 1 THEN\n    CASE\n      WHEN flag THEN 'when  then'\n"
                "      ELSE 'low'\n    END\n  ELSE 'x'\nEND AS tag")
    assert format_sql(sql, profile=profile) == expected
    assert format_sql(expected, profile=profile) == expected
    guarded = "SELECT CASE WHEN p -- retain THEN\r\n    THEN 'a'\r\n'b' ELSE 'x' END -- retain AS\r\nAS c"
    output = format_sql(guarded)
    assert "WHEN p -- retain THEN\r\n    THEN 'a'\r\n'b'" in output
    assert "\r\n    END -- retain AS\r\nAS c" in output
    assert format_sql(output) == output


def test_case_aligned_to_actual_opener_with_leading_comma_and_selection():
    profile = replace(DEFAULT_FORMATTING, projection_wrap=2, comma_placement='leading')
    sql = 'SELECT x, CASE WHEN b THEN 1 ELSE 0 END AS y FROM t'
    expected = ('SELECT\n    x\n    , CASE\n          WHEN b THEN 1\n'
                '          ELSE 0\n      END AS y\nFROM t')
    assert format_sql(sql, profile=profile) == expected
    assert format_sql(expected, profile=profile) == expected

    async def exercise():
        app = DataPugApp(Session())
        async with app.run_test(size=(120, 36)) as pilot:
            editor = app.editor
            editor.load_text(sql)
            editor.focus()
            start, end = sql.index('CASE'), sql.index(' FROM')
            editor.selection = Selection((0, end), (0, start))
            await pilot.press('ctrl+shift+f')
            assert editor.text == ('SELECT x, CASE\n              WHEN b THEN 1\n'
                                   '              ELSE 0\n          END AS y FROM t')
            assert editor.selection.end == (0, start) and editor.has_focus
            await pilot.press('ctrl+z')
            assert editor.text == sql and not app.session.history

    asyncio.run(exercise())


def test_profile_wraps_expressions_and_applies_spacing_without_merging_tokens():
    profile = replace(DEFAULT_FORMATTING, wrap_case=True, predicate_break="and_or", operator_spacing="compact",
                      comma_spacing="space", parenthesis_spacing="compact", use_tabs=True,
                      wrap_joins=False, wrap_join_conditions=False, continuation_indent=2)
    sql = ("select case when n = 0 then n + 1 else n - -2 end,coalesce( n,0 ) "
           "from t join u on t.id = u.id where n between 1 and 2 and n < 9 or n > 3")
    expected = ("select\n  case\n\t  when n=0 then n+1\n\t  else n - -2\n  end, coalesce(n, 0)"
                "\nfrom t join u on t.id=u.id\nwhere n between 1 and 2\n  and n<9\n  or n>3")
    assert format_sql(sql, profile=profile) == expected
    assert format_sql(expected, profile=profile) == expected

    def concrete(text):
        return [(token.kind, token.text) for token in lex_sql(text) if token.kind != "whitespace"]
    assert concrete(expected) == concrete(sql)


def test_profile_controls_subquery_and_projection_wrapping_independently():
    sql = "with a as (select a,b from t), b as (select a,b from a) select * from (select a,b from b) q"
    profile = replace(DEFAULT_FORMATTING, wrap_ctes=False, wrap_subqueries=False, projection_wrap=0, indent_size=2)
    assert format_sql(sql, profile=profile) == (
        "with a as (select a,b\n  from t), b as (select a,b\n  from a)\nselect *\nfrom (select a,b\n  from b) q"
    )
    profile = replace(profile, wrap_ctes=True, projection_wrap=2, continuation_indent=6, use_tabs=True)
    assert format_sql("with a as (select x,y from t) select * from a", profile=profile) == (
        "with a as (\n  select\n\t\tx,\n\t\ty\n  from t\n)\nselect *\nfrom a"
    )


def test_settings_save_profiles_and_apply_current_editor_dialect(parquet_source, d1_source):
    async def exercise():
        session = Session({**load(), parquet_source.id: parquet_source, d1_source.id: d1_source})
        app = DataPugApp(session)
        async with app.run_test(size=(80, 24)) as pilot:
            original = "select 1 n from T where emp  =  123 and      this = 'that  value'"
            app.editor.load_text(original)
            app.editor.focus()
            await pilot.press("ctrl+shift+f")
            assert app.editor.text == "select 1 n\nfrom T\nwhere emp = 123\n    and this = 'that  value'"
            await pilot.press("ctrl+z")
            assert app.editor.text == original
            await pilot.press("ctrl+comma")
            settings = app.screen
            assert isinstance(settings, SettingsScreen)
            sidebar = settings.query_one("#settings-sidebar", OptionList)
            dialect = settings.query_one("#formatting-dialect", Select)
            keyword = settings.query_one("#formatting-keyword-case", Select)
            indent = settings.query_one("#formatting-indent-size", Input)
            explicit_as = settings.query_one("#formatting-always-as", Checkbox)
            auto_format = settings.query_one("#formatting-format-as-you-type", Checkbox)
            collapse = settings.query_one("#formatting-normalize-spacing", Checkbox)
            operators = settings.query_one("#formatting-operator-spacing", Select)
            options = settings.query_one("#formatting-options", VerticalScroll)
            preview = settings.query_one("#formatting-preview", QueryTextArea)
            status = settings.query_one("#formatting-status", Static)
            settings.query_one("#formatting-save", Button).active_effect_duration = 0

            def assert_aligned(*fields: Select | Input | Checkbox):
                assert dialect.parent is not None
                for field in fields:
                    assert field.parent is not None
                    label = field.parent.query_one(".format-label", Static)
                    assert label.region.x == dialect.parent.region.x
                    assert field.region.x == dialect.region.x == label.region.right + 1
                    value = field.query_one("SelectCurrent") if isinstance(field, Select) else field
                    assert value.content_region.y == label.region.y

            async def open_category(name):
                sidebar.focus()
                sidebar.highlighted = sidebar.get_option_index(name)
                await pilot.pause()
                await pilot.press("right")

            await open_category("formatting")
            assert dialect.has_focus and dialect.value == "postgres"
            assert preview.read_only and preview.region.y >= options.region.bottom
            assert preview.region.height >= 5
            assert_aligned(dialect, auto_format, keyword)
            initial_preview = preview.text
            assert initial_preview.startswith("with Recent as (")
            await pilot.resize_terminal(120, 28)
            assert preview.region.x >= options.region.right
            assert_aligned(dialect, auto_format, keyword, settings.query_one("#formatting-alias-case", Select))
            await pilot.press("tab", "space")
            assert auto_format.value and not session.formatting_profile("postgres").format_as_you_type
            await pilot.press("tab", "enter", "end", "enter")
            assert keyword.value == "upper"
            assert preview.text.startswith("WITH Recent AS (") and keyword.has_focus
            assert session.formatting_profile("postgres").keyword_case == "preserve"
            preview.scroll_to(y=4, animate=False, immediate=True)
            assert preview.scroll_y == 4
            assert explicit_as.parent is not None
            explicit_as.scroll_visible(animate=False)
            await pilot.pause()
            assert await pilot.click(explicit_as.parent.query_one(".format-label", Static))
            assert explicit_as.has_focus
            assert "a.Id AS OrderId" in preview.text
            assert preview.scroll_y == 4
            collapse.value = False
            operators.value = "space"
            await pilot.pause()
            assert "AND      a.Total < 100" in preview.text
            await pilot.resize_terminal(80, 24)
            assert await pilot.click("#formatting-save")
            assert status.content == "PostgreSQL profile saved" and session.formatting_profile("postgres").always_as
            assert app.editor.text == original and not session.history

            dialect.value = "duckdb"
            await pilot.pause()
            assert keyword.value == "preserve" and not explicit_as.value
            assert not auto_format.value and preview.dialect == "duckdb"
            assert preview.text == initial_preview
            indent.focus()
            await pilot.press("ctrl+shift+a", "0")
            assert_aligned(indent)
            assert options.scroll_y > 0 and preview.text == initial_preview
            assert await pilot.click("#formatting-save")
            assert indent.has_focus and "whole number" in str(status.content)
            assert session.formatting_profile("duckdb") == DEFAULT_FORMATTING
            await pilot.press("ctrl+shift+a", "2")
            assert "\n  select Id, Total" in preview.text
            assert await pilot.click("#formatting-save")
            assert session.formatting_profile("duckdb").indent_size == 2

            dialect.value = "sqlite"
            await pilot.pause()
            keyword.value = "lower"
            assert await pilot.click("#formatting-save")
            assert preview.dialect == "sqlite" and preview.text.endswith("\norder by OrderId;")
            assert await pilot.click("#formatting-reset")
            assert keyword.value == "preserve" and session.formatting_profile("sqlite").keyword_case == "lower"
            assert preview.text == initial_preview
            dialect.value = "postgres"
            await pilot.pause()
            assert keyword.value == "upper" and explicit_as.value
            assert auto_format.value and preview.text.startswith("WITH Recent AS (")
            assert session.source.dialect == "postgres"
            await pilot.press("escape", "escape")
            app.editor.focus()
            await pilot.press("ctrl+shift+f")
            assert app.editor.text == "SELECT 1 AS n\nFROM T\nWHERE emp = 123\n    AND      this = 'that  value'"
            await pilot.press("ctrl+z")
            assert app.editor.text == original

            await pilot.press("ctrl+comma")
            settings = app.screen
            sidebar = settings.query_one("#settings-sidebar", OptionList)
            dialect = settings.query_one("#formatting-dialect", Select)
            menu = settings.query_one("#settings-menu", OptionList)
            await open_category("sources")
            menu.highlighted = next(i for i, row in enumerate(settings.rows) if row.value == d1_source.id)
            await pilot.press("enter")
            await open_category("formatting")
            assert dialect.value == "sqlite" and session.source is d1_source
            await pilot.press("escape", "escape")
            app._open_fn(new_body="SELECT 1 AS X FROM records")
            body = app.active_sql_editor()
            body.focus()
            await pilot.press("ctrl+shift+f")
            assert body.text == "select 1 as X\nfrom records"
            assert not session.functions_for() and not session.history

        restored = Session()
        assert restored.formatting_profile("postgres").always_as
        assert restored.formatting_profile("postgres").format_as_you_type
        assert not restored.formatting_profile("postgres").normalize_spacing
        assert restored.formatting_profile("postgres").operator_spacing == "space"
        assert restored.formatting_profile("duckdb").indent_size == 2
        assert restored.formatting_profile("sqlite").keyword_case == "lower"

    asyncio.run(exercise())


def test_format_authored_dbt_selection_and_document_with_one_undo(tmp_path, parquet_source):
    from tests.test_dbt_exchange import project, put
    from tests.test_dbt_workspace import open_home, select

    root = project(tmp_path)
    path = "models/report.sql"
    header = "select emp, 'a  b' as note from {{  ref('base')  }}"
    predicate = "where emp   =   123 and      this = 'that' -- keep   this"
    cleaned = "WHERE emp = 123\n    AND this = 'that' -- keep   this"
    original = header + "\n" + predicate
    put(root, "models/base.sql", "select 1 as emp")
    put(root, path, original)

    async def exercise():
        session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path / "workspace")
        session.update_settings(formatting={"duckdb": replace(
            DEFAULT_FORMATTING, keyword_case="upper", operator_spacing="space", format_as_you_type=True)})
        app = DataPugApp(session)
        async with app.run_test(size=(155, 50)) as pilot:
            tree = await open_home(app, pilot, root)
            await select(tree, pilot, ("file", path))
            editor = app.editor
            assert editor.dbt_template and editor.text == original
            editor.focus()
            editor.selection = Selection((1, len(predicate)), (1, 0))
            await pilot.press("ctrl+shift+f")
            assert editor.text == header + "\n" + cleaned
            assert editor.selected_text == cleaned and editor.selection.end == (1, 0)
            await pilot.press("ctrl+z")
            assert editor.text == original
            editor.move_cursor(editor.document.end)
            assert await pilot.click("#format-query")
            assert editor.text == "SELECT emp, 'a  b' AS note\nFROM {{  ref('base')  }}\n" + cleaned
            await pilot.press("ctrl+z")
            assert editor.text == original
            editor.move_cursor((1, predicate.index("123") + 3))
            await pilot.press("4")
            await pilot.pause(0.55)
            assert editor.text == ("SELECT emp, 'a  b' AS note\nFROM {{  ref('base')  }}\n"
                                   + cleaned.replace("123", "1234"))
            await pilot.press("ctrl+z")
            assert editor.text == original.replace("123", "1234")

            unfinished = "select  1 from {{ ref('private_model"
            editor.load_text(unfinished)
            editor.move_cursor(editor.document.end)
            await pilot.press("x")
            await pilot.pause(0.55)
            assert editor.text == unfinished + "x"
            await pilot.press("ctrl+shift+f")
            status = str(app.query_one("#status", Static).content)
            assert "line 1" in status.lower() and "private_model" not in status
            assert editor.text == unfinished + "x" and not session.history

    asyncio.run(exercise())


def test_plain_query_formats_active_dbt_tags_but_not_literal_markers():
    async def exercise():
        app = DataPugApp(Session())
        async with app.run_test() as pilot:
            editor = app.editor
            editor.focus()
            literal = "'{{  unfinished  marker'"
            editor.load_text("select    " + literal + " as value")
            await pilot.press("ctrl+shift+f")
            assert editor.text == "select " + literal + " as value"
            template = "select    * from {{  ref('private_model')  }}"
            editor.load_text(template)
            await pilot.press("ctrl+shift+f")
            assert editor.text == "select *\nfrom {{  ref('private_model')  }}"
            assert not app.session.dbt_enabled and not app.session.history
            await pilot.press("ctrl+z")
            assert editor.text == template

    asyncio.run(exercise())


def test_tab_at_caret_uses_the_active_dialects_visual_indent_stops(parquet_source):
    async def exercise():
        session = Session({parquet_source.id: parquet_source})
        session.update_settings(intellisense=False)
        app = DataPugApp(session)
        async with app.run_test(size=(110, 36)) as pilot:
            editor = app.editor
            editor.focus()
            await pilot.press("tab", "tab")
            assert editor.text == " " * 8 and editor.cursor_location == (0, 8) and editor.has_focus
            await pilot.press("ctrl+z")
            assert editor.text == " " * 4 and editor.cursor_location == (0, 4)

            session.update_settings(formatting={"duckdb": replace(DEFAULT_FORMATTING, indent_size=6, use_tabs=True)})
            editor.load_text("\u754cx")  # One codepoint, two terminal cells before the caret.
            editor.move_cursor((0, 1))
            await pilot.press("tab")
            assert editor.text == "\u754c\t  x" and editor.cursor_location == (0, 4)
            assert editor.get_column_width(*editor.cursor_location) == 6
            await pilot.press("ctrl+z")
            assert editor.text == "\u754cx" and editor.cursor_location == (0, 1)

    asyncio.run(exercise())


@pytest.mark.parametrize('backwards', [False, True])
def test_tab_indents_a_selection_without_overwriting_it(backwards):
    async def exercise():
        session = Session()
        session.update_settings(formatting={"postgres": replace(DEFAULT_FORMATTING, use_tabs=True)})
        app = DataPugApp(session)
        async with app.run_test(size=(110, 36)) as pilot:
            editor = app.editor
            original = "SELECT\r\n  a,\r\n\tb,\r\n\r\nc\r\nFROM records"
            expected = "SELECT\r\n  \ta,\r\n\t\tb,\r\n\t\r\n\tc\r\nFROM records"
            before = Selection((5, 0), (1, 2)) if backwards else Selection((1, 2), (5, 0))
            after = Selection((5, 0), (1, 3)) if backwards else Selection((1, 3), (5, 0))
            editor.load_text(original)
            editor.focus()
            editor.selection = before
            await pilot.press("tab")
            assert editor.text == expected and editor.selection == after and editor.has_focus
            await pilot.press("ctrl+z")
            assert editor.text == original and editor.selection == before
            await pilot.press("ctrl+y")
            assert editor.text == expected and editor.selection == after and not session.history

    asyncio.run(exercise())


def test_shift_tab_dedents_selected_sql_to_dialect_stops_and_undoes_as_one_edit():
    async def exercise():
        session = Session()
        session.update_settings(intellisense=False, formatting={"postgres": replace(DEFAULT_FORMATTING, indent_size=2)})
        app = DataPugApp(session)
        async with app.run_test(size=(110, 36)) as pilot:
            editor = app.editor
            original = "SELECT\r\n      alpha,\r\n\tbeta,\r\n \t  gamma,\r\n \r\n        keep\r\nFROM records"
            expected = "SELECT\r\n    alpha,\r\n  beta,\r\n \tgamma,\r\n\r\n        keep\r\nFROM records"
            editor.load_text(original)
            editor.focus()
            before = Selection((5, 0), (1, 8))
            after = Selection((5, 0), (1, 6))
            editor.selection = before
            await pilot.press("shift+tab")
            assert editor.text == expected and editor.selection == after and editor.has_focus
            await pilot.press("ctrl+z")
            assert editor.text == original and editor.selection == before
            await pilot.press("ctrl+y")
            assert editor.text == expected and editor.selection == after
            # A caret within indentation clamps to the remaining indent; no selection is created.
            editor.move_cursor((2, 1))
            await pilot.press("shift+tab")
            assert editor.document[2] == "beta," and editor.selection == Selection.cursor((2, 0))
            await pilot.press("shift+tab", "ctrl+z")
            assert editor.text == expected and editor.selection == Selection.cursor((2, 1))
            assert not session.history

    asyncio.run(exercise())


def test_shift_tab_only_dedents_the_writable_sql_query_pane():
    async def exercise():
        app = DataPugApp(Session())
        async with app.run_test(size=(110, 36)) as pilot:
            editor = app.editor
            editor.load_text("      select 'keep   spaces'")
            editor.move_cursor(editor.document.end)
            editor.focus()
            await pilot.press("shift+tab")
            assert editor.text == "    select 'keep   spaces'" and editor.cursor_location == editor.document.end
            editor.read_only = True
            await pilot.press("tab", "shift+tab")
            assert editor.text == "    select 'keep   spaces'" and editor.has_focus
            editor.read_only = False
            app._open_fn(new_body="    select 1")
            body = app.active_sql_editor()
            body.focus()
            await pilot.press("shift+tab")
            assert body.text == "    select 1" and not body.has_focus
            assert editor.text == "    select 'keep   spaces'" and not app.session.history

    asyncio.run(exercise())


def test_format_as_you_type_debounces_real_edits_and_respects_undo():
    async def exercise():
        session = Session()
        session.update_settings(intellisense=False)
        app = DataPugApp(session)
        async with app.run_test(size=(100, 30)) as pilot:
            editor = app.editor
            sql = "select 1 from records where id="
            editor.load_text(sql)
            editor.move_cursor(editor.document.end)
            editor.focus()
            await pilot.press("1")
            await pilot.pause(0.5)
            assert editor.text == sql + "1"

            session.update_settings(formatting={"postgres": replace(
                DEFAULT_FORMATTING, format_as_you_type=True, keyword_case="upper",
            )})
            await pilot.press("left", "right")
            await pilot.pause(0.5)
            assert editor.text == sql + "1"
            await pilot.press("backspace", "2")
            assert editor.text == sql + "2"
            await pilot.pause(0.5)
            assert editor.text == "SELECT 1\nFROM records\nWHERE id=2"
            assert editor.cursor_location == editor.document.end
            await pilot.press("ctrl+z")
            await pilot.pause(0.5)
            assert editor.text == sql + "2"

            await pilot.press("backspace", "3")
            replacement = "select 2 from another_table"
            editor.load_text(replacement)
            await pilot.pause(0.5)
            assert editor.text == replacement
            editor.move_cursor(editor.document.end)
            await pilot.press("s", "ctrl+comma")
            await pilot.pause(0.5)
            assert editor.text == replacement + "s"
            await pilot.press("escape")

            app._open_fn(new_body=sql)
            body = app.active_sql_editor()
            body.move_cursor(body.document.end)
            body.focus()
            await pilot.press("4")
            await pilot.pause(0.5)
            assert body.text == "SELECT 1\nFROM records\nWHERE id=4"
            assert not session.functions_for() and not session.history

    asyncio.run(exercise())


def test_empty_undo_then_format_never_schedules_inline_ai_but_deletion_does(monkeypatch):
    async def exercise():
        session = Session()
        session.update_settings(intellisense=True, ai_completion=True)
        app = DataPugApp(session)
        async with app.run_test(size=(100, 30)) as pilot:
            editor = app.editor
            requests = []
            monkeypatch.setattr(app.palette, "request_ai", lambda *, automatic: requests.append(automatic))
            editor.load_text("select 1 from items")
            editor.move_cursor(editor.document.end)
            editor.focus()
            await pilot.pause()
            serial = editor.user_edit_serial
            await pilot.press("ctrl+z", "ctrl+shift+f")
            assert editor.text == "select 1\nfrom items"
            assert editor.user_edit_serial == serial and requests == []

            await pilot.press("delete", "backspace")
            assert editor.text == "select 1\nfrom item"
            assert editor.user_edit_serial == serial + 1 and requests == [True]
            await pilot.press("ctrl+z", "ctrl+y")
            assert editor.text == "select 1\nfrom item"
            assert editor.user_edit_serial == serial + 3 and requests == [True] * 3

    asyncio.run(exercise())


class Workspace(App):
    """No Session or source; format and find work offline on plain and SQL TextAreas."""

    CSS = "TextArea { height: 1fr; }"
    BINDINGS = [("ctrl+f", "find", "Find")]

    def compose(self) -> ComposeResult:
        yield TextArea(id="query")
        yield QueryTextArea(id="body")
        yield Input(id="other")
        yield FindBar()

    def action_find(self):
        self.query_one(FindBar).open(self.query_one("#query", TextArea))


def test_enter_carries_only_indent_to_the_left_of_the_replaced_range():
    async def exercise():
        app = Workspace()
        async with app.run_test() as pilot:
            editor = app.query_one("#body", QueryTextArea)
            editor.focus()
            sql = "select\r\n\t  first, second\r\nfrom data"
            editor.load_text(sql)
            editor.move_cursor((1, 10))
            await pilot.press("enter")
            assert editor.text == "select\r\n\t  first, \r\n\t  second\r\nfrom data"
            assert editor.cursor_location == (2, 3)
            await pilot.press("ctrl+z")
            assert editor.text == sql

            editor.selection = Selection((2, 4), (1, 2))
            await pilot.press("enter")
            assert editor.text == "select\r\n\t \r\n\t  data" and editor.cursor_location == (2, 2)
            await pilot.press("ctrl+z")
            assert editor.text == sql

    asyncio.run(exercise())


def test_enter_does_not_continue_indentation_after_semicolon():
    async def exercise():
        app = Workspace()
        async with app.run_test() as pilot:
            editor = app.query_one("#body", QueryTextArea)
            editor.focus()

            for text, col in (
                ("    SELECT 1;", 13),
                ("    SELECT 1;   ", 16),
                ("    SELECT 1; -- done", 21),
            ):
                editor.load_text(text)
                editor.move_cursor((0, col))
                await pilot.press("enter")
                assert editor.text == text + "\n"
                assert editor.cursor_location == (1, 0)

            # Semicolons inside string literals are not statement terminators.
            editor.load_text("    SELECT 'a;'")
            editor.move_cursor((0, 15))
            await pilot.press("enter")
            assert editor.text == "    SELECT 'a;'\n    "
            assert editor.cursor_location == (1, 4)

    asyncio.run(exercise())


def test_format_selected_span_is_one_undoable_edit_on_both_editors():
    async def exercise():
        app = Workspace()
        async with app.run_test() as pilot:
            for editor in app.query(TextArea):
                # A selection entirely inside a dollar body must not turn that body into SQL.
                original = "select $$select i from t$$;\nselect α from data where true;\nselect β from data;"
                editor.load_text(original)
                editor.selection = Selection((0, 9), (0, 24))
                assert not format_editor(editor, "postgres")
                editor.selection = Selection((1, len("select α from data where true;")), (1, 0))
                assert format_editor(editor, "postgres")
                assert editor.text == original.replace("α from data where", "α\nfrom data\nwhere")
                assert editor.selected_text == "select α\nfrom data\nwhere true;"
                assert editor.selection.end == (1, 0)  # Reverse selections retain their direction.
                assert not format_editor(editor, "postgres")
                editor.action_undo()
                assert editor.text == original
                editor.move_cursor((2, len("select β from data")))
                assert format_editor(editor, "postgres")
                assert editor.selection.is_empty
                assert editor.document.get_line(editor.cursor_location[0]) == "from data;"
                assert editor.cursor_location[1] == len("from data")
                editor.action_undo()
                assert editor.text == original
                original = ("with a as (select a,b,c,d,e from t),\n"
                            "b as (select all a,b,c,d,e from a)\n"
                            "select a,b,c,d,e from b;")
                editor.load_text(original)
                selected = original.splitlines()[1]
                editor.selection = Selection((1, len(selected)), (1, 0))
                assert format_editor(editor, "postgres")
                vertical = "b as (\n    select all\n        a,\n        b,\n        c,\n        d,\n        e\n    from a\n)"
                assert editor.text == original.replace(selected, vertical)
                assert editor.selected_text == vertical
                assert editor.selection.end == (1, 0)
                assert not format_editor(editor, "postgres")
                editor.action_undo()
                assert editor.text == original
                editor.load_text("select * from ")
                editor.insert("tbl", editor.document.end)
                assert format_editor(editor, "postgres")
                editor.action_undo()
                assert editor.text == "select * from tbl"
                editor.action_undo()
                assert editor.text == "select * from "
                original = "select (1)Named from t"
                profile = replace(DEFAULT_FORMATTING, always_as=True, alias_case="upper")
                editor.load_text(original)
                alias = original.index("Named")
                editor.selection = Selection((0, alias + 1), (0, alias + 4))
                assert not format_editor(editor, "postgres", profile)
                editor.move_cursor((0, alias + 2))
                assert format_editor(editor, "postgres", profile)
                assert editor.text == "select (1) AS NAMED\nfrom t"
                assert editor.cursor_location == (0, alias + len(" AS ") + 2)
                editor.action_undo()
                assert editor.text == original
                editor.read_only = True
                assert not format_editor(editor, "postgres")
            await pilot.pause()

    asyncio.run(exercise())


def test_find_literal_wrap_scroll_reveal_focus_and_retarget():
    async def exercise():
        app = Workspace()
        async with app.run_test(size=(80, 25)) as pilot:
            bar = app.query_one(FindBar)
            query, body = app.query(TextArea)
            sql = "α.foo\n" + "x\n" * 50 + "β.foo\n"
            query.load_text(sql)
            query.focus()
            await pilot.pause()
            await pilot.press("ctrl+f")
            field = bar.query_one(Input)
            assert app.focused is field
            await pilot.press(".", "f", "o", "o")
            assert query.selected_text == ".foo" and query.selection.start == (0, 1)
            await pilot.press("enter")
            assert query.selection.start == (51, 1) and query.scroll_y > 0
            await pilot.press("enter")
            assert query.selection.start == (0, 1)
            assert str(bar.query_one("#find-status", Static).content) == "Wrapped"
            await pilot.press("shift+enter")
            assert query.selection.start == (51, 1)
            field.value = "missing"
            await pilot.pause()
            assert str(bar.query_one(Static).content) == "No match"
            await pilot.press("escape")
            assert app.focused is query and not bar.display and query.text == sql

            other = app.query_one("#other", Input)
            other.focus()
            await pilot.pause()
            assert not bar.open(query) and app.focused is other
            await app.push_screen(ModalScreen())
            assert not bar.open(query, from_toolbar=True)
            app.pop_screen()
            await pilot.pause()

            seen = []
            body.load_text("select 1\nfrom a;")
            assert bar.open(body, from_toolbar=True, reveal=lambda e, a, b: seen.append((e.selected_text, a, b)))
            field.value = "from"
            await pilot.pause()
            assert seen[-1] == ("", (1, 0), (1, 4)) and body.selected_text == "from"
            bar.close()
            assert app.focused is body
            assert query.selected_text == ".foo" and body.text == "select 1\nfrom a;"

    asyncio.run(exercise())
