"""Server-authoritative relation binding for completion, hover and catalog navigation."""
from uuid import uuid4

import pytest

from datapug.completion.engine import complete
from datapug_dbt.dbt_analysis import analyze_native_sql
from datapug.engine import EngineError, transaction_open
from datapug.schema_cache import capture_schema
from datapug.sql import ColumnDef, PgVisibility, SchemaContext, TableDef, quote_identifier, relation_name
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source


def assert_binding(schema, name, table, column=None):
    assert (bound.name if (bound := schema.table_by_name(name)) else None) == table
    draft = f'SELECT x. FROM {name} AS x'
    completion = complete(draft, len('SELECT x.'), schema)
    assert {f.table for r in completion.context.relations for f in r.fields} == ({table} if table else set())
    assert {offer.label for offer in completion.items if offer.kind == 'column'} == ({f'x.{column}'} if table else set())
    feedback = analyze_native_sql(f'SELECT x.{column or "id"} FROM {name} AS x', 'postgres', schema)
    # The alias hover's catalog_name is the destination used by F12.
    assert {h.catalog_name for h in feedback.hovers if h.alias and h.catalog_name} == ({table} if table else set())


def test_off_path_unique_and_unknown_cache_never_supply_alias_fields_or_definition():
    table = TableDef('reporting.orders', columns=(ColumnDef('total', 'integer'),))
    for visibility in (None, PgVisibility(), PgVisibility(('pg_catalog', 'public'))):
        schema = SchemaContext((table,), default_schema='public', pg_visibility=visibility)
        assert_binding(schema, 'orders', None)
        assert_binding(schema, 'reporting.orders', table.name, 'total')
    cached = SchemaContext((table,), default_schema='reporting', pg_visibility=PgVisibility())
    assert_binding(cached, 'orders', None)


def test_path_changes_temp_precedence_and_rollback_to_savepoint(postgres_source):
    source = postgres_source
    session = Session({source.id: source})
    first, second = ('path_' + uuid4().hex for _ in range(2))
    leaf = 'orders_' + uuid4().hex
    r1, r2 = relation_name(first, leaf), relation_name(second, leaf)
    cache = session._schema_cache.path
    before = cache.read_bytes()

    def run(sql):
        result = session.run(sql, record=False)
        assert result.ok, result.error

    def bound(table, column):
        row = source.con.execute('SELECT n.nspname, c.relname FROM pg_catalog.pg_class c '
                                 'JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace '
                                 'WHERE c.oid = pg_catalog.to_regclass(%s)', (leaf,)).fetchone()
        assert (relation_name(*row) if row else None) == table
        assert_binding(session.schema, leaf, table, column)

    run('BEGIN')
    try:
        for ns, physical, column in ((first, r1, 'first_field'), (second, r2, 'second_field')):
            source.con.execute(f'CREATE SCHEMA {quote_identifier(ns)}')
            source.con.execute(f'CREATE TABLE {physical} ({column} integer)')
        run(f'SET search_path TO {first}, {second}')
        assert session.schema.pg_visibility.search_path[-2:] == (first, second)
        bound(r1, 'first_field')
        run('SAVEPOINT before_local')
        run(f'SET LOCAL search_path TO {second}, {first}')
        bound(r2, 'second_field')
        run(f'CREATE TEMP TABLE {leaf} (temp_field integer)')
        temporary = next(name for name, meta in source.datasets.items() if meta['temp'] and name.endswith(f'."{leaf}"'))
        bound(temporary, 'temp_field')
        run(f'SET LOCAL search_path TO {second}, pg_temp, {first}')
        bound(r2, 'second_field')
        assert_binding(session.schema, f'pg_temp.{leaf}', temporary, 'temp_field')
        run('ROLLBACK TO before_local')
        bound(r1, 'first_field')
        run('RESET search_path')
        bound(None, None)
        assert transaction_open(source) and capture_schema(source) is None
        assert cache.read_bytes() == before
    finally:
        run('ROLLBACK')
    assert not transaction_open(source)
    bound(None, None)
    initial = session.schema.pg_visibility.search_path
    run('BEGIN')
    try:
        run('SET LOCAL search_path TO pg_catalog')
        assert 'public' not in session.schema.pg_visibility.search_path
        run('COMMIT')
        assert session.schema.pg_visibility.search_path == initial
    finally:
        if transaction_open(source):
            run('ROLLBACK')


def test_scoped_discovery_uses_literal_namespace_and_native_shadow_visibility(postgres_source):
    source = postgres_source
    session = Session({source.id: source})
    first, second = 'Case; ' + uuid4().hex, 'Other ' + uuid4().hex
    r1, r2 = relation_name(first, 'items'), relation_name(second, 'items')
    source.con.execute('BEGIN')
    try:
        for ns, table in ((first, r1), (second, r2)):
            source.con.execute(f'CREATE SCHEMA {quote_identifier(ns)}')
            source.con.execute(f'CREATE TABLE {table} (id integer)')
        source.con.execute(f'SET LOCAL search_path TO {quote_identifier(first)}, {quote_identifier(second)}')
        path = source.con.execute('SHOW search_path').fetchone()
        session.reload_schema(source, namespace=second)
        assert set(source.datasets) == {r2}
        assert_binding(session.schema, 'items', None)
        assert_binding(session.schema, r2, r2, 'id')
        assert capture_schema(source) is None
        assert source.con.execute('SHOW search_path').fetchone() == path
        with pytest.raises(EngineError, match='unavailable'):
            session.reload_schema(source, namespace=second + ' typo')
        assert transaction_open(source)
        assert set(source.datasets) == {r2}
        assert 'unknown' in session.schema_cache_info()
        session.reload_schema(source)
        assert_binding(session.schema, 'items', r1, 'id')
    finally:
        source.con.execute('ROLLBACK')


def test_restricted_role_cannot_bind_past_inaccessible_shadow(postgres_source):
    source = postgres_source
    restricted, later = (prefix + uuid4().hex for prefix in ('reader_', 'later_'))
    earlier = restricted  # PostgreSQL expands "$user" under the effective role.
    session = Session({source.id: source})
    source.con.execute('BEGIN')
    try:
        source.con.execute(f'CREATE ROLE {restricted} NOLOGIN')
        for ns in (earlier, later):
            source.con.execute(f'CREATE SCHEMA {ns}')
            source.con.execute(f'GRANT USAGE ON SCHEMA {ns} TO {restricted}')
            source.con.execute(f'CREATE TABLE {ns}.shadowed (allowed integer, denied text)')
        source.con.execute(f'GRANT SELECT (allowed) ON {later}.shadowed TO {restricted}')
        source.con.execute(f'SET LOCAL ROLE {restricted}')
        source.con.execute(f'SET LOCAL search_path TO "$user", {later}')
        session.reload_schema(source)
        assert session.schema.pg_visibility.search_path[-2:] == (earlier, later)
        assert relation_name(earlier, 'shadowed') not in source.datasets
        target = relation_name(later, 'shadowed')
        assert [c.name for c in source.datasets[target]['columns']] == ['allowed']
        assert_binding(session.schema, 'shadowed', None)
        assert_binding(session.schema, target, target, 'allowed')
        session.reload_schema(source, namespace=later)
        assert_binding(session.schema, 'shadowed', None)
        assert set(source.datasets) == {target}
        assert session.run('RESET ROLE', record=False).ok
        source.con.execute(f'REVOKE USAGE ON SCHEMA {later} FROM {restricted}')
        changed = session.run(f'SET LOCAL ROLE {restricted}', record=False)
        assert changed.ok and 'not refreshed' in changed.status
        assert transaction_open(source) and not session.schema.tables
        assert_binding(session.schema, target, None)
    finally:
        source.con.execute('ROLLBACK')


def test_scoped_refresh_dialog_returns_exact_name_only():
    import asyncio
    from textual.app import App
    from textual.widgets import Button, Input
    from datapug.tui.catalog import PgSchemaRefreshScreen

    async def scenario():
        app = App()
        submitted = []
        async with app.run_test(size=(64, 20)) as pilot:
            app.push_screen(PgSchemaRefreshScreen(''), submitted.append)
            await pilot.pause()
            field = app.screen.query_one(Input)
            button = app.screen.query_one('#pg-schema-refresh', Button)
            assert field.has_focus and button.disabled
            field.value = 'bad\x00name'
            await pilot.pause()
            assert button.disabled
            await pilot.press('enter')
            assert not submitted
            field.value = ' Exact; Schema " '
            await pilot.pause()
            assert not button.disabled
            await pilot.press('enter')
            await pilot.pause()
            assert submitted == [' Exact; Schema " ']

    asyncio.run(scenario())
