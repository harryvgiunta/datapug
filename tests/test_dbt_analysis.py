"""Offline diagnostics and authoring on actual Parquet and D1 workspace sources."""
from __future__ import annotations

import asyncio

import pytest
from rich.text import Text
from textual import events
from textual.widgets import OptionList, Tree

from datapug_dbt.dbt_analysis import analyze_file, analyze_native_sql, documentation_projection
from datapug_dbt.dbt_column_rename import plan_column_rename
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_rename import apply_rename
from datapug.engine import refresh_source_schema
from datapug.sql import ColumnDef, RoutineDef, SchemaContext, TableDef
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_authoring import DbtProblems
from datapug_dbt.tui.dbt_model_completion import complete_dbt
from datapug.tui.query_editor import RelationHover
from datapug.tui.session import Session
from tests.test_dbt_exchange import manifest, node, project, put, source
from tests.test_dbt_workspace import open_home
from tests.toolbar_support import choose_action


def lint(text, dialect, schema=SchemaContext()):
    return analyze_file(None, 'model.sql', text, dialect, schema)


def postgres_projections(tmp_path, sql):
    home = project(tmp_path)
    path = 'models/scenario.sql'
    put(home, path, sql)
    index = DbtIndex(DbtFiles(home), {}, dialect='postgres')
    result = analyze_file(index, path, sql, 'postgres', SchemaContext())
    fields, complete = documentation_projection(index, index.for_path(path)[0], 'postgres', SchemaContext())
    return result, fields, complete


def test_postgres_date_spine_and_prices_have_typed_outputs_without_catalog_origins(tmp_path):
    sql = """WITH days AS (
      SELECT g.day::date AS day FROM generate_series(current_date::timestamp,
        greatest(DATE '2026-12-19', current_date)::timestamp, interval '1 day') AS g(day)
    ), prices AS (
      SELECT v.plan_group, v.price FROM (VALUES ('pro',39.00::numeric), ('fleet',100.0::numeric)) AS v(plan_group,price)
    ), metrics AS (
      SELECT d.day, p.price, count(*) FILTER (WHERE p.plan_group = 'pro') OVER (PARTITION BY d.day) AS n
      FROM days d CROSS JOIN prices p
    ) SELECT day, coalesce(n,0) = 1 AS one_plan, CASE WHEN n > 0 THEN price::numeric ELSE NULL END AS cost,
             n, sum(price) OVER (ORDER BY day) AS running_cost,
             day <= DATE '2026-12-18' AND row_number() OVER (ORDER BY day) = 1 AS recommended FROM metrics"""
    result, fields, complete = postgres_projections(tmp_path, sql)
    assert complete and result.complete and not result.diagnostics
    for columns in (fields, result.columns):
        assert [(f.column.name, f.column.type.lower()) for f in columns] == [
            ('day', 'date'), ('one_plan', 'boolean'), ('cost', 'decimal'), ('n', 'bigint'), ('running_cost', ''),
            ('recommended', 'boolean')]
        assert not any(f.origins or f.name_from for f in columns)


@pytest.mark.parametrize(('args', 'typ'), [
    ("current_date::timestamp, '2026-12-19'::timestamp, interval '1 hour'", 'timestamp'),
    ("DATE '2026-12-08', DATE '2026-12-19', interval '1 day'", ''),
    ('0, 11', 'integer'),
])
def test_named_series_exposes_only_its_proven_scalar_column(tmp_path, args, typ):
    result, fields, complete = postgres_projections(tmp_path, f'SELECT g.n FROM generate_series({args}) AS g(n)')
    assert complete and result.complete and [(f.column.name, f.column.type) for f in fields] == [('n', typ)]


@pytest.mark.parametrize(('relation', 'condition'), [
    ("invent_series(1,2) AS x(k)", 'true'),
    ("generate_series(current_date::timestamp, current_date::timestamp) AS x(k)", 'true'),
    ("generate_series(missing::timestamp, current_date::timestamp, interval '1 day') AS x(k)", 'true'),
    ("generate_series(DATE '2026-02-30'::timestamp, current_date::timestamp, interval '1 day') AS x(k)", 'true'),
    ("generate_series(current_date::timestamp, current_date::timestamp, interval '0 day') AS x(k)", 'true'),
    ("other.generate_series(current_date::timestamp, current_date::timestamp, interval '1 day') AS x(k)", 'true'),
    ("generate_series(current_date::timestamp, current_date::timestamp, interval '1 day') AS x(k,extra)", 'true'),
    ("(VALUES (1), (2,3)) AS x(k)", 'true'),
    ("(VALUES ('a','b')) AS x(k)", 'true'),
    ("(VALUES (1,2)) AS x(k,k)", 'true'),
    ("(VALUES (invent_price())) AS x(k)", 'true'),
    ("(VALUES ('bad'::numeric)) AS x(k)", 'true'),
    ("(VALUES (1), ('bad')) AS x(k)", 'true'),
    ("(VALUES (1,)) AS x(k)", 'true'),
    ("(VALUES (1)) AS x(k)", 'typo.k > 0'),
    ("(VALUES (1)) AS x(k)", 'x.missing > 0'),
])
def test_postgres_bad_local_inputs_cannot_be_laundered_by_a_later_cte(tmp_path, relation, condition):
    sql = f'WITH input AS (SELECT 1 AS n FROM {relation} WHERE {condition}) SELECT n FROM input'
    result, _, complete = postgres_projections(tmp_path, sql)
    assert not complete and not result.complete


def test_postgres_expression_types_do_not_guess_overloads_or_common_case_types(tmp_path):
    sql = """SELECT CASE WHEN x.v = 1 THEN x.v::bigint ELSE 2.5 END AS mixed,
                    sum(x.v) OVER () = 1 AS overloaded, CASE WHEN x.v = 1 THEN x.stamp::timestamptz END AS stamp
             FROM (VALUES (1,'2026-12-19')) AS x(v,stamp)"""
    result, fields, complete = postgres_projections(tmp_path, sql)
    assert complete and result.complete
    assert [f.column.type.lower() for f in fields] == ['', '', 'timestamptz']


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_join_warnings_distinguish_mismatches_and_missing_evidence(dialect):
    prefix = "WITH numbers AS (SELECT 1 AS k, 'label' AS label), strings AS (SELECT 'x' AS k) "
    for condition in ['ON (a.k) = b.k', 'USING (k)']:
        sql = prefix + f'SELECT a.k FROM numbers a JOIN strings b {condition}'
        warning, = lint(sql, dialect).diagnostics
        assert warning.severity == 'warning'
        assert 'JOIN keys have different known type families' in warning.message
        assert warning.start == sql.rindex('k')
        assert sql[warning.start:warning.end] == 'k'
    for join in ['strings b ON CAST(a.k AS TEXT) = b.k', 'strings b ON a.k = a.label',
                 'unindexed b ON a.k = k']:
        sql = prefix + f'SELECT a.k FROM numbers a JOIN {join}'
        assert not lint(sql, dialect).diagnostics
    for join in ['unindexed b ON a.k = b.k', 'unindexed b USING (k)']:
        sql = prefix + f'SELECT a.k FROM numbers a JOIN {join}'
        warning, = lint(sql, dialect).diagnostics
        assert warning.start == sql.rindex('k')
        assert 'Cannot verify this JOIN key type offline' in warning.message
        assert 'integer' in warning.message.lower()
    sql = prefix + 'SELECT a.k FROM numbers a JOIN unindexed b ON a.k = CAST(b.k AS TEXT)'
    warning, = lint(sql, dialect).diagnostics
    assert 'different known type families' in warning.message


def test_join_key_can_be_bound_but_untyped_in_a_partial_dbt_project(tmp_path):
    home = project(tmp_path)
    put(home, 'models/left_input.sql', 'select 1 as id')
    put(home, 'models/right_input.sql', "select some_udf() as id")
    sql = "SELECT a.id FROM {{ ref('left_input') }} a JOIN {{ ref('right_input') }} b ON b.id = a.id"
    path = 'models/report.sql'
    put(home, path, sql)
    index = DbtIndex(DbtFiles(home), {})
    warning, = analyze_file(index, path, sql, 'postgres', SchemaContext()).diagnostics
    assert sql[warning.start - 2:warning.end] == 'b.id'
    assert 'Cannot verify this JOIN key type offline' in warning.message


@pytest.mark.parametrize(('dialect', 'valid'), [
    ('postgres', "SELECT '2' + 1, ' Ye ' AND true"),
    ('duckdb', "SELECT 'yes' AND true, 2 AND true"),
    ('sqlite', "SELECT '2.5e1' + 1, '  +.3' AND true"),
])
def test_literal_warnings_respect_coercion_and_authored_spans(dialect, valid):
    assert not lint(valid, dialect).diagnostics
    sql = "{{ config(materialized='view') -}}\r\nSELECT 'broken' + 1, NOT ('bogus')"
    warnings = lint(sql, dialect).diagnostics
    assert [(sql[w.start:w.end], w.severity) for w in warnings] == [
        ("'broken'", 'warning'), ("'bogus'", 'warning'),
    ]
    if dialect == 'sqlite':
        assert 'zero' in warnings[0].message and 'false' in warnings[1].message


def test_schema_warnings_skip_dialect_specific_name_resolution():
    sqlite = SchemaContext(tables=(TableDef('records', columns=(ColumnDef('id', 'INTEGER'),)),))
    assert not lint('SELECT rowid, [ID], "a string", max([ID]) FROM records', 'sqlite', sqlite).diagnostics
    assert not lint("WITH a AS (SELECT 1 AS id), b AS (SELECT {'p': 2} AS a) "
                    "SELECT a.p AS prop, prop FROM a, b ORDER BY ALL", 'duckdb').diagnostics
    assert not lint('SELECT r.ctid FROM records r', 'postgres', sqlite).diagnostics


@pytest.mark.parametrize(('dialect', 'sql', 'call'), [
    ('postgres', "SELECT replace(concat('a,b', 'c'), 'b')", 'replace'),
    ('duckdb', 'SELECT now(1)', 'now'),
    ('sqlite', 'SELECT coalesce(1), random()', 'coalesce'),
])
def test_arity_warnings_count_authored_arguments(dialect, sql, call):
    warning, = lint(sql, dialect).diagnostics
    assert sql[warning.start:warning.end] == call
    assert 'arguments; got' in warning.message


def test_cached_overload_arities_cover_defaults_variadics_and_qualification():
    schema = SchemaContext(routines=(
        RoutineDef('ext.format', ('a text', 'b text'), min_args=2),
        RoutineDef('ext.format', ('a text', 'b text', 'c text', 'd text'), min_args=3),
        RoutineDef('other.format', ('a text',), min_args=1),
        RoutineDef('pg_catalog.concat', ('VARIADIC any',), variadic=True, min_args=1),
        RoutineDef('ext."With.Dot"', ('x int',), min_args=1),
    ))
    valid = "SELECT format('a'), ext.format('a','b'), ext.format('a','b','c'), concat('x','y','z'), no_catalog(1)"
    assert not lint(valid, 'postgres', schema).diagnostics
    sql = "SELECT ext.format('a'), ext.format('a','b','c','d','e'), ext.\"With.Dot\"(), ext.\"with.dot\"()"
    warnings = lint(sql, 'postgres', schema).diagnostics
    assert [sql[w.start:w.end] for w in warnings] == ['format', 'format', '"With.Dot"']
    assert [w.message.rsplit('accepts ', 1)[1] for w in warnings] == ['1 argument.', '5 arguments.', '0 arguments.']


def test_duckdb_authored_calls_use_discovered_macros_and_overloads(parquet_source):
    parquet_source.con.execute("""CREATE SCHEMA ext;
        CREATE MACRO ext.native_demo(x, y := 1) AS error('must not execute')""")
    refresh_source_schema(parquet_source)
    schema = SchemaContext(routines=parquet_source.routines)
    valid = "SELECT ext.native_demo(1), ext.native_demo(1, y := 2), format('{}', 3), concat('a', 'b')"
    assert not lint(valid, 'duckdb', schema).diagnostics
    sql = 'SELECT ext.native_demo(1, 2, 3)'
    warning, = lint(sql, 'duckdb', schema).diagnostics
    assert sql[warning.start:warning.end] == 'native_demo'
    assert 'No cached overload' in warning.message


def test_sqlite_grouping_warns_about_row_choice_not_validity():
    prefix = "WITH rows AS (SELECT 1 AS id, 'a' AS label, 3 AS amount) "
    for projection in ['label, sum(amount)', 'label, min(amount), max(amount)']:
        sql = prefix + f'SELECT {projection} FROM rows GROUP BY id'
        warning, = lint(sql, 'sqlite').diagnostics
        assert sql[warning.start:warning.end] == 'label'
        assert warning.severity == 'warning' and 'any row in the group' in warning.message
    for select in ['SELECT label, max(amount) FROM rows',
                   'SELECT label, sum(amount) AS n FROM rows GROUP BY 1 HAVING n > 0',
                   'SELECT label, sum(amount) OVER () FROM rows']:
        assert not lint(prefix + select, 'sqlite').diagnostics


def crowded_sql():
    arithmetic = ',\n'.join(f"'bad {i}' + 1 AS c{i}" for i in range(105))
    return (f'SELECT\n{arithmetic};\n'
            "WITH src AS (SELECT 'x' AS label) SELECT label, count(*) FROM src;\n")


def test_crowded_file_keeps_late_grouping_warnings():
    sql = crowded_sql()
    diagnostics = lint(sql, 'sqlite').diagnostics
    assert [sql[w.start:w.end] for w in diagnostics] == [*(f"'bad {i}'" for i in range(105)), 'label']
    assert 'row in the group' in diagnostics[-1].message


async def feedback_ready(app, pilot):
    async with asyncio.timeout(5):
        await pilot.pause()
        while not app.dbt_authoring.current:
            await pilot.pause(0.03)
        await app.workers.wait_for_complete()


@pytest.mark.intellisense
def test_typing_source_arguments_shows_project_names_without_accepting_macro(tmp_path, parquet_source):
    home = project(tmp_path)
    source(home)  # landing.orders
    put(home, 'models/other.yml', 'sources: [{name: other, tables: [{name: oranges}]}]\n')
    head, tail = 'select * from ', ") }} as s\nwhere s.status = 'active'"
    path = 'models/report.sql'
    put(home, path, head + tail)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(140, 50)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), path)
            await feedback_ready(app, pilot)
            app.editor.move_cursor((0, len(head)))
            await pilot.press(*"{{ source ('la")
            await pilot.pause(0.05)
            assert app.palette.suggestions_visible and app.palette.view.labels == ['landing']
            await pilot.press(*"nding', 'or")  # Type the source name too, without accepting it.
            await pilot.pause(0.05)
            assert app.palette.suggestions_visible and app.palette.view.labels == ['orders']
            typed = app.editor.text
            await pilot.press(app.session.completion_keys['completion_accept'])
            assert app.editor.text == head + "{{ source ('landing', 'orders'" + tail
            app.editor.action_undo()
            assert app.editor.text == typed

    asyncio.run(scenario())


@pytest.mark.intellisense
@pytest.mark.parametrize('source_fixture, fields', [
    ('parquet_source', ('id', 'label')),  # Cached main.data; no columns in sources.yml.
    ('d1_source', ('order_id', 'amount')),  # Declared dbt fields, not in the native catalog.
])
def test_jinja_left_join_completes_each_alias_before_where(tmp_path, request, source_fixture, fields):
    native = request.getfixturevalue(source_fixture)
    d1 = request.getfixturevalue('d1_harness') if source_fixture == 'd1_source' else None
    home = project(tmp_path)
    definition = ('schema: main, tables: [{name: orders, identifier: data}]' if not d1 else
                  'schema: warehouse, tables: [{name: orders, columns: [{name: order_id}, {name: amount}]}]')
    put(home, 'models/sources.yml', 'sources: [{name: landing, ' + definition + '}]\n')
    field = fields[0]
    source_call = "{{ source('landing','orders') }}"
    head = f'WITH joined AS (\r\nSELECT x.{field}\r\nFROM {source_call} x\r\nLEFT JOIN {source_call} y\r\nON '
    tail = f'\r\nWHERE x.{field} > 0\r\n) SELECT * FROM joined'
    app = DataPugApp(Session({native.id: native}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(140, 50)) as pilot:
            await open_home(app, pilot, home)
            before = list(d1.requests) if d1 else None
            editor = app.editor
            editor.load_text(head + tail)
            editor.move_cursor(editor.document.get_location_from_index(len(head)))
            editor.focus()
            await feedback_ready(app, pilot)
            for alias, prefix in [('x', 'x.'), ('y', ' = y.')]:
                await pilot.press(*prefix)
                await pilot.pause(0.05)
                palette = app.palette
                assert editor.has_focus and palette.suggestions_visible
                assert {e.label for e in palette.view.entries if e.kind == 'column'} == {f'{alias}.{f}' for f in fields}
                if alias == 'x':
                    await feedback_ready(app, pilot)
                    dot = len(head) + 1
                    assert 'column' in editor.dbt_detail(dot).lower()
                    assert not editor.dbt_detail(editor.text.index('WHERE'))
                palette.highlighted = palette.view.labels.index(f'{alias}.{field}')
                await pilot.press(app.session.completion_keys['completion_accept'])
            assert editor.text == head + f'x.{field} = y.{field}' + tail
            await feedback_ready(app, pilot)
            assert not [d for d in app.query_one(DbtProblems).diagnostics if d.severity == 'error']
            assert not app.session.history
            if d1:
                assert d1.requests == before

    asyncio.run(scenario())


@pytest.mark.intellisense
@pytest.mark.parametrize(('marked', 'label', 'expected'), [
    ('''{{ source ("la|) }} join {{ ref("model") }}''', 'landing',
     '''{{ source ("landing", ) }} join {{ ref("model") }}'''),
    ("{{ source('landing', 'or|\nwhere status = 'active'", 'orders',
     "{{ source('landing', 'orders') }}\nwhere status = 'active'"),
    ("{{ source('landing', 'or|; -- finish here", 'orders',
     "{{ source('landing', 'orders') }}; -- finish here"),
    ("{{ source('la|', 'old_table') }}", 'landing', "{{ source('landing', 'old_table') }}"),
])
def test_source_completion_edits_only_the_authored_slot(tmp_path, marked, label, expected):
    home = project(tmp_path)
    source(home)
    put(home, 'models/other.yml', 'sources: [{name: other, tables: [{name: old_table}]}]\n')
    index = DbtIndex(DbtFiles(home), {})
    before, after = marked.split('|')
    text = before + after
    result = complete_dbt(index, text, len(before), manual=False)
    item, = result.items
    assert item.label == label
    start = result.context.start if item.start is None else item.start
    end = result.context.end if item.end is None else item.end
    assert text[:start] + item.insert + text[end:] == expected


@pytest.mark.intellisense
@pytest.mark.parametrize(('marked', 'label', 'expected'), [
    ("SELECT * FROM {{ ref('sa^", 'sales_orders', "SELECT * FROM {{ ref('sales_orders') }} AS so^"),
    ("SELECT * FROM {{ ref(\"sa^\"  )\t-}} -- keep", 'sales_orders',
     'SELECT * FROM {{ ref("sales_orders"  )\t-}} AS so^ -- keep'),
    ("SELECT * FROM native SO JOIN {{ ref(sa^)} ON true", 'sales_orders',
     "SELECT * FROM native SO JOIN {{ ref('sales_orders') }} AS so2^ ON true"),
    ("FROM {{ builtins.ref('sa^') } /* comment */ as \"My Alias\"\nWHERE true", 'sales_orders',
     "FROM {{ builtins.ref('sales_orders') }} /* comment */ as \"My Alias\"^\nWHERE true"),
    ("SELECT * FROM {{ ref('sa^') }} AS  ", 'sales_orders', "SELECT * FROM {{ ref('sales_orders') }} AS  so^"),
    ("SELECT * FROM {{ ref('sa^') }} short -- keep", 'sales_orders',
     "SELECT * FROM {{ ref('sales_orders') }} short^ -- keep"),
    ("SELECT * FROM {{ ref('sa^\nWHERE status = 'ok'", 'sales_orders',
     "SELECT * FROM {{ ref('sales_orders') }} AS so^\nWHERE status = 'ok'"),
    ("SELECT * FROM {{ ref('sa^') }} JOIN {{ ref('other') }} so ON true", 'sales_orders',
     "SELECT * FROM {{ ref('sales_orders') }} AS so2^ JOIN {{ ref('other') }} so ON true"),
    ("SELECT * FROM native so; SELECT * FROM {{ ref('sa^", 'sales_orders',
     "SELECT * FROM native so; SELECT * FROM {{ ref('sales_orders') }} AS so^"),
    ("SELECT * FROM {{ ref('sa^') }} {% if flag %} WHERE true {% endif %}", 'sales_orders',
     "SELECT * FROM {{ ref('sales_orders') }} AS so^ {% if flag %} WHERE true {% endif %}"),
    ("SELECT {{ ref('sa^", 'sales_orders', "SELECT {{ ref('sales_orders') }}^"),
    ("SELECT * FROM fn({{ ref('sa^') }})", 'sales_orders', "SELECT * FROM fn({{ ref('sales_orders') }}^)"),
    ("SELECT * FROM {{ ref('sa^') | trim }}", 'sales_orders', "SELECT * FROM {{ ref('sales_orders'^) | trim }}"),
    ("SELECT * FROM {{ ref('pk^", 'pkg', "SELECT * FROM {{ ref('pkg', ^)"),
    ("SELECT * FROM {{ ref(pkg, \"sa^\", version=2) }}", 'sales_orders',
     'SELECT * FROM {{ ref(\'pkg\', "sales_orders", version=2) }} AS so^'),
    ("SELECT * FROM {{ ref('pkg', 'sales_orders', v=\"2^", '2',
     'SELECT * FROM {{ ref(\'pkg\', \'sales_orders\', v="2") }} AS so^'),
    ("SELECT * FROM {{ ref('pk^', 'sales_orders', v=2) }}", 'pkg',
     "SELECT * FROM {{ ref('pkg', 'sales_orders', v=2) }} AS so^"),
    ("SELECT * FROM {{ ref('sa^', v=) }}", 'sales_orders', "SELECT * FROM {{ ref('sales_orders'^, v=) }}"),
    ("SELECT * FROM {{ ref('sa^') }}WHERE true", 'sales_orders',
     "SELECT * FROM {{ ref('sales_orders') }} AS so^ WHERE true"),
])
def test_ref_completion_replacement_and_caret(tmp_path, marked, label, expected):
    home = project(tmp_path)
    put(home, 'models/anchor.sql', 'select 1 as id')
    manifest(home, {'model.demo.anchor': node('anchor'),
                    'model.pkg.sales_orders.v2': node('sales_orders', package_name='pkg', version=2, latest_version=2)})
    index = DbtIndex(DbtFiles(home), {})
    prefix, tail = marked.split('^')
    text = prefix + tail
    result = complete_dbt(index, text, len(prefix), manual=False)
    item, = (item for item in result.items if item.label == label)
    start = result.context.start if item.start is None else item.start
    end = result.context.end if item.end is None else item.end
    output = text[:start] + item.insert + text[end:]
    caret = start + len(item.insert) - item.cursor_back
    assert output[:caret] + '^' + output[caret:] == expected


@pytest.mark.intellisense
def test_ref_popup_accept_is_one_edit_and_leaves_caret_ready_to_join(tmp_path, parquet_source):
    home = project(tmp_path)
    put(home, 'models/sales_orders.sql', 'select 1 as id')
    path = 'models/report.sql'
    head, tail = "select * from {{ ref('sa", ') }\nwhere true'
    put(home, path, head + tail)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(140, 50)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), path)
            await feedback_ready(app, pilot)
            editor = app.editor
            editor.move_cursor((0, len(head)))
            editor.focus()
            await pilot.press('ctrl+space')
            await pilot.pause()
            assert app.palette.suggestions_visible
            app.palette.highlighted = app.palette.view.labels.index('sales_orders')
            await pilot.press(app.session.completion_keys['completion_accept'])
            accepted = "select * from {{ ref('sales_orders') }} AS so"
            assert editor.text == accepted + '\nwhere true'
            assert editor.cursor_location == (0, len(accepted))
            editor.action_undo()
            assert editor.text == head + tail
            editor.action_redo()
            await pilot.press('space', *'join')
            assert editor.text == accepted + ' join\nwhere true'
            assert not app.session.history

    asyncio.run(scenario())


def test_later_diagnostics_are_reachable_in_lineage_and_problems(tmp_path, d1_source):
    sql = crowded_sql()
    home = project(tmp_path)
    path = 'models/crowded.sql'
    put(home, path, sql)
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(145, 55)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), path)
            expected = app.editor.document.get_location_from_index(sql.rindex('label'))
            app.action_dbt_problems()
            await feedback_ready(app, pilot)

            await choose_action(app, pilot, 'problems')
            await feedback_ready(app, pilot)
            listing = app.query_one('#dbt-problems-list', OptionList)
            assert listing.has_focus
            listing.highlighted = listing.option_count - 1
            assert listing.get_option_at_index(listing.highlighted).id == 'next'
            await pilot.press('enter')
            assert listing.get_option_at_index(0).id == 'previous'
            listing.highlighted = listing.option_count - 1
            assert 'any row in the group' in str(listing.get_option_at_index(listing.highlighted).prompt)
            app.editor.move_cursor((0, 0))
            await pilot.press('enter')
            assert app.editor.cursor_location == expected

    asyncio.run(scenario())


@pytest.mark.parametrize(('source_fixture', 'relation', 'id_type'), [
    ('parquet_source', 'data', 'bigint'), ('d1_source', 'records', 'integer'),
])
def test_native_workspace_lineage_diagnostics_and_rename(tmp_path, request, source_fixture, relation, id_type):
    native = request.getfixturevalue(source_fixture)
    d1 = request.getfixturevalue('d1_harness') if source_fixture == 'd1_source' else None
    home = project(tmp_path)
    base = f'SELECT t.id AS "KeyID" FROM {relation} t\n'
    base_path, report_path = 'models/base.sql', 'models/report.sql'
    base_file = put(home, base_path, base)
    put(home, 'models/labels.sql', f'SELECT t.label AS "KeyID" FROM {relation} t\n')
    report = """{{ config(materialized='view') }}
SELECT a."KEYID" AS record_id, a.missing AS missing,
       replace('x', 'y') AS bad_arity, 'text' AS declared_integer
FROM {{ ref('base') }} a JOIN {{ ref('labels') }} b ON a."KEYID" = b."KEYID"
"""
    report_file = put(home, report_path, report)
    put(home, 'models/properties.yml', '''models:
  - name: report
    columns: [{name: declared_integer, data_type: INTEGER}]
''')
    orphan_file = put(home, 'models/orphans.yml', 'models: [{name: missing_one}, {name: missing_two}]\n')
    app = DataPugApp(Session({native.id: native}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(145, 55)) as pilot:
            await pilot.pause()
            if d1:
                before = list(d1.requests)
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), report_path)
            app.action_dbt_lineage()
            await feedback_ready(app, pilot)


            await choose_action(app, pilot, 'problems')
            await feedback_ready(app, pilot)
            listing = app.query_one('#dbt-problems-list', OptionList)
            prompts = [str(listing.get_option_at_index(i).prompt) for i in range(listing.option_count)]
            assert any('missing' in text for text in prompts)
            assert any('replace' in text for text in prompts)
            assert any('missing_one' in text for text in prompts)
            assert any('missing_two' in text for text in prompts)
            note_index = next(i for i in range(listing.option_count)
                              if 'missing_one' in str(listing.get_option_at_index(i).prompt))
            listing.highlighted = note_index
            await pilot.press('enter')
            assert app._dbt_file['path'] == 'models/orphans.yml' and app.editor.has_focus
            if d1:
                assert d1.requests == before

    asyncio.run(scenario())
    orphan_file.unlink()  # Refactoring requires a clean index, unlike advisory lineage.
    files = DbtFiles(home)
    plan = plan_column_rename(files, base_path, base.index('KeyID'), 'RenamedKey', dialect=native.dialect)
    apply_rename(files, plan)
    assert base_file.read_text() == base.replace('"KeyID"', '"RenamedKey"')
    assert report_file.read_text() == report.replace('a."KEYID"', 'a."RenamedKey"')


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_native_advisory_feedback_uses_known_join_types_and_skips_unknowns(dialect):
    schema = SchemaContext(tables=(TableDef('numbers', columns=(ColumnDef('id', 'integer'),)),
                                   TableDef('strings', columns=(ColumnDef('id', 'text'),))))
    sql = 'SELECT a.id FROM numbers a JOIN strings b ON a.id = b.id'
    problem, = analyze_native_sql(sql, dialect, schema).diagnostics
    assert problem.severity == 'warning' and 'JOIN keys' in problem.message
    assert sql[problem.start:problem.end] == 'id'
    assert not analyze_native_sql(sql.replace('strings', 'unknown'), dialect, schema).diagnostics
    assert not analyze_native_sql(sql.replace('a.id = b.id', 'CAST(a.id AS TEXT) = b.id'), dialect, schema).diagnostics
    syntax = analyze_native_sql('SELECT (1', dialect, schema).diagnostics
    assert syntax and syntax[0].source == 'SQL' and 'Offline syntax check' in syntax[0].message
    bad = 'SELECT a.id FROM numbers a WHERE a.id = ORDER BY a.id'
    assert analyze_native_sql(bad, dialect, schema).diagnostics
    # Native data definitions and routines are outside this conservative SELECT parser.
    assert not analyze_native_sql('CREATE TABLE t (id INTEGER PRIMARY KEY)', dialect, schema).diagnostics
    assert not analyze_native_sql("SELECT '{{ not Jinja }}'", dialect, schema).diagnostics


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_cte_inspection_uses_the_bound_definition_and_output_names(dialect):
    outer = '"same name" ("Key", details) AS NOT MATERIALIZED (\r\n SELECT 1, custom() /* ) , */\r\n)'
    inner = '"same name" AS (SELECT 2 AS other)'
    sql = (f'WITH {outer}\r\nSELECT * FROM "same name" AS outer_ref JOIN '
           f'(WITH {inner} SELECT * FROM "same name") AS nested ON true;\r\n'
           'SELECT * FROM main."same name";')
    result = analyze_native_sql(sql, dialect, SchemaContext())
    previews = [item for item in result.hovers if item.definition is not None]
    assert [(sql[item.start:item.end], sql[slice(*item.definition)],
             [(field.name, field.type) for field in item.fields]) for item in previews] == [
        ('"same name"', outer, [('Key', 'integer'), ('details', '')]),
        ('"same name"', outer, [('Key', 'integer'), ('details', '')]),
        ('outer_ref', outer, [('Key', 'integer'), ('details', '')]),
        ('"same name"', inner, [('other', 'integer')]),
        ('"same name"', inner, [('other', 'integer')]),
        ('nested', f'(WITH {inner} SELECT * FROM "same name")', [('other', 'integer')]),
    ]


def test_cte_inspection_keeps_authored_jinja_and_recursive_unknowns():
    definition = "staged AS (SELECT 1 AS id FROM {{ ref('upstream') }})"
    sql = f"{{{{ config(materialized='view') }}}}\r\nWITH {definition} SELECT * FROM staged"
    previews = [item for item in lint(sql, 'postgres').hovers if item.definition is not None]
    assert [sql[slice(*item.definition)] for item in previews] == [definition, definition]
    assert [(field.name, field.type) for field in previews[-1].fields] == [('id', 'integer')]

    definition = 'seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 3)'
    sql = f'WITH RECURSIVE {definition} SELECT * FROM seq'
    result = analyze_native_sql(sql, 'postgres', SchemaContext())
    previews = [item for item in result.hovers if item.definition is not None]
    assert [sql[slice(*item.definition)] for item in previews] == [definition] * 3
    assert [(field.name, field.type) for field in previews[-1].fields] == [('n', '')]
    assert not result.stars


def test_with_prefixed_write_inspects_cte_without_replacing_query_output():
    definition = 'pending AS (SELECT 1 AS id)'
    sql = f'SELECT 2 AS existing; WITH {definition} DELETE FROM records USING pending WHERE records.id = pending.id'
    result = analyze_native_sql(sql, 'postgres', SchemaContext())
    previews = [item for item in result.hovers if item.definition is not None]
    assert [sql[slice(*item.definition)] for item in previews] == [definition, definition]
    assert [(field.name, field.type) for field in previews[-1].fields] == [('id', 'integer')]
    assert [field.column.name for field in result.columns] == ['existing']


def test_native_feedback_publishes_without_dbt_or_network(tmp_path, d1_source, d1_harness):
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            before = list(d1_harness.requests)
            assert not app.session.dbt_enabled
            sql = 'SELECT a.id FROM records a JOIN records b ON a.id = b.label'
            app.editor.load_text(sql)
            await feedback_ready(app, pilot)
            assert app.dbt_authoring._index is None
            assert 'JOIN keys' in app.editor.dbt_detail(sql.rindex('label'))
            assert app.editor._dbt_marks[0]
            app.editor.load_text('SELECT (1')
            await feedback_ready(app, pilot)
            assert app.editor._dbt_diagnostics[0].source == 'SQL'
            app.editor.load_text('SELECT 1')
            await feedback_ready(app, pilot)
            assert not app.editor._dbt_diagnostics and not app.editor._dbt_marks
            assert d1_harness.requests == before

    asyncio.run(scenario())


@pytest.mark.parametrize('suffix', ['WHERE (', 'WHERE id =', '{% if enabled %}', '{{ unfinished( }}'])
def test_broken_draft_keeps_literal_relation_schemas(tmp_path, suffix):
    home = project(tmp_path)
    put(home, 'models/upstream.sql', 'select 42 as model_id')
    put(home, 'models/sources.yml', '''sources:
  - name: landing
    schema: raw
    tables:
      - name: orders
        columns: [{name: order_id}]
''')
    index = DbtIndex(DbtFiles(home), {}, dialect='postgres')
    orders = TableDef('raw.orders', columns=(ColumnDef('order_id', 'integer'), ColumnDef('amount', 'numeric')))
    buyers = TableDef('"Sales"."Buyers"', columns=(ColumnDef('buyer_id', 'bigint'),))
    schema = SchemaContext((orders, buyers))
    ref, source = "ref('demo', 'upstream')", "source('landing', 'orders')"
    text = (f"select * from {{{{ {ref} }}}} u\r\njoin {{{{ {source} }}}} o on true\r\n"
            f'join {buyers.name} b on true {suffix}')
    result = analyze_file(index, 'models/report.sql', text, 'postgres', schema)
    assert result.diagnostics and not (result.complete or result.stars or result.columns or result.uses)
    for name, columns in [(ref, (ColumnDef('model_id', 'integer'),)), (source, orders.columns), (buyers.name, buyers.columns)]:
        start = text.index(name)
        hit, = [h for h in result.hovers if (h.start, h.end) == (start, start + len(name))]
        assert hit.fields == columns
        if name != buyers.name:
            assert hit.resource_key in index.resources


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_native_schema_hover_survives_unparsed_sql_without_guessing_column_paths(dialect):
    table = TableDef('raw.orders', columns=(ColumnDef('order_id', 'integer'),))
    sql = ("select raw.orders, 'from raw.orders' /* join raw.orders */ from raw.orders as raw "
           "join wrong.orders o on true join raw.orders() f on true where (")
    result = analyze_native_sql(sql, dialect, SchemaContext((table,)))
    assert result.diagnostics and not result.stars and not result.complete
    start = sql.index('raw.orders as')
    assert [(h.start, h.end, h.fields) for h in result.hovers if h.fields] == [
        (start, start + len(table.name), table.columns),
    ]


def test_relation_hover_scrolls_and_traces_exact_model_and_source(tmp_path, parquet_source):
    home = project(tmp_path)
    fields = ''.join(f'          - name: field_{i:02}\n            data_type: INTEGER\n' for i in range(55))
    yaml_path = 'models/source.yml'
    yaml_text = 'sources:\n  - name: raw\n    tables:\n      - name: wide\n        columns:\n' + fields
    # Indent list items relative to columns (the original index reads actual YAML marks).
    put(home, yaml_path, yaml_text)
    model = "SELECT * FROM {{ source('raw', 'wide') }}\n"
    report = "SELECT * FROM {{ ref('upstream') }}\n"
    put(home, 'models/upstream.sql', model)
    put(home, 'models/report.sql', report)
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(150, 60)) as pilot:
            await open_home(app, pilot, home)
            app.open_dbt_file(str(home), 'models/report.sql')
            await feedback_ready(app, pilot)
            editor = app.editor
            popup = editor.parent.query_one(RelationHover)

            async def reveal(token: str):
                row, col = editor.document.get_location_from_index(editor.text.index(token))
                visual = editor.wrapped_document.location_to_offset((row, col))
                offset = (editor.gutter.left + editor.gutter_width + visual.x - editor.scroll_offset.x,
                          editor.gutter.top + visual.y - editor.scroll_offset.y)
                await pilot.hover(editor, offset=offset)
                await pilot.pause(0.56)
                async with asyncio.timeout(3):
                    while not popup.display:
                        await pilot.pause(0.03)
                assert popup.display and editor.has_focus
                assert popup.insight is not None and len(popup.insight.fields) == 55
                assert popup.insight.fields[-1].name == 'field_54'
                body = popup._body.content
                assert isinstance(body, Text) and 'field_00: INTEGER' in body.plain
                style = body.get_style_at_offset(app.console, body.plain.index('INTEGER'))
                assert style.color == editor.get_component_rich_style('query--datatype', partial=True).color
                assert style.italic
                assert popup.max_scroll_y > 0 and popup.size.height <= 18

            await reveal('ref(')
            await pilot.hover(popup, offset=(2, 3))
            await pilot.pause(0.3)
            assert popup.display and editor.has_focus
            popup.post_message(events.MouseScrollDown(popup, 2, 3, 0, 1, 0, False, False, False))
            await pilot.pause()
            assert popup.scroll_y > 0 and popup.display and editor.has_focus
            popup.scroll_home(animate=False, immediate=True)
            await pilot.pause()
            assert await pilot.click(popup._title)
            await feedback_ready(app, pilot)
            assert app._dbt_file['path'] == 'models/upstream.sql'
            assert not popup.display

            await reveal('source(')
            await pilot.hover('#query-actions')
            await pilot.pause(0.3)
            assert not popup.display
            await reveal('source(')
            # A newer disk revision must not be mistaken for the indexed row.
            put(home, yaml_path, '\n' + yaml_text)
            await pilot.click(popup._title)
            await feedback_ready(app, pilot)
            assert app._dbt_file['path'] == 'models/upstream.sql'
            await reveal('source(')
            assert await pilot.click(popup._title)
            await feedback_ready(app, pilot)
            assert app._dbt_file['path'] == yaml_path
            assert editor.cursor_location == (4, 0) and editor.has_focus

    asyncio.run(scenario())


def test_hover_f12_and_ctrl_click_share_indexed_local_definitions(tmp_path, parquet_source, monkeypatch):
    home = project(tmp_path)
    csv = 'seeds/colors.csv'
    put(home, csv, 'id,name\n1,red\n')
    put(home, 'models/legacy.sql', 'select 1 as id')
    put(home, 'models/versions.yml', 'models: [{name: orders, versions: [{v: 1, defined_in: legacy}]}]\n')
    put(home, 'models/ignored.sql', 'select 7 as id')
    put(home, '.dbtignore', 'models/ignored.sql\n')
    report = 'models/report.sql'
    sql = ("select * from {{ ref('colors') }}\nunion all select * from {{ ref('orders', v=1) }}\n"
           "union all select * from {{ ref('ignored') }}\n")
    put(home, report, sql)
    monkeypatch.setattr('datapug_dbt.dbt.render_template', lambda *a, **k: pytest.fail('Navigation rendered project Jinja'))
    app = DataPugApp(Session({parquet_source.id: parquet_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(150, 60)) as pilot:
            await open_home(app, pilot, home)
            editor = app.editor

            async def locate(word):
                app.open_dbt_file(str(home), report)
                await feedback_ready(app, pilot)
                location = editor.document.get_location_from_index(sql.index(word))
                editor.move_cursor(location)
                visual = editor.wrapped_document.location_to_offset(location)
                return (editor.gutter.left + editor.gutter_width + visual.x - editor.scroll_offset.x,
                        editor.gutter.top + visual.y - editor.scroll_offset.y)

            cell = await locate('colors')
            await pilot.hover(editor, offset=cell)
            popup = editor.parent.query_one(RelationHover)
            await pilot.pause(0.56)
            async with asyncio.timeout(3):
                while not popup.display:
                    await pilot.pause(0.03)
            assert popup.display and popup.insight is not None
            assert [f.name for f in popup.insight.fields] == ['id', 'name']
            await pilot.click(popup._title)
            assert app._dbt_file['path'] == csv

            # F12 immediately after restoring the page must not lose the request
            # while feedback for the previously selected seed is still current.
            app.open_dbt_file(str(home), report)
            editor.move_cursor(editor.document.get_location_from_index(sql.index('colors')))
            await pilot.press('f12')
            async with asyncio.timeout(3):
                while app._dbt_file['path'] == report:
                    await app.workers.wait_for_complete()
                    await pilot.pause()
            assert app._dbt_file['path'] == csv
            cell = await locate('orders')
            await pilot.click(editor, offset=cell, control=True)
            assert app._dbt_file['path'] == 'models/legacy.sql'
            await locate('ignored')
            await pilot.press('f12')
            assert app._dbt_file['path'] == report
            assert 'No local definition' in str(app.query_one('#status').content)

            # A newer page selection wins over an outstanding definition request.
            app.dbt_authoring.invalidate()
            assert app.dbt_authoring.open_definition(sql.index('colors'))
            app.open_dbt_file(str(home), 'models/legacy.sql')
            await app.workers.wait_for_complete()
            assert app._dbt_file['path'] == 'models/legacy.sql'

    asyncio.run(scenario())


def test_native_cte_hover_and_selection_show_definition_without_querying_d1(tmp_path, d1_source, d1_harness):
    app = DataPugApp(Session({d1_source.id: d1_source}, data_dir=tmp_path / 'workspace'))

    async def scenario():
        async with app.run_test(size=(140, 50)) as pilot:
            await pilot.pause()
            before = list(d1_harness.requests)
            assert not app.session.dbt_enabled
            definition = 'recent(record_id) AS (\n' + '-- keep this comment\n' * 20 + 'SELECT id FROM records\n)'
            sql = f'WITH {definition}\nSELECT * FROM recent'
            editor = app.editor
            editor.load_text(sql)
            await feedback_ready(app, pilot)
            popup = editor.parent.query_one(RelationHover)

            def cell(location):
                visual = editor.wrapped_document.location_to_offset(location)
                return (editor.gutter.left + editor.gutter_width + visual.x - editor.scroll_offset.x,
                        editor.gutter.top + visual.y - editor.scroll_offset.y)

            def assert_preview():
                assert popup.display and editor.has_focus
                body = popup._body.content
                assert isinstance(body, Text)
                assert definition in body.plain
                assert 'record_id: integer' in body.plain.lower()
                assert popup.max_scroll_y > 0

            await pilot.hover(editor, offset=cell((0, len('WITH '))))
            await pilot.pause(0.56)
            async with asyncio.timeout(3):
                while not popup.display:
                    await pilot.pause(0.03)
            assert_preview()
            await pilot.press('escape')
            assert not popup.display

            row = editor.document.line_count - 1
            start = (row, len('SELECT * FROM '))
            end = (row, len(editor.document[row]))
            editor.move_cursor(start)  # Scroll the relation reference into the fixed-height editor pane.
            await pilot.pause()
            assert await pilot.mouse_down(editor, offset=cell(start))
            await pilot.hover(editor, offset=cell(end))
            await pilot.mouse_up(editor, offset=cell(end))
            await pilot.pause()
            assert editor.selected_text == 'recent'
            assert_preview()
            await pilot.press('alt+down')
            await pilot.pause()
            assert popup.scroll_y > 0 and editor.selected_text == 'recent'

            await pilot.press('right', 'f9')  # Caret immediately after the CTE name.
            await pilot.pause()
            assert_preview()
            editor.load_text('SELECT 1')
            await feedback_ready(app, pilot)
            assert not popup.display
            assert d1_harness.requests == before

    asyncio.run(scenario())
