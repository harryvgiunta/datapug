"""PostgreSQL catalog edges: conflict arbiters and overload identity."""
from __future__ import annotations

import asyncio

import pytest
from textual.widgets import TabbedContent, Tree

from datapug.completion.engine import complete
from datapug.engine import EngineError, postgres_definition, refresh_source_schema, transaction_open
from datapug.sql import IndexDef, SchemaContext, TableDef, relation_parts
from datapug.tui.app import DataPugApp
from datapug.tui.query_editor import RelationHover
from datapug.tui.session import Session
from tests.test_dbt_analysis import feedback_ready
from tests.test_native_engine import postgres_source
from tests.test_routine_metadata import named, postgres_routine_source


def test_conflict_completion_excludes_indexes_that_cannot_arbitrate_the_bare_keys():
    schema = SchemaContext((TableDef('"public"."Target"', indexes=(
        IndexDef('"public"."standalone"', "btree", ("Tenant ID", "id"), ("payload",), unique=True),
        IndexDef('"public"."partial"', "btree", ("state",), unique=True, partial=True),
        IndexDef('"public"."expression"', "btree", (None,), unique=True),
        IndexDef('"public"."invalid"', "btree", ("id",), unique=True, valid=False),
        IndexDef('"public"."deferred"', "btree", ("slug",), unique=True, immediate=False),
        IndexDef('"public"."overlapping"', "btree", ("slug",), unique=True),
        IndexDef('"public"."nonunique"', "btree", ("payload",)),
    )), TableDef('"other"."Target"', indexes=(
        IndexDef('"other"."unique_other"', "btree", ("wrong",), unique=True),
    ))), default_schema="public")
    sql = 'WITH "Target" AS (SELECT 1) INSERT INTO "Target" SELECT 1 ON CONFLICT '
    assert [item.insert for item in complete(sql, len(sql), schema).items] == ['("Tenant ID", id)']
    sql += '("Ten") DO NOTHING'
    caret = sql.index('Ten') + len('Ten')
    result = complete(sql, caret, schema)
    item, = result.items
    assert sql[:result.context.start] + item.insert + sql[result.context.end:] == (
        'WITH "Target" AS (SELECT 1) INSERT INTO "Target" SELECT 1 ON CONFLICT ("Tenant ID", id) DO NOTHING'
    )


def test_definition_uses_pinned_overload_and_leaves_user_transaction_open(postgres_routine_source):
    source = postgres_routine_source
    source.con.execute("""
        CREATE FUNCTION pg_temp.definition_target(integer) RETURNS integer
        LANGUAGE SQL AS $$ SELECT 1 / 0 $$;
        CREATE FUNCTION pg_temp.definition_target(text) RETURNS text
        LANGUAGE SQL AS $$ SELECT 'another overload'::text $$
    """)
    refresh_source_schema(source)
    target = next(r for r in named(source, "definition_target") if r.parameter_types == ("integer",))
    source.con.execute("BEGIN")
    try:
        source.con.execute("INSERT INTO pg_temp.completion_result VALUES (1, 'keep')")
        assert "1 / 0" in postgres_definition(source, "routine", target.name, oid=target.oid)
        source.con.execute("DROP FUNCTION pg_temp.definition_target(integer)")
        with pytest.raises(EngineError, match="no longer visible"):
            postgres_definition(source, "routine", target.name, oid=target.oid)
        assert transaction_open(source)
        assert source.con.execute("SELECT label FROM pg_temp.completion_result").fetchone() == ("keep",)
    finally:
        source.con.execute("ROLLBACK")


@pytest.mark.intellisense
def test_alias_jump_reveals_the_exact_postgres_partition(postgres_source):
    source = postgres_source
    source.con.execute("CREATE TEMP TABLE alias_root(item_id int) PARTITION BY RANGE(item_id)")
    source.con.execute("CREATE TEMP TABLE alias_child PARTITION OF alias_root FOR VALUES FROM (0) TO (10)")
    refresh_source_schema(source)
    child, = (name for name in source.datasets if relation_parts(name)[-1] == "alias_child")
    parent = source.datasets[child]["partition_parent"]
    session = Session({source.id: source})
    session.update_settings(panes={"schema": False})
    query = f"SELECT a.item_id FROM {child} AS a"

    async def scenario():
        app = DataPugApp(session)
        async with app.run_test(size=(140, 48)) as pilot:
            app.editor.load_text(query)
            app.editor.move_cursor((0, query.index('item_id')))
            app.editor.focus()
            await feedback_ready(app, pilot)
            await pilot.press(*(['shift+right'] * len('item_id')))
            popup = app.editor.parent.query_one(RelationHover)
            assert popup.display and app.editor.selected_text == 'item_id'
            origin = popup._body.content.plain
            assert 'alias_child' in origin and 'item_id' in origin and 'alias_root' not in origin
            assert not popup._title.has_class('definition-link') and app.editor.has_focus
            app.editor.move_cursor((0, len('SELECT ')))
            await pilot.press("f12")
            await pilot.pause()
            tree = app.query_one("#schema-tree", Tree)
            assert app.query_one("#explorer-tabs", TabbedContent).active == "tab-schema" and tree.has_focus
            node = tree.cursor_node
            assert node is not None and node.data["name"] == child and node.is_expanded
            assert node.parent.data["name"] == "Partitions" and node.parent.parent.data["name"] == parent
            assert app.editor.text == query and not session.history

    asyncio.run(scenario())
