"""Navigate real PostgreSQL catalog objects without executing their definitions."""
from uuid import uuid4

from textual.widgets import Input, Static, TabbedContent, TextArea, Tree

from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_native_engine import postgres_source as postgres_source
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action


@async_test
async def test_catalog_branches_deparse_selected_objects_and_reject_stale_rows(postgres_source):
    src = postgres_source
    schema = "menu_" + uuid4().hex
    s = f'"{schema}"'
    app = DataPugApp(Session({src.id: src}))
    async with app.run_test(size=(150, 52)) as pilot:
        sql = "select 'never executed'"
        app.editor.load_text(sql)
        src.con.execute("BEGIN")
        try:
            src.con.execute(f'''CREATE SCHEMA {s};
                CREATE TABLE {s}.items(id int);
                CREATE INDEX ix_items ON {s}.items(id);
                CREATE VIEW {s}.report AS SELECT 43 AS value;
                CREATE MATERIALIZED VIEW {s}.saved_report AS SELECT 61 AS value;
                CREATE SEQUENCE {s}.serials START 47;
                CREATE COLLATION {s}.local_c FROM "C";
                CREATE DOMAIN {s}.positive AS integer CHECK (VALUE > 0);
                CREATE TYPE {s}.measurement AS (quantity integer, label text);
                CREATE FUNCTION {s}.explode() RETURNS int LANGUAGE SQL AS 'SELECT 1 / 0';
                CREATE AGGREGATE {s}.sum_local(int) (sfunc = int4pl, stype = int, initcond = '0');''')
            await choose_action(app, pilot, "refresh-pg-schema")
            app.screen.query_one(Input).value = schema
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert await pilot.click(app.query_one("#explorer-tabs", TabbedContent).get_tab("tab-schema"))
            tree = app.query_one("#schema-tree", Tree)

            async def enter(node):
                tree.focus()
                tree.move_cursor(node)
                await pilot.press("enter")
                await app.workers.wait_for_complete()
                await pilot.pause()

            def child(parent, name):
                labels = {n.label.plain.split('  ')[0].split(' (')[0]: n for n in parent.children}
                return labels[name]

            async def definition(node, signature):
                await enter(node)
                viewer = app.screen.query_one("#catalog-definition-text", TextArea)
                assert viewer.read_only and signature in viewer.text, viewer.text
                await pilot.press("escape")
                assert tree.has_focus and app.editor.text == sql and not app.session.history

            for name, signature in (("report", "43 AS value"), ("saved_report", "61 AS value")):
                dataset = child(tree.root, f'{s}."{name}"')
                await enter(dataset)
                await definition(child(dataset, "View query"), signature)
            table = child(tree.root, f'{s}."items"')
            await enter(table)
            indexes = child(table, "Indexes")
            await enter(indexes)
            await definition(child(indexes, f'{s}."ix_items"'), "USING btree (id)")

            for group, entries in (("Sequences", (("serials", "START WITH 47"),)),
                                   ("Collations", (("local_c", "Provider: libc"),)),
                                   ("Types", (("positive", "AS integer"), ("measurement", "quantity integer"))),
                                   ("Routines", (("explode", "SELECT 1 / 0"),))):
                branch = child(tree.root, group)
                await enter(branch)
                namespace, = branch.children
                await enter(namespace)
                for name, signature in entries:
                    row = child(namespace, f'{s}."{name}"' + ("()" if group == "Routines" else ""))
                    if name == "measurement":
                        await enter(row)
                        await enter(child(row, "quantity"))
                        assert tree.has_focus and app.editor.text == sql
                        row = child(row, "Definition")
                    await definition(row, signature)
                    if name == "serials":
                        src.con.execute(f"DROP SEQUENCE {s}.serials")
                        await enter(row)
                        assert "no longer visible" in str(app.query_one("#status", Static).content)
                    elif name == "explode":
                        aggregate = next(n for n in namespace.children if '."sum_local"(' in n.label.plain)
                        await enter(aggregate)
                        assert tree.has_focus and app.editor.text == sql and not app.session.history
        finally:
            src.con.execute("ROLLBACK")


@async_test
async def test_extension_viewer_reads_installed_version_but_cannot_use_disconnected_handle(postgres_source):
    src = postgres_source
    name, version = src.con.execute("SELECT extname, extversion FROM pg_extension ORDER BY extname LIMIT 1").fetchone()
    app = DataPugApp(Session({src.id: src}))
    async with app.run_test(size=(140, 50)) as pilot:
        app.editor.load_text("select 'retained'")
        tree = app.query_one("#schema-tree", Tree)
        assert await pilot.click(app.query_one("#explorer-tabs", TabbedContent).get_tab("tab-schema"))
        group = next(n for n in tree.root.children if n.label.plain.startswith("Extensions ("))
        tree.focus()
        tree.move_cursor(group)
        await pilot.press("enter")
        item = next(n for n in group.children if n.label.plain.split('  ')[0] == f'"{name}"')
        tree.move_cursor(item)
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        await pilot.pause()
        viewer = app.screen.query_one("#catalog-definition-text", TextArea)
        assert viewer.read_only and f"Installed version: {version}" in viewer.text.splitlines()
        await pilot.press("escape")
        src.con.close()
        assert tree.has_focus and tree.cursor_node is item
        await pilot.press("enter")
        assert "Reconnect to PostgreSQL" in str(app.query_one("#status", Static).content)
        assert app.editor.text == "select 'retained'" and not app.session.history
