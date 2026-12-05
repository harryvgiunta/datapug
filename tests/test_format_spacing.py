from dataclasses import replace

import pytest

from datapug.formatting import DEFAULT_FORMATTING
from datapug.sql import lex_sql
from datapug.tui.sql_layout import format_sql, layout_edits


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite"])
def test_reported_predicate_and_spaced_projection(dialect):
    fragment = "where emp = 123 and      this = 'that'"
    expected = "where emp = 123\n    and this = 'that'"
    assert format_sql(fragment, dialect) == expected
    sql = "select \t *    from\t\tstaff " + fragment.replace(" = ", "\t  =\t ")
    formatted = "select *\nfrom staff\n" + expected
    assert format_sql(sql, dialect) == formatted
    assert format_sql(formatted, dialect) == formatted


@pytest.mark.parametrize(("dialect", "head", "indent"), [
    ("postgres", "where", 4), ("duckdb", "having", 4), ("sqlite", "on", 0),
    ("duckdb", "qualify", 4), ("postgres", "and", 4), ("sqlite", "or", 4),
])
def test_fragment_casing_uses_original_token_offsets(dialect, head, indent):
    profile = replace(DEFAULT_FORMATTING, keyword_case="upper", identifier_case="lower", predicate_break="and_or")
    prefix = "/* prior statement */;\r\n"
    sql = prefix + f'{head}  ITEM=2 or   "Keep Me"=\'KeEp   Me\''
    expected = prefix + f'{head.upper()} item=2\r\n' + " " * indent + 'OR "Keep Me"=\'KeEp   Me\''
    assert format_sql(sql, dialect, profile) == expected
    assert format_sql(expected, dialect, profile) == expected


@pytest.mark.parametrize("dialect", ["sqlite", "postgres"])
def test_unsupported_qualify_fragment_is_not_interpreted(dialect):
    fragment = "qualify  X = 3 and   Y=2"
    assert format_sql(fragment, dialect, replace(DEFAULT_FORMATTING, keyword_case="upper")) == fragment


@pytest.mark.parametrize(("options", "expected"), [
    ({}, "where f( x , y ) = 1 and z=2"),
    ({"normalize_spacing": False}, "where   f(  x  ,\t y   )  =\t 1 and   z=2"),
    ({"operator_spacing": "preserve"}, "where f( x , y )  =\t 1 and z=2"),
    ({"comma_spacing": "preserve"}, "where f( x  ,\t y ) = 1 and z=2"),
    ({"parenthesis_spacing": "preserve"}, "where f(  x , y   ) = 1 and z=2"),
    ({"normalize_spacing": False, "operator_spacing": "space", "comma_spacing": "compact",
      "parenthesis_spacing": "space"}, "where   f( x,y ) = 1 and   z = 2"),
    ({"operator_spacing": "compact", "comma_spacing": "space", "parenthesis_spacing": "compact"},
     "where f(x, y)=1 and z=2"),
])
def test_horizontal_gap_overrides(options, expected):
    sql = "where   f(  x  ,\t y   )  =\t 1 and   z=2"
    profile = replace(DEFAULT_FORMATTING, predicate_break="preserve", **options)
    assert format_sql(sql, profile=profile) == expected
    assert format_sql(expected, profile=profile) == expected


def test_breaks_only_inside_predicate_groups():
    sql = ("select (a and b), count(*) over (partition by a and b) from t join u on (a and b) "
           "where ((x between (1 + 1) and 3 and y) or not (k and l)) and f(p and q) "
           "and j in (r and s) and case when a and (b or c) then d else e end")
    expected = ("select (a and b), count(*) over (partition by a and b)\nfrom t\njoin u\n    on (a\n    and b)"
                "\nwhere ((x between (1 + 1) and 3\n    and y)\n    or not (k\n    and l))\n    and f(p and q)"
                "\n    and j in (r and s)\n    and case\n            when a and (b or c) then d\n            else e\n        end")
    profile = replace(DEFAULT_FORMATTING, predicate_break="and_or")
    assert format_sql(sql, profile=profile) == expected
    assert format_sql(expected, profile=profile) == expected


def test_parenthesized_between_operands_are_not_predicate_groups():
    sql = "where (flag between (a and b) and (c or d) and ready)"
    expected = "where (flag between (a and b) and (c or d)\n    and ready)"
    assert format_sql(sql, profile=replace(DEFAULT_FORMATTING, predicate_break="and_or")) == expected


@pytest.mark.parametrize(("dialect", "sql", "expected"), [
    ("postgres", "update   staff set x = 2 where x = 3 and   (a and b) returning a and b",
     "update staff set x=2\nwhere x=3\n    and (a\n    and b) returning a and b"),
    ("sqlite", "delete   from staff where emp = ?1 and    active=1",
     "delete from staff\nwhere emp= ?1\n    and active=1"),
    ("postgres", "insert into   t(a , b) values ( 1,  2 )", "insert into t(a, b) values (1, 2)"),
    ("duckdb", "values  ( 1 ,  2 ),( 3,4 )", "values (1, 2), (3, 4)"),
    ("sqlite", "replace into  t(a,b) values ( 1 ,  2 )", "replace into t(a, b) values (1, 2)"),
    ("duckdb", "merge into t using   u on t.x = u.x and   t.a when matched and u.b then delete",
     "merge into t using u on t.x=u.x\nand t.a when matched and u.b then delete"),
    ("postgres", "create   table t(a  int,b text)", "create table t(a int, b text)"),
])
def test_native_non_select_statements(dialect, sql, expected):
    profile = replace(DEFAULT_FORMATTING, operator_spacing="compact", comma_spacing="space", parenthesis_spacing="compact")
    assert format_sql(sql, dialect, profile) == expected
    assert format_sql(expected, dialect, profile) == expected


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite"])
def test_update_respects_saved_casing_modes(dialect):
    profile = replace(DEFAULT_FORMATTING, keyword_case="upper", identifier_case="lower", operator_spacing="space")
    sql = 'update  Staff set Qty=1 where "IsSet"=1 and   Flag=0'
    assert format_sql(sql, dialect, profile) == 'UPDATE staff SET qty = 1\nWHERE "IsSet" = 1\n    AND flag = 0'


@pytest.mark.parametrize(("dialect", "sql"), [
    ("postgres", "where   x = $1 and s = $q$  -- keep\n x  $q$ and a ->> '  key' = '  text'"),
    ("sqlite", 'where   [A  B] = ?12 and x < @Param and :Foo = $Named and `a b` = 0.25'),
    ("duckdb", "where  s = 'a'\r\n   'b' and x - -2 > .25 and a / /* keep    */ b > 2"),
    ("postgres", "values   (1e - 2, 1.e + 2, x #>> '{ k }', 1.25, x - -2, $1 + 2)"),
])
def test_spacing_preserves_native_tokens_and_comment_contents(dialect, sql):
    profile = replace(DEFAULT_FORMATTING, operator_spacing="compact", parenthesis_spacing="space", comma_spacing="compact")
    result = format_sql(sql, dialect, profile)
    assert result != sql
    assert [(t.kind, t.text) for t in lex_sql(sql, dialect=dialect) if t.kind != "whitespace"] == [
        (t.kind, t.text) for t in lex_sql(result, dialect=dialect) if t.kind != "whitespace"
    ]
    if "'a'\r\n   'b'" in sql:
        assert "'a'\r\n   'b'" in result
    assert format_sql(result, dialect, profile) == result


def test_selected_predicate_edits_stay_inside_original_offsets():
    sql = "select   1;\nwhere   BIG=2 and     SMALL=3;\nselect   2;"
    at = sql.index("and")
    end = sql.index("=3")
    profile = replace(DEFAULT_FORMATTING, keyword_case="upper", identifier_case="lower")
    edits = list(layout_edits(sql, "postgres", at, end, profile))
    assert all(at <= e.start <= e.end <= end for e in edits)
    text = sql
    for e in reversed(edits):
        text = text[:e.start] + e.replacement + text[e.end:]
    assert text == sql.replace("and     SMALL", "AND small")
