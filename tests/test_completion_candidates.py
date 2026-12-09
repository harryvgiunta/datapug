"""Candidate behavior on immutable metadata; no database, network, or UI needed."""
from dataclasses import replace
from decimal import Decimal

import pytest

from datapug.completion import engine
from datapug.completion.catalog import functions_for, keywords_for, types_for
from datapug.completion.models import Call, Context, Field, Relation
from datapug.sql import ColumnDef, FnDef, ForeignKey, RoutineDef, SchemaContext, TableDef
from datapug.tui.session import Session

pytestmark = pytest.mark.intellisense


@pytest.fixture
def schema():
    return SchemaContext((
        TableDef("users", columns=(ColumnDef("id", "integer"), ColumnDef("display_name", "text"),
                                   ColumnDef("email", "text"), ColumnDef("active", "boolean"))),
        TableDef("orders", columns=(ColumnDef("id", "integer"), ColumnDef("user_id", "integer"),
                                    ColumnDef("total", "numeric")),
                 foreign_keys=(ForeignKey(("user_id",), "users", ("id",)),)),
        TableDef("audit_log", columns=(ColumnDef("secret_payload", "text"),)),
    ))


@pytest.fixture
def composite_schema():
    return SchemaContext((
        TableDef("parent", columns=(ColumnDef("tenant_id", "integer"), ColumnDef("id", "integer"))),
        TableDef("child", columns=(ColumnDef("tenant_id", "integer"), ColumnDef("parent_id", "integer")),
                 foreign_keys=(ForeignKey(("tenant_id", "parent_id"), "parent", ("tenant_id", "id")),)),
    ))


def relation(schema, table, alias):
    definition = schema.table_by_name(table)
    fields = tuple(Field(column.name, column.type, table, column.name, column.doc, column.values)
                   for column in definition.columns)
    return Relation(table, alias, fields, table, definition.doc, projection_slots=fields)


def candidates(monkeypatch, context, schema, document="", **options):
    # Scope extraction has its own suite. These tests pin candidate contracts to
    # immutable Context snapshots, including scopes impossible to get from SQL
    # until the user finishes a partially typed statement.
    monkeypatch.setattr(engine, "analyze", lambda *args, **kwargs: context)
    return engine.complete(document, context.end, schema, **options)


def by_label(result, label):
    return next(item for item in result.items if item.label == label)


def test_qualified_component_keeps_prefix_and_replaces_suffix(monkeypatch, schema):
    context = Context(9, 21, "dis", "u", clause="select", relations=(relation(schema, "users", "u"),))
    result = candidates(monkeypatch, context, schema, "SELECT u.display_name FROM users u")
    item = by_label(result, "u.display_name")
    assert item.insert == "display_name"
    assert item.start is None and item.end is None
    assert result.context.start == 9 and result.context.end == 21
    assert all(item.kind == "column" for item in result.items)


def test_unknown_qualifier_never_falls_back_to_global_columns(monkeypatch, schema):
    context = Context(15, 15, qualifier="missing", clause="select", relations=(relation(schema, "users", "u"),))
    assert not candidates(monkeypatch, context, schema).items


def test_visible_scope_excludes_other_catalog_columns_and_tables(monkeypatch, schema):
    context = Context(7, 7, clause="select", relations=(relation(schema, "users", "u"),))
    result = candidates(monkeypatch, context, schema)
    assert not any(item.label in {"secret_payload", "orders", "audit_log"} for item in result.items)
    assert by_label(result, "display_name").kind == "column"
    assert by_label(result, "display_name").insert == "u.display_name"


def test_ambiguous_columns_always_offer_explicit_relations(monkeypatch, schema):
    context = Context(7, 9, "id", clause="select",
                      relations=(relation(schema, "users", "u"), relation(schema, "orders", "o")))
    result = candidates(monkeypatch, context, schema)
    assert by_label(result, "u.id").insert == "u.id"
    assert by_label(result, "o.id").insert == "o.id"
    assert not any(item.label == "id" for item in result.items)


def test_derived_fields_not_physical_parent_columns(monkeypatch, schema):
    derived = Relation("derived", "d", (Field("gross", "numeric", "orders", "total"),))
    context = Context(9, 9, qualifier="d", clause="select", relations=(derived,))
    result = candidates(monkeypatch, context, schema)
    assert [(item.label, item.insert) for item in result.items] == [("d.gross", "gross")]


def test_global_columns_remain_useful_before_a_source(monkeypatch, schema):
    result = candidates(monkeypatch, Context(7, 10, "dis", clause="select"), schema)
    assert "users" in by_label(result, "display_name").detail
    assert by_label(result, "display_name").insert == "users.display_name"
    bare = candidates(monkeypatch, result.context, schema, qualify_columns=False)
    assert by_label(bare, "display_name").insert == "display_name"


@pytest.mark.parametrize("token,name", [("dspnam", "display_name"), ("dn", "display_name"),
                                         ("dispaly", "display_name"), ("name", "display_name")])
def test_fuzzy_typo_and_abbreviation_matching(parquet_source, token, name):
    session = Session({parquet_source.id: parquet_source})
    assert session.run('CREATE VIEW users AS SELECT label AS display_name, id FROM data', record=False).ok
    draft = 'SELECT u.' + token + ' FROM users u ORDER BY id'
    result = engine.complete(draft, len('SELECT u.' + token), session.schema, dialect=session.dialect)
    assert [item.label for item in result.items] == ['u.' + name]
    accepted = apply_completion(result, draft, result.items[0])
    assert accepted == 'SELECT u.display_name FROM users u ORDER BY id'
    assert session.run(accepted, record=False).rows == [['alpha'], ['beta'], [None]]


def test_exact_and_scope_match_precede_history(monkeypatch, schema):
    inner = Relation("inner", "i", (Field("name", "text", "users", "name"), Field("names", "text")))
    outer = Relation("outer", "o", (Field("name_old", "text", "orders", "name_old"),), outer=True)
    context = Context(7, 11, "name", clause="select", relations=(inner, outer))
    usage = {("column", "orders", "name_old"): 0, ("column", "users", "name"): 99}
    items = candidates(monkeypatch, context, schema, usage=usage).items
    assert [item.label for item in items[:3]] == ["name", "names", "name_old"]


def test_successful_source_usage_breaks_equal_match_ties(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    assert session.run('CREATE VIEW metrics AS SELECT id AS amount, label AS active FROM data', record=False).ok
    document = 'SELECT m.a FROM metrics m ORDER BY amount'
    for name, expected in [('amount', [[1], [2], [3]]), ('active', [['alpha'], ['beta'], [None]])]:
        assert session.run(f'SELECT {name} FROM metrics').ok
        result = engine.complete(document, len('SELECT m.a'), session.schema, dialect=session.dialect,
                                 usage=session.completion_usage())
        assert result.items[0].label == 'm.' + name
        assert session.run(apply_completion(result, document, result.items[0]), record=False).rows == expected


def test_results_bounded_with_large_scoped_snapshot(monkeypatch):
    scope = Relation("wide", "w", tuple(Field(f"column_{index:05}") for index in range(3000)))
    result = candidates(monkeypatch, Context(7, 8, "c", clause="select", relations=(scope,)), SchemaContext())
    assert len(result.items) == 80
    assert result.items[0].label == "column_00000"


def test_relation_positions_exclude_scalar_functions_and_columns(monkeypatch, schema):
    result = candidates(monkeypatch, Context(14, 14, clause="from"), schema)
    assert not any(item.kind == "column" or item.label in {"lower", "sum"} for item in result.items)
    assert by_label(result, "users").kind == "table"
    assert by_label(result, "generate_series").kind == "function"


def test_schema_qualification_replaces_component_only(monkeypatch):
    schema = SchemaContext((TableDef('"Sales Data"."Order Items"'), TableDef("public.other")))
    context = Context(25, 29, "Ord", '"Sales Data"', quote='"', clause="from")
    item = by_label(candidates(monkeypatch, context, schema), "Order Items")
    assert item.insert == '"Order Items" AS oi'
    assert not any(item.label == "other" for item in candidates(monkeypatch, context, schema).items)


@pytest.mark.parametrize("quote,expected", [('"', '"select"'), ("`", "`select`"), ("[", "[select]")])
def test_identifier_quote_style_preserved(monkeypatch, quote, expected):
    scope = Relation("r", "r", (Field("select"),))
    context = Context(7, 10, "sel", quote=quote, clause="select", relations=(scope,))
    assert by_label(candidates(monkeypatch, context, SchemaContext()), "select").insert == "r." + expected
    assert by_label(candidates(monkeypatch, context, SchemaContext(), qualify_columns=False), "select").insert == expected


def test_alias_insertions_avoid_collisions_and_existing_suffix(monkeypatch, schema):
    context = Context(14, 16, "us", clause="from", identifiers=("u", "u2"))
    result = candidates(monkeypatch, context, schema, "SELECT * FROM us")
    assert by_label(result, "users").insert == "users AS u3"
    result = candidates(monkeypatch, context, schema, "SELECT * FROM us AS chosen")
    assert by_label(result, "users").insert == "users"


def test_cte_relation_candidates(monkeypatch, schema):
    cte = Relation("recent", "recent", (Field("total", "numeric"),))
    result = candidates(monkeypatch, Context(14, 16, "re", clause="from", ctes=(cte,)), schema)
    assert by_label(result, "recent").kind == "cte"


def test_mismatched_key_arity_does_not_generate_a_partial_join(composite_schema):
    parent, child = composite_schema.tables
    malformed = ForeignKey(("tenant_id", "parent_id"), "parent", ("id",))
    schema = replace(composite_schema, tables=(parent, replace(child, foreign_keys=(malformed,))))
    result, _ = complete_marked("SELECT * FROM parent p JOIN child c ON |", schema)
    assert not any(item.kind == "join" for item in result.items)


def test_using_offers_only_shared_unused_columns(monkeypatch, schema):
    left, right = relation(schema, "users", "u"), relation(schema, "orders", "o")
    context = Context(50, 50, clause="using", relations=(left, right), join_target=right, join_left=(left,))
    assert [item.label for item in candidates(monkeypatch, context, schema).items] == ["id"]
    assert not candidates(monkeypatch, replace(context, used_columns=("id",)), schema).items


def test_qualified_star_expands_ordered_visible_fields_and_whole_span(monkeypatch, schema):
    document = "SELECT u.* FROM users u"
    context = Context(9, 10, "*", "u", clause="select", relations=(relation(schema, "users", "u"),), editable_star=True)
    item = candidates(monkeypatch, context, schema, document).items[0]
    assert item.start == 7 and item.end == 10
    assert item.insert == "u.id, u.display_name, u.email, u.active"
    assert document[:item.start] + item.insert + document[item.end:] == (
        "SELECT u.id, u.display_name, u.email, u.active FROM users u")


def test_bare_star_qualifies_ambiguous_fields_and_excludes_outer(monkeypatch, schema):
    context = Context(7, 8, "*", clause="select", relations=(relation(schema, "users", "u"),
                      relation(schema, "orders", "o"), Relation("outer", "x", (Field("hidden"),), outer=True)),
                      editable_star=True)
    item = candidates(monkeypatch, context, schema, "SELECT *").items[0]
    assert "u.id" in item.insert and "o.id" in item.insert
    assert "hidden" not in item.insert


def test_insert_missing_columns_and_update_assignments(monkeypatch, schema):
    context = Context(19, 19, clause="insert_columns", relations=(relation(schema, "users", "users"),),
                      used_columns=("id", "email"))
    result = candidates(monkeypatch, context, schema)
    assert by_label(result, "All missing columns").insert == "display_name, active"
    assert not any(item.label in {"id", "email"} for item in result.items)
    result = candidates(monkeypatch, replace(context, clause="update_set", token="dis"), schema)
    assert by_label(result, "display_name =").insert == "display_name = "


@pytest.mark.parametrize("clause", ["group", "order"])
def test_group_order_output_aliases(monkeypatch, schema, clause):
    context = Context(50, 53, "gro", clause=clause, relations=(relation(schema, "orders", "o"),),
                      outputs=(Field("gross", "numeric"),))
    assert by_label(candidates(monkeypatch, context, schema), "gross").kind == "alias"


def test_routine_overload_signature_and_argument_type_priority(monkeypatch, schema):
    routines = (RoutineDef("app.score", ("value text",), "integer", "Text score", parameter_types=("text",)),
                RoutineDef("app.score", ("value text", "weight numeric"), "numeric", "Weighted score",
                           parameter_types=("text", "numeric")))
    schema = replace(schema, routines=routines)
    scope = Relation("r", "r", (Field("aaa_text", "text"), Field("zzz_amount", "numeric")))
    context = Context(20, 20, clause="select", relations=(scope,), call=Call("app.score", 1))
    result = candidates(monkeypatch, context, schema)
    assert result.signature.active_parameter == 1
    assert result.signature.return_type == "numeric"
    assert result.signature.documentation == "Weighted score"
    assert result.items[0].label == "zzz_amount"
    assert by_label(result, "aaa_text")  # type relevance is not a validity filter


def test_variadic_active_argument_stays_on_variadic_parameter(monkeypatch):
    schema = SchemaContext(routines=(RoutineDef("many", ("value text",), "text", variadic=True,
                                              parameter_types=("text",)),))
    result = candidates(monkeypatch, Context(10, 10, clause="select", call=Call("many", 4)), schema)
    assert result.signature.active_parameter == 0


def test_signature_survives_no_matching_candidates(monkeypatch, schema):
    context = Context(13, 20, "zzzzzzz", clause="select", call=Call("lower", 0))
    result = candidates(monkeypatch, context, schema)
    assert not result.items
    assert result.signature.active_parameter == 0


def test_existing_call_parenthesis_not_duplicated(monkeypatch, schema):
    context = Context(7, 12, "low", clause="select")
    item = by_label(candidates(monkeypatch, context, schema, "SELECT lower(name)"), "lower")
    assert item.insert == "lower(" and item.cursor_back == 0
    assert item.end == len("SELECT lower(")
    assert "SELECT lower(name)"[:7] + item.insert + "SELECT lower(name)"[item.end:] == "SELECT lower(name)"


def test_saved_relation_function_uses_native_call_and_signature(monkeypatch):
    schema = SchemaContext(fns=(FnDef("recent", ("days",), "SELECT 1", "Recent rows"),))
    item = by_label(candidates(monkeypatch, Context(14, 16, "re", clause="from"), schema), "recent")
    assert item.insert == "recent()" and item.cursor_back == 1
    signature = candidates(monkeypatch, Context(20, 20, clause="from", call=Call("recent", 0)), schema).signature
    assert signature.parameters == ("days",)


def test_native_catalog_dialect_separation():
    postgres = {routine.name for routine in functions_for("postgres")}
    sqlite = {routine.name for routine in functions_for("d1")}
    duckdb = {routine.name for routine in functions_for("duckdb")}
    assert "jsonb_build_object" in postgres and "jsonb_build_object" not in sqlite | duckdb
    assert "julianday" in sqlite and "julianday" not in postgres | duckdb
    assert "read_parquet" in duckdb and "read_parquet" not in postgres | sqlite
    assert "QUALIFY" in keywords_for("duckdb") and "QUALIFY" not in keywords_for("postgres")
    assert "PRAGMA" in keywords_for("d1") and "PRAGMA" not in keywords_for("postgres")
    assert "jsonb" in types_for("postgres") and "jsonb" not in types_for("duckdb")


def test_cast_context_offers_native_types_not_columns(monkeypatch, schema):
    result = candidates(monkeypatch, Context(15, 18, "jso", clause="type"), schema)
    assert by_label(result, "jsonb").kind == "type"
    assert all(item.kind == "type" for item in result.items)
    result = candidates(monkeypatch, Context(15, 18, "jso", clause="type"), schema, dialect="d1")
    assert not result.items


def test_predicate_values_are_cache_only_and_safely_quoted(monkeypatch, schema):
    accesses = []

    def cache(table, column):
        accesses.append((table, column))
        return (["O'Reilly", "Other"], False)

    field = Field("display_name", "text", "users", "display_name")
    context = Context(30, 33, "O", clause="where", literal=True, blocked=True,
                      value_field=field, value_prefix="O")
    result = candidates(monkeypatch, context, schema, values=cache)
    assert accesses == [("users", "display_name")]
    assert by_label(result, "'O''Reilly'").insert == "'O''Reilly'"
    assert all(item.kind == "value" for item in result.items)


def test_enum_values_null_booleans_numbers_and_unsafe_objects(monkeypatch):
    field = Field("status", values=(None, True, 12, Decimal("2.50"), float("nan"), "bad\x00text", object()))
    context = Context(30, 30, clause="where", value_field=field)
    result = candidates(monkeypatch, context, SchemaContext())
    literals = {item.insert for item in result.items if item.kind == "value"}
    assert literals == {"NULL", "TRUE", "12", "2.50"}


@pytest.mark.parametrize("dialect,expected", [("postgres", "E'C:\\\\tmp'"),
                                               ("d1", "'C:\\tmp'"), ("duckdb", "'C:\\tmp'")])
def test_value_backslashes_remain_literal(monkeypatch, dialect, expected):
    context = Context(10, 10, clause="where", literal=True, value_field=Field("path", values=("C:\\tmp",)))
    result = candidates(monkeypatch, context, SchemaContext(), dialect=dialect)
    assert result.items[0].insert == expected


def test_blocked_comments_never_consult_cache(monkeypatch, schema):
    def forbidden(*args):
        raise AssertionError("Comment completion must not read values")

    assert not candidates(monkeypatch, Context(10, 10, blocked=True), schema, values=forbidden).items


def test_context_snippets_and_parameters(monkeypatch, schema):
    result = candidates(monkeypatch, Context(7, 10, "cas", clause="select"), schema)
    item = by_label(result, "CASE WHEN")
    assert item.insert[:len(item.insert) - item.cursor_back] == "CASE WHEN "
    result = candidates(monkeypatch, Context(7, 10, "@mi", clause="select"), schema,
                        parameters=("minimum", "maximum"))
    assert [(item.label, item.insert) for item in result.items] == [("@minimum", "@minimum")]


def test_end_to_end_mid_token_and_source_scope(schema):
    document = "SELECT u.display_name FROM users u"
    result = engine.complete(document, len("SELECT u.dis"), schema)
    item = by_label(result, "u.display_name")
    start = result.context.start if item.start is None else item.start
    end = result.context.end if item.end is None else item.end
    assert document[:start] + item.insert + document[end:] == document
    assert not any("secret_payload" in item.label for item in result.items)


def test_end_to_end_cte_output_and_native_function_help(schema):
    document = "WITH q AS (SELECT total AS gross FROM orders) SELECT q.gr FROM q"
    result = engine.complete(document, document.index("q.gr") + 4, schema)
    item = by_label(result, "q.gross")
    assert apply_completion(result, document, item) == "WITH q AS (SELECT total AS gross FROM orders) SELECT q.gross FROM q"
    result = engine.complete("SELECT lower(", len("SELECT lower("), schema)
    assert result.signature and result.signature.active_parameter == 0


def test_discovered_catalog_controls_function_availability(monkeypatch):
    schema = SchemaContext(routines=(RoutineDef("app.available", ("value text",), "text"),))
    result = candidates(monkeypatch, Context(7, 7, clause="select"), schema)
    assert by_label(result, "app.available").kind == "function"
    assert not any(item.kind == "function" and item.label == "lower" for item in result.items)


def test_source_function_usage_uses_native_unqualified_history_key(monkeypatch):
    schema = SchemaContext(routines=(RoutineDef("pg_catalog.alpha"), RoutineDef("pg_catalog.another")))
    result = candidates(monkeypatch, Context(7, 8, "a", clause="select"), schema,
                        usage={("function", "", "another"): 0})
    assert result.items[0].label == "another"


def test_call_and_alias_suffixes_ignore_comments(monkeypatch, schema):
    context = Context(7, 12, "low", clause="select")
    result = candidates(monkeypatch, context, schema, "SELECT lower /* nested /* note */ */ (name)")
    item = by_label(result, "lower")
    assert item.insert == "lower /* nested /* note */ */ ("
    assert item.end == len("SELECT lower /* nested /* note */ */ (")
    assert item.cursor_back == 0
    context = Context(14, 16, "us", clause="from")
    result = candidates(monkeypatch, context, schema, "SELECT * FROM us /* note */ AS u")
    assert by_label(result, "users").insert == "users"


def test_quoted_identifier_has_no_bare_keywords(monkeypatch, schema):
    context = Context(7, 10, "sel", quote='"', clause="select",
                      relations=(Relation("r", "r", (Field("select"),)),))
    result = candidates(monkeypatch, context, schema)
    assert by_label(result, "select").insert == 'r."select"'
    assert not any(item.kind in {"keyword", "snippet"} for item in result.items)


def test_fk_join_on_after_target_and_projection_list(monkeypatch, schema):
    users, orders = relation(schema, "users", "u"), relation(schema, "orders", "o")
    context = Context(40, 40, clause="after_join", relations=(users, orders), join_target=orders, join_left=(users,))
    result = candidates(monkeypatch, context, schema)
    assert by_label(result, "ON o.user_id = u.id").insert == "ON o.user_id = u.id"
    context = Context(7, 7, clause="select", relations=(users,))
    result = candidates(monkeypatch, context, schema)
    assert by_label(result, "u.* columns").insert == "u.id, u.display_name, u.email, u.active"


def test_native_expression_help_survives_populated_routine_catalog(monkeypatch):
    schema = SchemaContext(routines=(RoutineDef("pg_catalog.lower", ("text text",), "text"),))
    context = Context(7, 10, "coa", clause="select")
    assert by_label(candidates(monkeypatch, context, schema), "coalesce").insert == "coalesce()"
    context = Context(20, 20, clause="type", call=Call("cast", 1))
    result = candidates(monkeypatch, context, schema)
    assert result.signature.active_parameter == 1
    context = Context(15, 15, clause="select", call=Call("extract", 0))
    result = candidates(monkeypatch, context, schema)
    assert by_label(result, "YEAR").insert == "YEAR"


def test_extract_uses_native_syntax_not_function_commas(monkeypatch, schema):
    result = candidates(monkeypatch, Context(7, 10, "ext", clause="select"), schema)
    item = by_label(result, "EXTRACT")
    assert item.insert == "EXTRACT( FROM )"
    assert item.insert[:len(item.insert) - item.cursor_back] == "EXTRACT("
    result = candidates(monkeypatch, Context(7, 10, "ext", clause="select"), schema, dialect="d1")
    assert not any(item.label == "EXTRACT" for item in result.items)


def test_native_procedures_are_only_offered_after_call(monkeypatch):
    schema = SchemaContext(routines=(RoutineDef("refresh_data", ("tenant integer",), kind="procedure",
                                                parameter_types=("integer",)),
                                    RoutineDef("lookup", ("key integer",), "text")))
    result = candidates(monkeypatch, Context(5, 5, clause="call"), schema)
    assert [item.label for item in result.items] == ["refresh_data"]
    result = candidates(monkeypatch, Context(7, 7, clause="select"), schema)
    assert not any(item.label == "refresh_data" for item in result.items)
    result = candidates(monkeypatch, Context(18, 18, clause="call", call=Call("refresh_data", 0)), schema)
    assert by_label(result, "0").insert == "0"
    assert not any(item.kind == "function" for item in result.items)
    assert result.signature.parameters == ("tenant integer",)


def test_table_function_arguments_offer_expressions_not_relations(monkeypatch, schema):
    context = Context(30, 30, clause="from", call=Call("generate_series", 0))
    result = candidates(monkeypatch, context, schema)
    assert by_label(result, "0").insert == "0"
    assert not any(item.kind == "function" for item in result.items)
    assert not any(item.kind == "table" for item in result.items)
    assert not any(item.label == "GROUP BY" for item in result.items)


def test_interval_is_not_mistaken_for_integer_type(monkeypatch):
    schema = SchemaContext(routines=(RoutineDef("elapsed", ("duration interval",), "numeric",
                                              parameter_types=("interval",)),))
    fields = Relation("r", "r", (Field("aaa_number", "integer"), Field("zzz_duration", "interval")))
    context = Context(15, 15, clause="select", relations=(fields,), call=Call("elapsed", 0))
    assert candidates(monkeypatch, context, schema).items[0].label == "zzz_duration"


def test_prefix_matches_suppress_typo_noise(monkeypatch, schema):
    result = candidates(monkeypatch, Context(0, 3, "SEL", clause="statement"), schema)
    assert result.items[0].label == "SELECT"
    assert by_label(result, "SELECT FROM").kind == "snippet"
    assert not any(item.label == "DELETE" for item in result.items)
    result = candidates(monkeypatch, Context(7, 10, "sub", clause="select"), schema)
    assert by_label(result, "substr")
    assert not any(item.label.casefold() == "sum" for item in result.items)
    result = candidates(monkeypatch, Context(7, 10, "@mi", clause="select"), schema,
                        parameters=("minimum", "maximum"))
    assert [item.label for item in result.items] == ["@minimum"]


def test_typo_matches_remain_available_without_stronger_candidates(monkeypatch, schema):
    context = Context(7, 14, "dispaly", clause="select", relations=(relation(schema, "users", "u"),))
    assert by_label(candidates(monkeypatch, context, schema), "display_name")


def test_empty_statement_only_offers_statement_syntax(monkeypatch, schema):
    result = candidates(monkeypatch, Context(0, 0, clause="statement"), schema)
    assert by_label(result, "SELECT").kind == "keyword"
    assert all(item.kind in {"keyword", "snippet"} for item in result.items)
    assert not any(item.label in {"display_name", "lower", "COUNT(*)", "CAST", "CASE WHEN"}
                   for item in result.items)


@pytest.mark.parametrize("namespace,dialect", [("pg_catalog", "postgres"), ("main", "duckdb")])
def test_implicit_native_routines_have_bare_labels_with_provenance(monkeypatch, namespace, dialect):
    full_name = f'"{namespace}"."lower"'
    schema = SchemaContext(default_schema=namespace,
                           routines=(RoutineDef(full_name, ("text text",), "text"),))
    result = candidates(monkeypatch, Context(7, 10, "low", clause="select"), schema, dialect=dialect)
    item = by_label(result, "lower")
    assert item.insert == "lower()"
    assert full_name in item.detail


def test_ambiguous_native_routine_names_stay_qualified(monkeypatch):
    schema = SchemaContext(default_schema="public", routines=(RoutineDef("pg_catalog.lower"),
                                                             RoutineDef("public.lower")))
    result = candidates(monkeypatch, Context(7, 10, "low", clause="select"), schema)
    assert by_label(result, "pg_catalog.lower").insert == "pg_catalog.lower()"
    assert by_label(result, "public.lower").insert == "public.lower()"
    assert not any(item.label == "lower" for item in result.items)


def test_native_relation_call_cannot_accidentally_select_saved_template(monkeypatch):
    schema = SchemaContext(default_schema="public", fns=(FnDef("report", (), "SELECT 1"),),
                           routines=(RoutineDef("public.report", kind="table"),))
    result = candidates(monkeypatch, Context(14, 17, "rep", clause="from"), schema)
    assert by_label(result, "public.report").insert == "public.report()"
    assert by_label(result, "report").insert == "report()"


@pytest.mark.parametrize("document", [
    "SELECT count(*) FROM users", "SELECT id * 2 FROM users",
    "SELECT * EXCLUDE (id) FROM users", "SELECT u.* REPLACE (0 AS id) FROM users u",
])
def test_nonprojection_stars_do_not_offer_invalid_column_expansion(schema, document):
    result = engine.complete(document, document.index("*") + 1, schema, dialect="duckdb")
    assert not any(item.kind == "expansion" for item in result.items)


@pytest.mark.parametrize("sources", ["users u JOIN orders o USING (id)", "users u NATURAL JOIN orders o",
                                     "users u CROSS JOIN missing", "users u, (orders JOIN audit_log ON true)"])
def test_bare_star_requires_complete_unmerged_inputs(schema, sources):
    result, _ = complete_marked(f"SELECT *| FROM {sources}", schema)
    assert not any(item.kind == "expansion" for item in result.items)
    result, _ = complete_marked(f"SELECT u.*| FROM {sources}", schema)
    assert by_label(result, "Expand u.*").insert == "u.id, u.display_name, u.email, u.active"


@pytest.mark.parametrize("body", ["SELECT * FROM users JOIN orders USING (id)",
                                  "SELECT u.*, m.* FROM users u, missing m",
                                  "SELECT display_name, 1 FROM users",
                                  "SELECT display_name, display_name FROM users"])
def test_partial_or_unaddressable_cte_still_suggests_named_columns(schema, body):
    result, _ = complete_marked(f"WITH c AS ({body}) SELECT c.*| FROM c", schema)
    assert not any(item.kind == "expansion" for item in result.items)
    result, _ = complete_marked(f"WITH c AS ({body}) SELECT c.di| FROM c", schema)
    assert by_label(result, "c.display_name").insert.rstrip() == "display_name"


@pytest.mark.parametrize("body", ["SELECT display_name FROM users UNION ALL BY NAME SELECT active FROM users",
                                  "SELECT CAST(id AS VARCHAR) FROM users"])
def test_duckdb_unproven_names_or_width_cannot_rewrite_star(schema, body):
    result, _ = complete_marked(f"WITH c AS ({body}) SELECT c.*| FROM c", schema, dialect="duckdb")
    assert not any(item.kind == "expansion" for item in result.items)


def test_distinct_on_projection_star_keeps_expansion(schema):
    document = "SELECT DISTINCT ON (id) * FROM users"
    result = engine.complete(document, document.index("*") + 1, schema, dialect="postgres")
    item = next(item for item in result.items if item.kind == "expansion")
    assert "display_name" in item.insert and "email" in item.insert


@pytest.mark.parametrize("operator", ["IS DISTINCT FROM", "IS NOT DISTINCT FROM"])
def test_null_safe_comparisons_keep_expression_scope(schema, operator):
    document = f"SELECT * FROM users u WHERE u.email {operator} u.dis"
    result = engine.complete(document, len(document), schema, dialect="postgres")
    assert result.context.clause == "where"
    assert any(item.label == "u.display_name" for item in result.items)
    assert not any(item.kind == "table" for item in result.items)


def complete_marked(marked, schema, **options):
    offset = marked.index("|")
    document = marked.replace("|", "", 1)
    return engine.complete(document, offset, schema, **options), document


def apply_completion(result, document, item):
    start = result.context.start if item.start is None else item.start
    end = result.context.end if item.end is None else item.end
    return document[:start] + item.insert + document[end:]


@pytest.mark.parametrize("lead", ["", "SELECT * FROM ", "SELECT * FROM public.teams t JOIN ", "INSERT INTO "])
def test_schema_prefix_precedes_table_prefix_and_narrows_catalog(lead):
    schema = SchemaContext((
        TableDef("hrdw.recruiter", foreign_keys=(ForeignKey(("team_id",), "public.teams", ("id",)),)),
        TableDef("hrdw.recrueter"),
        TableDef("public.teams"),
        TableDef("recruiting.applications"),
        TableDef("recruiting.candidates"),
    ))
    result, document = complete_marked(lead + "recrui|", schema, usage={("dataset", "", "hrdw.recruiter"): 0})
    first = result.items[0]
    assert (first.kind, first.label) == ("schema", "recruiting.")
    assert any(item.kind == "table" and item.table == "hrdw.recruiter" for item in result.items)
    assert not any(item.table == "hrdw.recrueter" for item in result.items)
    qualified = apply_completion(result, document, first)
    assert qualified == lead + "recruiting."
    narrowed = engine.complete(qualified, len(qualified), schema)
    assert {item.table for item in narrowed.items} == {"recruiting.applications", "recruiting.candidates"}


def test_schema_prefix_keeps_statement_keyword_priority():
    schema = SchemaContext((TableDef("selection.events"), TableDef("archive.selector")))
    result, _ = complete_marked("sel|", schema)
    assert (result.items[0].kind, result.items[0].label) == ("keyword", "SELECT")
    assert any(item.kind == "schema" and item.label == "selection." for item in result.items)


@pytest.mark.parametrize("marked,table", [
    ('SELECT * FROM "Recruit|" AS chosen', '"Recruit"'),
    ('SELECT * FROM "Recruiting"."Open Roles|" AS chosen', '"Recruiting"."Open Roles"'),
])
def test_schema_prefix_keeps_exact_quoted_relations(marked, table):
    schema = SchemaContext((TableDef('"Recruit"'), TableDef('"Recruiting"."Open Roles"'),
                            TableDef('archive."Open Roles"')))
    result, document = complete_marked(marked, schema)
    assert result.items[0].table == table
    assert apply_completion(result, document, result.items[0]) == document


@pytest.mark.parametrize("marked,insert", [
    ("SELECT * FROM us|", "users AS u"),
    ("SELECT * FROM users u JOIN us|", "users AS u2"),
    ("SELECT * FROM users u JOIN us| JOIN users u2 ON true", "users AS u3"),
    ('SELECT * FROM "us|ers"', '"users" AS u'),
    ("SELECT * FROM us| AS chosen", "users"),
    ("SELECT * FROM us| /* note */ chosen", "users"),
    ("SELECT * FROM users u, us|", "users AS u2"),
])
def test_primary_table_acceptance_autoaliases_only_when_needed(schema, marked, insert):
    result, document = complete_marked(marked, schema)
    item = by_label(result, "users")
    assert item.insert == insert
    assert apply_completion(result, document, item).endswith(document[result.context.end:])
    assert sum(item.kind == "table" and item.table == "users" for item in result.items) == 1


@pytest.mark.parametrize("prefix", ["INSERT INTO", "UPDATE", "DELETE FROM", "ALTER TABLE", "DROP TABLE", "CREATE TABLE",
                                    "WITH q AS (SELECT 1) DELETE FROM"])
def test_write_and_ddl_targets_never_gain_aliases(schema, prefix):
    result, _ = complete_marked(prefix + " us|", schema)
    assert by_label(result, "users").insert == "users"


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "d1"])
@pytest.mark.parametrize("marked", [
    "SELECT * FROM users u inn|",
    "SELECT * FROM users u JOIN orders o ON o.user_id = u.id inn|",
])
def test_inner_join_prefix_wins_at_real_clause_transitions(schema, dialect, marked):
    result, document = complete_marked(marked, schema, dialect=dialect)
    assert result.items[0].label == "INNER JOIN"
    assert apply_completion(result, document, result.items[0]).endswith("INNER JOIN ")
    assert not any(item.label == "unnest" for item in result.items)


@pytest.mark.parametrize("prefix", ["", "O", "ON"])
def test_foreign_key_predicate_is_discoverable_while_typing_on(schema, prefix):
    result, document = complete_marked("SELECT * FROM users u JOIN orders o " + prefix + "|", schema)
    item = by_label(result, "ON o.user_id = u.id")
    assert result.items[0] == item
    assert apply_completion(result, document, item) == "SELECT * FROM users u JOIN orders o ON o.user_id = u.id"


@pytest.mark.parametrize("suffix,reference", [("", "o"), (" /* alias */ AS chosen", "chosen")])
def test_joined_table_completion_includes_native_fk_edit(schema, suffix, reference):
    result, document = complete_marked("SELECT * FROM users u JOIN ord|" + suffix, schema)
    item = by_label(result, "orders ON " + reference + ".user_id = u.id")
    expected = "orders AS o" if not suffix else "orders" + suffix
    assert apply_completion(result, document, item) == "SELECT * FROM users u JOIN " + expected + " ON " + reference + ".user_id = u.id"


@pytest.mark.parametrize("reverse", [False, True])
def test_real_composite_join_preserves_every_pair_and_actual_alias(reverse, composite_schema):
    schema = composite_schema
    sources = 'child "Child" JOIN parent p' if reverse else 'parent p JOIN child "Child"'
    result, document = complete_marked("SELECT * FROM " + sources + " ON |", schema)
    joins = [item for item in result.items if item.kind == "join"]
    assert len(joins) == 1
    assert joins[0].insert == '"Child".tenant_id = p.tenant_id AND "Child".parent_id = p.id'
    assert apply_completion(result, document, joins[0]).endswith("ON " + joins[0].insert)
    incomplete = replace(schema, tables=(replace(schema.tables[0], columns=(ColumnDef("id", "integer"),)), schema.tables[1]))
    result, _ = complete_marked("SELECT * FROM " + sources + " ON |", incomplete)
    assert not any(item.kind == "join" for item in result.items)


@pytest.mark.parametrize("reverse", [False, True])
def test_wrapped_composite_join_uses_exported_names_in_both_directions(composite_schema, reverse):
    prefix = "WITH p(ignored, tenant, key) AS (SELECT 1, tenant_id, id FROM parent) SELECT * FROM "
    child = '(SELECT parent_id AS "Parent Key", tenant_id AS account FROM child) "Child"'
    sources = f'{child} JOIN p x' if reverse else f'p x JOIN {child}'
    result, document = complete_marked(prefix + sources + " ON |", composite_schema)
    expected = '"Child".account = x.tenant AND "Child"."Parent Key" = x."key"'
    joins = [item for item in result.items if item.kind == "join"]
    assert [item.insert for item in joins] == [expected]
    assert apply_completion(result, document, joins[0]) == prefix + sources + " ON " + expected


def test_table_choice_maps_its_fk_to_a_cte_key(schema):
    prefix = "WITH q(customer_key) AS (SELECT id FROM users) SELECT * FROM q a JOIN "
    result, document = complete_marked(prefix + "ord|", schema)
    item = by_label(result, "orders ON o.user_id = a.customer_key")
    assert apply_completion(result, document, item) == prefix + "orders AS o ON o.user_id = a.customer_key"


@pytest.mark.parametrize("declaration", [
    "p AS (SELECT id FROM parent)",
    "p AS (SELECT tenant_id AS k, id AS k FROM parent)",
    "p AS (SELECT tenant_id, CAST(id AS bigint) AS id FROM parent)",
    "p AS (SELECT tenant_id, id FROM parent UNION ALL SELECT tenant_id, parent_id FROM child)",
    "p AS (SELECT a.tenant_id, b.id FROM parent a CROSS JOIN parent b)",
    "x AS (SELECT tenant_id, id FROM parent), p AS (SELECT a.tenant_id, b.id FROM x a CROSS JOIN x b)",
])
def test_wrapped_join_does_not_guess_a_partial_or_ambiguous_key(composite_schema, declaration):
    result, _ = complete_marked(f"WITH {declaration} SELECT * FROM p JOIN child c ON |", composite_schema)
    assert not any(item.kind == "join" for item in result.items)


def test_unaliased_derived_relation_does_not_offer_an_unaddressable_key(schema):
    result, _ = complete_marked("SELECT * FROM users u JOIN (SELECT user_id FROM orders) ON |", schema)
    assert not any(item.kind == "join" for item in result.items)


@pytest.mark.parametrize("marked,expected", [
    ("SELECT c| FROM users c", "SELECT c.display_name FROM users c"),
    ("SELECT cust|omer FROM users customer", "SELECT customer.display_name FROM users customer"),
    ('SELECT "c|" FROM users c', 'SELECT "c".display_name FROM users c'),
])
def test_alias_prefix_offers_qualified_fields_and_preserves_suffix(schema, marked, expected):
    result, document = complete_marked(marked, schema)
    reference = "customer" if "customer" in document else "c"
    assert any(item.kind == "alias" for item in result.items)
    item = by_label(result, reference + ".display_name")
    assert apply_completion(result, document, item) == expected


def test_alias_prefix_does_not_duplicate_existing_dot(schema):
    result, document = complete_marked("SELECT c|.display_name FROM users customer", schema)
    item = by_label(result, "customer")
    assert apply_completion(result, document, item) == "SELECT customer.display_name FROM users customer"
    assert not any(item.insert == "customer.display_name" for item in result.items)


@pytest.mark.parametrize("projection,expected", [
    ("u.id, lower(u.display_name) AS label, count(*) AS total", "u.id, lower(u.display_name)"),
    ("u.*, count(*) AS total", "u.id, u.display_name, u.email, u.active"),
    ("*, count(*) AS total", "u.id, u.display_name, u.email, u.active"),
    ("u.id, 1 + 2 AS constant, 'fixed' AS fixed, count(*) AS total", "u.id"),
    ("CASE WHEN u.active THEN lower(u.email) ELSE u.display_name END AS label, count(*)", "CASE WHEN u.active THEN lower(u.email) ELSE u.display_name END"),
    ("sum(u.id) + u.active AS mixed, count(*)", "u.active"),
    ("u.id, row_number() OVER (PARTITION BY u.active ORDER BY u.email) AS rownum, count(*)", "u.id, u.active, u.email"),
    ("u.id, sum(u.id) FILTER (WHERE u.active) AS total", "u.id"),
])
def test_top_group_by_is_complete_nonaggregate_projection(schema, projection, expected):
    result, document = complete_marked("SELECT " + projection + " FROM users u GROUP BY |", schema)
    item = result.items[0]
    assert item.label == "GROUP BY all nonaggregate SELECT expressions"
    assert item.insert == expected
    assert apply_completion(result, document, item).endswith("GROUP BY " + expected)
    assert not any(item.kind == "alias" and item.label in {"total", "rownum", "mixed", "constant", "fixed"} for item in result.items)


@pytest.mark.parametrize("tail,expected", [
    ("gro|", "GROUP BY u.id, lower(u.email)"),
    ("GROUP |", "BY u.id, lower(u.email)"),
    ("GROUP B|", "BY u.id, lower(u.email)"),
    ("GROUP BY id, |", "lower(u.email)"),
    ("GROUP BY LOWER (u.email), |", "u.id"),
    ("GROUP BY label, |", "u.id"),
])
def test_group_by_prefixes_and_existing_keys(schema, tail, expected):
    result, _ = complete_marked("SELECT u.id, lower(u.email) AS label, count(*) AS total FROM users u " + tail, schema)
    assert result.items[0].insert == expected


def test_group_by_expands_cte_fields_not_hidden_sources(schema):
    result, _ = complete_marked("WITH q AS (SELECT id, email AS address FROM users) "
                                "SELECT c.*, count(*) AS n FROM q c GROUP BY |", schema)
    assert result.items[0].insert == "c.id, c.address"
    assert "display_name" not in result.items[0].insert


def test_group_by_respects_native_custom_routine_kinds(schema):
    schema = replace(schema, routines=(RoutineDef("app.rollup", kind="aggregate"),
                                      RoutineDef("app.sum", kind="scalar")))
    result, _ = complete_marked("SELECT app.sum(u.id) AS detail, app.rollup(u.email) AS summary "
                                "FROM users u GROUP BY |", schema)
    assert result.items[0].insert == "app.sum(u.id)"
    assert not any(item.kind == "alias" and item.label == "summary" for item in result.items)


def test_group_by_does_not_repeat_fully_grouped_projection(schema):
    result, _ = complete_marked("SELECT u.id, count(*) FROM users u GROUP BY id, |", schema)
    assert not any(item.label == "GROUP BY all nonaggregate SELECT expressions" for item in result.items)


def test_group_by_ordinal_and_duplicate_projection_do_not_repeat_keys(schema):
    result, _ = complete_marked("SELECT u.id, u.id, lower(u.email), count(*) FROM users u GROUP BY 2, |", schema)
    assert result.items[0].insert == "lower(u.email)"


def test_group_by_can_use_sources_later_in_incomplete_document(schema):
    result, document = complete_marked("SELECT u.id, lower(u.email), count(*) GROUP BY | FROM users u", schema)
    assert result.items[0].insert == "u.id, lower(u.email)"
    assert apply_completion(result, document, result.items[0]).endswith("GROUP BY u.id, lower(u.email) FROM users u")


def test_group_by_before_from_retains_explicit_expressions_without_inventing_stars():
    result, _ = complete_marked("SELECT customer_id, lower(email), CURRENT_DATE, count(*) GROUP BY |", SchemaContext())
    assert result.items[0].insert == "customer_id, lower(email)"
    result, _ = complete_marked("SELECT c.*, count(*) FROM missing c GROUP BY |", SchemaContext())
    assert not any(item.label == "GROUP BY all nonaggregate SELECT expressions" for item in result.items)


def test_quoted_cte_completion_preserves_relation_name_and_alias(schema):
    result, document = complete_marked('WITH "Recent People" AS (SELECT id FROM users) SELECT * FROM "Rec|"', schema)
    item = by_label(result, '"Recent People"')
    assert apply_completion(result, document, item).endswith('FROM "Recent People" AS rp')


def test_schema_prefix_preserves_existing_dot():
    schema = SchemaContext((TableDef("public.users", columns=(ColumnDef("id", "integer"),)),))
    result, document = complete_marked("SELECT * FROM pub|.users", schema)
    item = by_label(result, "public.")
    assert apply_completion(result, document, item) == "SELECT * FROM public.users"
    assert not any(item.kind == "table" for item in result.items)


def test_scoped_identifier_substrings_rank_by_match_and_keep_suffix():
    names = ("longdepartmentalpre_attainable", "departmentaloverattainment",
             "attainable", "attain", "sales_attainment", "attian")
    schema = SchemaContext((
        TableDef("metrics", columns=tuple(ColumnDef(name, "text") for name in names)),
        TableDef("hidden", columns=(ColumnDef("hidden_attainment", "text"),)),
    ))
    result, document = complete_marked("SELECT m.ATTaIn|old FROM metrics m", schema)
    labels = [item.label for item in result.items]
    assert labels[:2] == ["m.attain", "m.attainable"]
    assert set(labels[2:4]) == {"m.sales_attainment", "m.longdepartmentalpre_attainable"}
    assert labels[4:] == ["m.departmentaloverattainment"]
    assert apply_completion(result, document, result.items[-1]) == "SELECT m.departmentaloverattainment FROM metrics m"


def test_relation_and_routine_substrings_respect_namespace_and_kind():
    schema = SchemaContext(
        (TableDef("app.attained"), TableDef("app.sales_attainment"),
         TableDef("app.departmentaloverattainment"), TableDef("hidden.attain")),
        routines=(RoutineDef("app.departmentaloverattainvalue"),
                  RoutineDef("hidden.attained"), RoutineDef("app.attainer", kind="procedure")),
    )
    tables, _ = complete_marked("SELECT * FROM app.attain|", schema)
    assert [item.label for item in tables.items] == ["attained", "sales_attainment", "departmentaloverattainment"]
    routines, _ = complete_marked("SELECT app.attain|()", schema)
    assert [(item.label, item.kind) for item in routines.items] == [("departmentaloverattainvalue", "function")]


def test_short_interior_query_does_not_flood_native_candidates():
    schema = SchemaContext((TableDef("attic"), TableDef("departmentaloverattainment")))
    result, _ = complete_marked("SELECT * FROM at|", schema)
    assert [item.label for item in result.items if item.kind == "table"] == ["attic"]


def test_catalog_index_narrows_before_the_cap_and_retains_typo_fallback():
    schema = SchemaContext(
        tuple(TableDef(f"archive.orders_{i:03}") for i in range(120))
        + (TableDef('"Sales Data"."Order Items"'),),
        routines=tuple(RoutineDef(f"archive.project_{i:03}") for i in range(120))
        + (RoutineDef('"Sales Data"."Project Amount"'),),
    )
    result, _ = complete_marked('SELECT * FROM "Sales Data"."Orde|"', schema)
    assert [item.table for item in result.items] == ['"Sales Data"."Order Items"']
    result, _ = complete_marked('SELECT "Sales Data"."Porject|"', schema)
    assert [item.insert for item in result.items] == ['"Project Amount"()']


def test_indexed_scope_lookup_preserves_default_schema_and_cte_shadowing():
    tables = (TableDef('"archive"."orders"', columns=(ColumnDef("archived", "integer"),)),
              TableDef('"sales"."orders"', columns=(ColumnDef("current_amount", "integer"),)))
    schema = SchemaContext(tables)
    ambiguous, _ = complete_marked("SELECT o.| FROM orders o", schema)
    assert not ambiguous.items
    preferred = replace(schema, default_schema="sales")
    result, _ = complete_marked("SELECT o.| FROM orders o", preferred)
    assert [item.label for item in result.items] == ["o.current_amount"]
    result, _ = complete_marked("WITH orders AS (SELECT 1 AS projected) SELECT o.| FROM orders o", preferred)
    assert [item.label for item in result.items] == ["o.projected"]


def test_catalog_replacement_does_not_reuse_stale_entries():
    first = SchemaContext((TableDef("app.records"),), routines=(RoutineDef("app.latest", ("id integer",)),))
    second = replace(first, tables=(TableDef("app.new_records"),),
                     routines=(RoutineDef("app.latest", ("owner text",)),))
    before, _ = complete_marked("SELECT * FROM app.rec|", first)
    after, _ = complete_marked("SELECT * FROM app.rec|", second)
    assert [item.table for item in before.items] == ["app.records"]
    assert [item.table for item in after.items] == ["app.new_records"]
    for schema, parameter in ((first, "id integer"), (second, "owner text"), (first, "id integer")):
        result, _ = complete_marked("SELECT app.latest(|", schema)
        assert result.signature is not None and result.signature.parameters == (parameter,)


def test_incomplete_grouping_keeps_oversized_ordinal_bounded(schema):
    result, _ = complete_marked("SELECT id, count(*) FROM users GROUP BY " + "9" * 5000 + ", |", schema)
    assert result.items[0].insert == "id"


@pytest.mark.parametrize('condition', ['/* keep */ ON o.user_id = u.id', '-- keep\nusing (id)'])
def test_existing_join_predicate_blocks_both_keywords_and_fk_edits(schema, condition):
    result, _ = complete_marked('SELECT * FROM users u JOIN orders AS o| ' + condition, schema)
    assert not any(item.label in {'ON', 'USING'} or item.kind == 'join' for item in result.items)


@pytest.mark.parametrize("marked", [
    "SELECT * FROM users|", "SELECT * FROM users u |", 'SELECT * FROM users AS "u"|',
    "SELECT * FROM users AS u -- next clause\n|", "SELECT * FROM users, orders o |",
    "SELECT * FROM (SELECT id FROM users) d |", "SELECT * FROM generate_series(1, 3) |",
    "WITH q AS (SELECT id FROM users) SELECT * FROM q |",
    "SELECT * FROM users u CROSS JOIN orders o |", "SELECT * FROM users NATURAL LEFT JOIN orders |",
    "SELECT * FROM users u JOIN orders o USING (id) |",
])
def test_after_source_offers_clauses_without_replacing_source(schema, marked):
    result, document = complete_marked(marked, schema)
    assert [item.label for item in result.items[:3]] == ["WHERE", "JOIN", "LEFT JOIN"]
    assert apply_completion(result, document, result.items[0]) == document + ("" if document[-1].isspace() else " ") + "WHERE "
    assert len({item.label for item in result.items}) == len(result.items)
    assert not any(item.kind in {"function", "table", "column", "join"} for item in result.items)


@pytest.mark.parametrize("marked,expected", [
    ("SELECT * FROM users le|", "SELECT * FROM users LEFT JOIN "),
    ("SELECT * FROM users u wh|ere u.active", "SELECT * FROM users u WHERE u.active"),
    ("SELECT * FROM users u LEFT OUTER j|", "SELECT * FROM users u LEFT OUTER JOIN "),
    ("SELECT * FROM users u JOIN orders AS o|", "SELECT * FROM users u JOIN orders AS o ON o.user_id = u.id"),
    ("SELECT * FROM users u JOIN orders o ON o.user_id = u.id wh|", "SELECT * FROM users u JOIN orders o ON o.user_id = u.id WHERE "),
    ("SELECT id f|", "SELECT id FROM "),
    ("SELECT * FROM users WHERE active |", "SELECT * FROM users WHERE active AND "),
    ("SELECT * FROM users WHERE id BETWEEN 1 |", "SELECT * FROM users WHERE id BETWEEN 1 AND "),
    ("SELECT * FROM users ORDER |", "SELECT * FROM users ORDER BY "),
    ("SELECT * FROM users ORDER BY email |", "SELECT * FROM users ORDER BY email ASC "),
])
def test_keyword_acceptance_at_clause_boundaries(schema, marked, expected):
    result, document = complete_marked(marked, schema)
    assert apply_completion(result, document, result.items[0]) == expected


@pytest.mark.parametrize("marked,kind", [
    ("SELECT * FROM |", "table"), ("SELECT * FROM users, ord|ers", "table"),
    ("SELECT * FROM ONLY us|", "table"),
    ("SELECT * FROM users u LEFT JOIN |", "table"), ("SELECT * FROM users WHERE |", "column"),
    ("SELECT * FROM users ORDER BY |", "column"),
    ("SELECT * FROM users u JOIN orders o ON o.user_id = |", "column"),
])
def test_incomplete_operands_do_not_jump_to_the_next_clause(schema, marked, kind):
    result, _ = complete_marked(marked, schema)
    assert any(item.kind == kind for item in result.items)
    assert not any(item.label in {"WHERE", "LEFT JOIN", "ORDER BY", "GROUP BY", "DESC", "AND"}
                   or (item.kind == "join" and not item.table) for item in result.items)


@pytest.mark.parametrize("marked,expected", [
    ("WITH q|", "WITH q AS ("), ("WITH q AS |", "WITH q AS ("),
    ("WITH q AS (|", "WITH q AS (SELECT "),
    ('WITH RECURSIVE "Nodes"(n) a| (VALUES (1))', 'WITH RECURSIVE "Nodes"(n) AS (VALUES (1))'),
    ("WITH q AS (SELECT 1), r AS NOT MATERIALIZED (|)", "WITH q AS (SELECT 1), r AS NOT MATERIALIZED (SELECT )"),
    ("WITH q AS (WITH inner_cte AS (|", "WITH q AS (WITH inner_cte AS (SELECT "),
    ("WITH q AS (SELECT 1), r AS (WITH inner_cte AS (|", "WITH q AS (SELECT 1), r AS (WITH inner_cte AS (SELECT "),
    ("with\n(\n SELECT id FROM users\n) as prior,\nstuffy as (|",
     "with\n(\n SELECT id FROM users\n) as prior,\nstuffy as (SELECT "),
    ('WITH (SELECT id FROM users) AS "Prior Rows", q AS (|)',
     'WITH (SELECT id FROM users) AS "Prior Rows", q AS (SELECT )'),
    ("WITH q AS (SELECT 1)\n|", "WITH q AS (SELECT 1)\nSELECT "),
])
def test_with_completion_preserves_declarations(schema, marked, expected):
    result, document = complete_marked(marked, schema)
    assert apply_completion(result, document, result.items[0]) == expected
    assert all(item.kind == "keyword" for item in result.items)


@pytest.mark.parametrize("marked", ["WITH |", "WITH q(col, |)", "WITH a AS (SELECT 1), |",
                                    "WITH q| AS (SELECT 1)", "WITH q| (id) AS (SELECT 1)", "SELECT * FROM users AS |"])
def test_naming_slots_leave_input_to_the_user(schema, marked):
    result, _ = complete_marked(marked, schema)
    assert not result.items


def apply_marked(result, document, item):
    text = apply_completion(result, document, item)
    start = result.context.start if item.start is None else item.start
    landing = start + len(item.insert) - item.cursor_back
    return text[:landing] + "|" + text[landing:]


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "sqlite"])
@pytest.mark.parametrize("marked", [
    "SELECT *|", "SELECT DISTINCT *|", "SELECT ALL u.*|", "SELECT id, *|",
    "WITH q AS (SELECT *|) SELECT * FROM q", "SELECT *|; SELECT 2",
    "SELECT *| WHERE id > 0",
])
def test_star_without_source_offers_from_at_the_caret(schema, dialect, marked):
    result, document = complete_marked(marked, schema, dialect=dialect)
    item = result.items[0]
    assert (item.label, item.kind) == ("FROM", "keyword")
    # A space already following the caret is reused by the normal keyword edit.
    assert apply_marked(result, document, item) == marked.replace("|", " FROM |", 1).replace("| ", "|", 1)


@pytest.mark.parametrize("marked", [
    "SELECT a *|", "SELECT count(*|)", "SELECT *|, id", "SELECT *| FROM",
    "SELECT u.*| FROM missing u", "SELECT *| EXCLUDE (id) FROM users",
    "FROM users SELECT *|",
])
def test_star_continuation_does_not_interrupt_expressions_or_existing_sources(schema, marked):
    result, _ = complete_marked(marked, schema, dialect="duckdb")
    assert not any(item.label == "FROM" for item in result.items)


def test_star_with_known_source_still_expands_columns(schema):
    result, document = complete_marked("SELECT *| FROM users", schema)
    assert apply_marked(result, document, by_label(result, "Expand *")) == (
        "SELECT id, display_name, email, active| FROM users"
    )
    assert not any(item.label == "FROM" for item in result.items)


def test_keyword_acceptance_advances_into_operand_and_never_repeats_from(schema):
    result, document = complete_marked("SEL|", schema)
    assert apply_marked(result, document, by_label(result, "SELECT")) == "SELECT |"
    result, document = complete_marked("SELECT id FR|", schema)
    assert apply_marked(result, document, by_label(result, "FROM")) == "SELECT id FROM |"
    result, document = complete_marked("SELECT id FROM|", schema)
    assert not any(item.label == "FROM" for item in result.items)
    assert apply_marked(result, document, by_label(result, "users")) == "SELECT id FROM users AS u|"
    result, _ = complete_marked("SELECT id |FROM users u", schema)
    assert not any(item.label == "FROM" for item in result.items)
    result, _ = complete_marked("SELECT id FR|OM users u", schema)
    assert not any(item.label == "FROM" for item in result.items)


@pytest.mark.parametrize("dialect,table,alias", [("postgres", 'hr.employees', "e"), ("duckdb", "data", "d"), ("sqlite", "records", "r")])
@pytest.mark.parametrize("marked", ["SELECT |", "SELECT DISTINCT |", "SELECT dis|play_name; SELECT 2",
                                    "SELECT dis| /* keep */ WHERE true", "WITH q AS (SELECT |) SELECT * FROM q"])
def test_first_projection_column_adds_its_source_and_preserves_suffix(dialect, table, alias, marked):
    schema = SchemaContext((TableDef(table, columns=(ColumnDef("display_name", "text"), ColumnDef("id", "integer"))),))
    result, document = complete_marked(marked, schema, dialect=dialect)
    item = by_label(result, "display_name")
    before, after = marked.split("|")
    expected_prefix = before.removesuffix("dis") + alias + ".display_name"
    expected_suffix = after.removeprefix("play_name")
    assert item.table == table
    assert apply_marked(result, document, item) == expected_prefix + "| FROM " + table + " AS " + alias + expected_suffix


def test_column_first_options_are_independent_and_keep_additional_projections(schema):
    result, document = complete_marked("SELECT dis|", schema, auto_from=False, qualify_columns=False)
    assert apply_marked(result, document, by_label(result, "display_name")) == "SELECT display_name|"
    result, document = complete_marked("SELECT dis|", schema, auto_from=False, qualify_columns=True)
    assert apply_marked(result, document, by_label(result, "display_name")) == "SELECT users.display_name|"
    result, document = complete_marked("SELECT dis|", schema, qualify_columns=False)
    assert apply_marked(result, document, by_label(result, "display_name")) == "SELECT display_name| FROM users"
    result, document = complete_marked("SELECT dis|", schema)
    marked = apply_marked(result, document, by_label(result, "display_name"))
    assert not complete_marked(marked, schema)[0].items
    result, document = complete_marked(marked.replace("|", ", |"), schema)
    assert "display_name" not in {item.label for item in result.items if item.kind == "column"}
    assert apply_marked(result, document, by_label(result, "email")) == "SELECT u.display_name, u.email| FROM users AS u"


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "d1"])
@pytest.mark.parametrize("selector", ["pi|", "pick|ed", "picked.|", "picked.*|"])
def test_cte_projection_wildcard_adds_its_own_source(schema, dialect, selector):
    prefix = ("WITH picked AS (SELECT u.display_name AS label FROM users u), "
              "other AS (SELECT o.total FROM orders o)\nSELECT ")
    result, document = complete_marked(prefix + selector + "; SELECT 2", schema, dialect=dialect)
    assert apply_marked(result, document, by_label(result, "picked.*")) == (
        prefix + "p.*| FROM picked AS p; SELECT 2")
    if selector == "picked.|":
        assert {item.label for item in result.items} == {"picked.*", "picked.label"}
    assert not result.context.relations  # Declarations alone do not bind input rows.


def test_cte_projection_columns_use_exported_names_and_qualification_preferences(schema):
    prefix = "WITH picked AS (SELECT display_name AS label FROM users) SELECT "
    result, document = complete_marked(prefix + "pi|", schema)
    assert by_label(result, "picked").kind == "alias"
    assert apply_marked(result, document, by_label(result, "picked.label")) == prefix + "p.label| FROM picked AS p"
    result, document = complete_marked(prefix + "picked.la|bel", schema, qualify_columns=False)
    assert apply_marked(result, document, by_label(result, "picked.label")) == prefix + "p.label| FROM picked AS p"
    result, document = complete_marked(prefix + "la|", schema, qualify_columns=False)
    assert apply_marked(result, document, by_label(result, "picked.label")) == prefix + "label| FROM picked"


@pytest.mark.parametrize("options", [{"auto_from": False}, {"auto_cte_from": False}])
def test_cte_projection_remains_available_with_automatic_source_disabled(schema, options):
    prefix = "WITH picked AS (SELECT id FROM users) SELECT "
    result, document = complete_marked(prefix + "picked.|", schema, **options)
    assert apply_marked(result, document, by_label(result, "picked.*")) == prefix + "picked.*|"
    assert apply_marked(result, document, by_label(result, "picked.id")) == prefix + "picked.id|"
    result, document = complete_marked(prefix + "picked.*|", schema, **options)
    assert apply_marked(result, document, by_label(result, "FROM")) == prefix + "picked.* FROM |"


def test_cte_projection_never_overrides_an_existing_binding_or_source_slot(schema):
    prefix = "WITH picked AS (SELECT display_name AS label FROM users) SELECT "
    result, _ = complete_marked(prefix + "picked.| FROM users picked", schema)
    assert "picked.display_name" in {item.label for item in result.items}
    assert not any(item.label == "picked.label" for item in result.items)
    result, _ = complete_marked(prefix + "picked.| FROM picked p", schema)
    assert not result.items
    result, _ = complete_marked(prefix + "picked.| FROM", schema)
    assert not any("FROM picked" in item.insert for item in result.items)
    result, document = complete_marked(prefix + "1, picked.la|bel", schema)
    assert apply_marked(result, document, by_label(result, "picked.label")) == prefix + "1, picked.label|"


def test_cte_projection_visibility_is_local_to_the_active_query(schema):
    prefix = "WITH picked AS (SELECT id FROM users), next_rows AS (SELECT "
    suffix = ") SELECT * FROM next_rows"
    result, document = complete_marked(prefix + "picked.|" + suffix, schema)
    assert apply_marked(result, document, by_label(result, "picked.*")) == prefix + "p.*| FROM picked AS p" + suffix
    result, _ = complete_marked("WITH first AS (SELECT later.|), later AS (SELECT 1 AS id) SELECT * FROM later", schema)
    assert not result.items
    result, _ = complete_marked("WITH first AS (SELECT first.|) SELECT * FROM first", schema)
    assert not result.items
    result, _ = complete_marked("WITH q AS (SELECT 1 AS id) SELECT * FROM q; SELECT q.|", schema)
    assert not result.items


def test_quoted_cte_projection_avoids_alias_collisions_and_preserves_suffix(schema):
    prefix = ('WITH "Picked Rows" AS (SELECT display_name AS "Display Name" FROM users), '
              'pr AS (SELECT 1 AS id) SELECT ')
    result, document = complete_marked(prefix + '"Picked Rows"."Di|splay Stale" /* keep */ WHERE true', schema)
    item = by_label(result, '"Picked Rows".Display Name')
    assert apply_marked(result, document, item) == (
        prefix + 'pr2."Display Name"| FROM "Picked Rows" AS pr2 /* keep */ WHERE true')
    result, document = complete_marked(prefix + '"Pick|ed Rows"."Display Name"', schema)
    assert apply_completion(result, document, by_label(result, '"Picked Rows"')) == (
        prefix + '"Picked Rows"."Display Name"')
    result, document = complete_marked(prefix + '"Picked Rows" /* keep */ ."Di|"', schema)
    assert apply_marked(result, document, by_label(result, '"Picked Rows".Display Name')) == (
        prefix + '"Picked Rows" /* keep */ ."Display Name"|')


def test_cte_wildcard_does_not_require_or_invent_column_metadata():
    prefix = "WITH picked AS (SELECT * FROM missing) SELECT "
    result, document = complete_marked(prefix + "picked.|", SchemaContext())
    assert [item.label for item in result.items] == ["picked.*"]
    assert apply_marked(result, document, result.items[0]) == prefix + "p.*| FROM picked AS p"


@pytest.mark.parametrize("marked,expected", [
    ("SELECT dis| FROM users", "SELECT users.display_name| FROM users"),
    ("SELECT dis| FROM", "SELECT users.display_name| FROM"),
    ("SELECT id, dis|", "SELECT id, users.display_name|"),
    ("SELECT lower(dis|)", "SELECT lower(users.display_name|)"),
    ("SELECT dis|+1", "SELECT users.display_name|+1"),
    ("SELECT dis|, 1", "SELECT users.display_name|, 1"),
])
def test_column_completion_does_not_add_a_source_in_existing_expression_or_from_slot(schema, marked, expected):
    result, document = complete_marked(marked, schema)
    item = by_label(result, "display_name")
    assert apply_marked(result, document, item) == expected


def test_column_first_uses_ranked_physical_origin_and_never_a_shadowed_bare_table():
    schema = SchemaContext((TableDef("records", columns=(ColumnDef("id", "integer", "first origin"),)),
                            TableDef('"Archive Space"."Order Items"', columns=(ColumnDef("id", "text"),))))
    usage = {("column", '"Archive Space"."Order Items"', "id"): 0}
    result, document = complete_marked("SELECT i|", schema, usage=usage)
    item = by_label(result, "id")
    assert apply_marked(result, document, item) == 'SELECT oi.id| FROM "Archive Space"."Order Items" AS oi'
    assert item.table == '"Archive Space"."Order Items"' and item.table in item.detail
    assert "first origin" not in item.documentation
    result, document = complete_marked('WITH ReCoRdS AS (SELECT 1 AS other) SELECT i|', schema, dialect="duckdb")
    item = by_label(result, "id")
    assert item.table == '"Archive Space"."Order Items"'
    assert apply_marked(result, document, item).endswith('SELECT oi.id| FROM "Archive Space"."Order Items" AS oi')


def test_column_first_generates_short_alias_from_table_and_avoids_cte_collision():
    schema = SchemaContext((TableDef("hr.employees", columns=(ColumnDef("employee_id", "integer"),)),))
    result, document = complete_marked("SELECT |", schema)
    assert apply_marked(result, document, result.items[0]) == "SELECT e.employee_id| FROM hr.employees AS e"
    result, document = complete_marked("WITH e AS (SELECT 1) SELECT |", schema)
    assert apply_marked(result, document, result.items[0]) == (
        "WITH e AS (SELECT 1) SELECT e2.employee_id| FROM hr.employees AS e2"
    )


def test_table_shortcut_repeated_fields_are_atomic_and_distinct(schema):
    result, document = complete_marked("us|", schema)
    marked = apply_marked(result, document, by_label(result, "users"))
    assert marked == 'SELECT | FROM "users" AS u'
    result, document = complete_marked(marked, schema)
    marked = apply_marked(result, document, by_label(result, "id"))
    assert marked == 'SELECT u.id| FROM "users" AS u'
    assert not complete_marked(marked, schema)[0].items
    result, document = complete_marked(marked.replace("|", ", |"), schema)
    assert {item.label for item in result.items if item.kind == "column"} == {"active", "display_name", "email"}
    marked = apply_marked(result, document, by_label(result, "email"))
    assert marked == 'SELECT u.id, u.email| FROM "users" AS u'
    assert not complete_marked(marked, schema)[0].items
    result, _ = complete_marked(marked.replace("|", ", |"), schema)
    assert {item.label for item in result.items if item.kind == "column"} == {"active", "display_name"}


def test_projection_respects_aliases_and_does_not_replace_the_next_clause(schema):
    result, _ = complete_marked("SELECT u.id AS picked |FROM users u", schema)
    assert not result.items
    result, document = complete_marked("SELECT u.id, u.em|ail FROM users u", schema)
    assert apply_marked(result, document, by_label(result, "u.email")) == "SELECT u.id, u.email| FROM users u"
    result, document = complete_marked("SELECT u.id, | FROM users u", schema)
    assert apply_marked(result, document, by_label(result, "email")) == "SELECT u.id, u.email| FROM users u"
    result, document = complete_marked("SELECT u.id, |FROM users u", schema)
    assert apply_marked(result, document, by_label(result, "email")) == "SELECT u.id, u.email| FROM users u"
    result, _ = complete_marked("SELECT u.id FROM users u UNION ALL SELECT | FROM users u", schema)
    assert by_label(result, "id")


def test_column_qualification_is_retained_for_joins_and_explicit_alias_prefixes(schema):
    result, _ = complete_marked("SELECT id| FROM users u JOIN orders o ON true", schema, qualify_columns=False)
    inserts = {item.insert.rstrip() for item in result.items if item.kind == "column"}
    assert {"u.id", "o.id"} <= inserts and "id" not in inserts
    result, _ = complete_marked("SELECT dis| FROM users u JOIN missing o ON true", schema, qualify_columns=False)
    assert by_label(result, "display_name").insert.startswith("u.display_name")
    result, _ = complete_marked("SELECT u.dis| FROM users u", schema, qualify_columns=False)
    assert by_label(result, "u.display_name").insert.startswith("display_name")


def test_empty_relation_and_call_slots_avoid_catalog_accept_chains(schema):
    schema = replace(schema, routines=(RoutineDef("pg_catalog.aclexplode", kind="table"),
                                      RoutineDef("pg_catalog.count", ("value any",), "bigint", kind="aggregate")))
    result, _ = complete_marked("SELECT * FROM |", schema)
    assert result.items[0].kind == "table"
    assert not any(item.label == "aclexplode" for item in result.items)
    result, _ = complete_marked("SELECT * FROM aclex|", schema)
    assert by_label(result, "aclexplode").kind == "function"
    result, _ = complete_marked("SELECT count(|) FROM users", schema)
    assert result.items[0].label == "*"
    assert not any(item.kind == "function" for item in result.items)


@pytest.mark.parametrize("space", ["", " "])
def test_completed_on_operand_prefers_fk_then_same_name(schema, space):
    marked = "SELECT * FROM users u JOIN orders o ON u.id" + space + "|"
    result, document = complete_marked(marked, schema)
    assert [item.label for item in result.items[:2]] == ["= o.user_id", "= o.id"]
    assert apply_marked(result, document, result.items[0]) == "SELECT * FROM users u JOIN orders o ON u.id = o.user_id|"
    result, _ = complete_marked("SELECT * FROM users u JOIN orders o ON u.id = |", schema)
    assert result.items[0].insert == "o.user_id"
    result, document = complete_marked("SELECT u.id FROM users u LEFT JOIN orders o ON u.id WHERE u.id|", schema)
    assert [item.label for item in result.items[:3]] == ["=", "IN", ">"]
    assert apply_marked(result, document, result.items[0]).endswith("WHERE u.id = |")


@pytest.mark.parametrize("dialect", ["postgres", "duckdb", "d1"])
def test_numeric_predicate_moves_to_native_rhs_slots(schema, dialect):
    result, document = complete_marked("SELECT * FROM users u WHERE u.id|", schema, dialect=dialect)
    assert [item.label for item in result.items[:3]] == ["=", "IN", ">"]
    assert apply_marked(result, document, by_label(result, "=")) == "SELECT * FROM users u WHERE u.id = |"
    assert apply_marked(result, document, by_label(result, "IN")) == "SELECT * FROM users u WHERE u.id IN (|)"
    result, document = complete_marked("SELECT * FROM users u WHERE u.id IN (|)", schema,
                                       dialect=dialect, values=lambda *_: ([12], False))
    assert result.items[0].insert == "12"
    assert apply_marked(result, document, by_label(result, "12")) == "SELECT * FROM users u WHERE u.id IN (12|)"


def test_text_predicate_proposes_cached_values_and_quote_pair(schema):
    result, document = complete_marked("SELECT * FROM users WHERE email = |", schema,
                                       values=lambda *_: (["O'Reilly"], False))
    assert result.items[0].insert == "'O''Reilly'"
    assert apply_marked(result, document, by_label(result, "'O''Reilly'")) == "SELECT * FROM users WHERE email = 'O''Reilly'|"
    assert apply_marked(result, document, by_label(result, "''")) == "SELECT * FROM users WHERE email = '|'"
    result, _ = complete_marked("SELECT * FROM users WHERE email = |", schema)
    assert result.items[0].insert == "''"


@pytest.mark.parametrize("dialect,array", [("postgres", "ARRAY[]"), ("duckdb", "[]")])
def test_array_predicate_offers_native_delimiter_and_cached_elements(dialect, array):
    schema = SchemaContext((TableDef("items", columns=(ColumnDef("tags", "text[]", values=("amber",)),)),))
    values = lambda *_: ([['red', 'blue']], False)
    result, document = complete_marked("SELECT * FROM items WHERE tags = |", schema, dialect=dialect, values=values)
    assert result.items[0].insert == array
    marked = apply_marked(result, document, by_label(result, array))
    assert marked.endswith(array[:-1] + "|]")
    result, document = complete_marked(marked, schema, dialect=dialect, values=values)
    assert result.items[0].kind == "value"
    assert by_label(result, "'amber'").kind == "value"
    assert apply_marked(result, document, by_label(result, "'red'")) == marked.replace("|", "'red'|")


def test_select_dis_prefers_distinct_over_obscure_pg_catalog_functions():
    schema = SchemaContext(
        tables=(TableDef("orders", columns=(ColumnDef("id", "integer"), ColumnDef("total", "numeric"))),),
        routines=(
            RoutineDef("pg_catalog.dispell_init", ("internal",), "internal"),
            RoutineDef("pg_catalog.dispell_lexize", ("internal", "internal", "internal", "internal"), "internal"),
            RoutineDef("pg_catalog.dist_bp", ("box", "point"), "double precision"),
            RoutineDef("pg_catalog.dist_lb", ("line", "box"), "double precision"),
            RoutineDef("pg_catalog.count", ("value any",), "bigint", kind="aggregate"),
        ),
    )
    result, document = complete_marked("SELECT dis| FROM orders", schema)
    assert result.items[0].label == "DISTINCT"
    assert apply_marked(result, document, result.items[0]) == "SELECT DISTINCT |FROM orders"
    labels = {item.label for item in result.items}
    assert not (labels & {"dispell_init", "dispell_lexize", "dist_bp", "dist_lb"})

    # Historically used pg_catalog functions or explicit pg_catalog qualification remain discoverable.
    used_result, _ = complete_marked("SELECT dis| FROM orders", schema, usage={("function", "", "DIST_BP"): 0})
    assert by_label(used_result, "dist_bp").kind == "function"
    qualified_result, _ = complete_marked("SELECT pg_catalog.dis| FROM orders", schema)
    assert by_label(qualified_result, "dispell_init").kind == "function"


def test_alias_inside_aggregate_shows_columns_without_signature_hint():
    schema = SchemaContext(
        tables=(TableDef("events", columns=(ColumnDef("date", "date"), ColumnDef("amount", "numeric"))),),
        routines=(
            RoutineDef("pg_catalog.min", ("anyarray",), "anyelement", kind="aggregate", parameter_types=("anyarray",)),
            RoutineDef("pg_catalog.max", ("anyarray",), "anyelement", kind="aggregate", parameter_types=("anyarray",)),
            RoutineDef("pg_catalog.max", ("date",), "date", kind="aggregate", parameter_types=("date",)),
            RoutineDef("pg_catalog.max", ("numeric",), "numeric", kind="aggregate", parameter_types=("numeric",)),
        ),
    )
    for sql in (
        "SELECT min(x.date) as earliest_date, max(x.| FROM events as x",
        "SELECT min(x.date) as earliest_date, max(x.|) FROM events as x",
        "WITH cte AS (SELECT min(x.date), max(x.| FROM events as x) SELECT * FROM cte",
    ):
        result, document = complete_marked(sql, schema)
        assert result.signature is None
        assert by_label(result, "x.date").kind == "column"
        assert by_label(result, "x.amount").kind == "column"
        applied = apply_marked(result, document, by_label(result, "x.date"))
        assert "max(x.date|" in applied

    # Without an alias, function hints still show inside the call.
    no_alias, _ = complete_marked("SELECT min(x.date) as earliest_date, max(|) FROM events as x", schema)
    assert no_alias.signature is not None and no_alias.signature.label == "pg_catalog.max"


def test_aggregates_prioritize_group_by_after_from_and_completed_where(schema):
    # After FROM with aggregates + non-aggregates: suggest GROUP BY all non-agg at top (with separator if flush).
    for marked, suffix in (
        ("SELECT u.id, max(u.display_name) FROM users u |", "FROM users u GROUP BY u.id|"),
        ("SELECT u.id, max(u.display_name) FROM users u|", "FROM users u GROUP BY u.id|"),
    ):
        result, document = complete_marked(marked, schema)
        assert result.items[0].label == "GROUP BY all nonaggregate SELECT expressions"
        assert apply_marked(result, document, result.items[0]).endswith(suffix)

    # After completed WHERE with missing GROUP BY: GROUP BY outranks AND.
    result, document = complete_marked("SELECT u.id, count(*) FROM users u WHERE u.email = 'a' |", schema)
    assert result.items[0].label == "GROUP BY all nonaggregate SELECT expressions"
    assert result.items[1].label == "GROUP BY"
    assert result.items[2].label == "AND"
    assert apply_marked(result, document, result.items[0]).endswith("WHERE u.email = 'a' GROUP BY u.id|")

    # Completed boolean predicate in WHERE with missing GROUP BY also prioritizes GROUP BY.
    result, document = complete_marked("SELECT u.id, count(*) FROM users u WHERE u.active |", schema)
    assert result.items[0].label == "GROUP BY all nonaggregate SELECT expressions"
    assert result.items[1].label == "GROUP BY"
    assert result.items[2].label == "AND"

    # Typing 'an' explicitly still matches AND, not GROUP BY.
    result, _ = complete_marked("SELECT u.id, count(*) FROM users u WHERE u.email = 'a' an|", schema)
    assert result.items[0].label == "AND"

    # Existing GROUP BY or aggregate-only query keeps AND at the top.
    result, _ = complete_marked("SELECT u.id, count(*) FROM users u WHERE u.email = 'a' | GROUP BY u.id", schema)
    assert result.items[0].label == "AND"
    result, _ = complete_marked("SELECT count(*) FROM users u WHERE u.email = 'a' |", schema)
    assert result.items[0].label == "AND"
