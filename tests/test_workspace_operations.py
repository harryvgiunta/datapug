"""Workspace regressions at the draft/connection/driver boundaries."""
from __future__ import annotations

import asyncio
import os
from threading import Event

import psycopg
import pytest
from textual.widgets import Button, Input, OptionList, Static, TabbedContent, TextArea, Tree

from datapug.ai.context import AIProposal, AIQuery
from datapug.engine import close_source
from datapug.source_keys import profile_key
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_d1_session import postgres_profile
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home
from tests.test_native_engine import postgres_source
from tests.test_native_tui import async_test
from tests.toolbar_support import action_available, assert_empty_editor, choose_action


@async_test
async def test_pages_keep_creation_order_across_open_search_proposal_and_restore(parquet_source, tmp_path):
    session = Session({parquet_source.id: parquet_source}, data_dir=tmp_path)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        listing = app.query_one("#pages-list", OptionList)

        def visible():
            return [option.id for option in listing.options]

        first = app._document_identity
        app.editor.load_text("SELECT 'match first'")
        await choose_action(app, pilot, "query-new")
        middle = app._document_identity
        app.editor.load_text("SELECT 'middle'")
        await choose_action(app, pilot, "query-new")
        last = app._document_identity
        app.editor.load_text("SELECT 'match last'")
        app.open_page(middle)
        assert visible() == [first, middle, last]
        search = app.query_one("#page-search", Input)
        search.value = "match"
        await pilot.pause()
        assert visible() == [first, last]
        search.value = ""
        app._apply_ai_document(AIProposal("", queries=(AIQuery("A", "SELECT 1"), AIQuery("B", "SELECT 2"), AIQuery("C", "SELECT 3"))))
        await pilot.pause()
        pages = session.workspace["pages"]
        assert visible() == [page["id"] for page in pages]
        assert visible()[:3] == [first, middle, last]
        assert [page["title"] for page in pages[3:]] == ["B", "C"]
        assert pages[1]["title"] == "A"
        ids = visible()
        app.open_page(first)
        assert visible() == ids
    assert [page["id"] for page in Session(data_dir=tmp_path).workspace["pages"]] == ids


@async_test
async def test_pinned_model_and_query_switch_without_explorer_and_restore(parquet_source, d1_source, tmp_path):
    root = project(tmp_path)
    model_path = "models/check.sql"
    model = put(root, model_path, "select 1 as id\n")
    sources = {src.id: src for src in (parquet_source, d1_source)}
    home = tmp_path / "workspace"
    app = DataPugApp(Session(sources, data_dir=home))
    async with app.run_test(size=(145, 50)) as pilot:
        await open_home(app, pilot, root)
        raw_id = app._document_identity
        sql = "SELECT id FROM data"
        app.editor.load_text(sql)
        app.editor.move_cursor((0, 7))
        pin = app.query_one("#page-pin", Button)
        assert pin.render_line(0).text.strip() == "Pin"
        assert await pilot.click("#page-pin")
        await pilot.pause()
        current = app.query_one("#active-page-tab")
        assert current.is_on_screen
        assert not list(app.query(".pinned-page")) and str(app.query_one("#page-title", Static).content) == sql
        app.open_dbt_file(str(root), model_path)
        model_id = app._document_identity
        app.editor.move_cursor((0, 9))
        await pilot.press("alt+p")
        await pilot.pause()
        tabs = list(app.query(".pinned-page"))
        assert [(tab.name, str(tab.label)) for tab in tabs] == [(raw_id, sql)]
        assert app.query_one("#file-mark").is_on_screen and str(app.query_one("#dbt-file-path", Static).content) == model_path
        tab, = tabs
        assert tab.region.y == current.region.y and tab.region.height == current.region.height == 2
        assert tab.parent.region.right <= current.region.x
        y = current.region.bottom - 1
        active_rule = app.screen.get_style_at(current.region.x + 1, y)
        inactive_rule = app.screen.get_style_at(tab.region.x + 1, y)
        assert active_rule.color is not None and inactive_rule.color is not None and active_rule.color != inactive_rule.color
        assert app.query_one("#page-pin-bar").region.bottom == app.query_one("#query-toolbar").region.y
        assert pin.render_line(0).text.strip() == "Unpin" and "Unpin Page" in str(pin.tooltip)
        assert await pilot.click(tab, offset=(1, 1))  # The underline is part of the tab's hit target.
        await pilot.pause()  # Wait for the previous compact tab's asynchronous removal.
        other, = app.query(".pinned-page").results(Button)
        assert other.name == model_id and other.label.plain == "check" and str(other.tooltip) == model_path
        assert current.region.right <= other.parent.region.x
        assert app.editor.text == sql and app.editor.cursor_location == (0, 7)
        assert app.query_one("#explorer-tabs", TabbedContent).active == "tab-dbt"
        assert await pilot.click("#explorer-close")
        await pilot.press("ctrl+pagedown")
        assert app._document_identity == model_id and app.editor.cursor_location == (0, 9)
        assert app.editor.text == model.read_text() and not app.pane_visible("schema")
        assert app.select_source(d1_source.id)
        await pilot.pause()
        assert not list(app.query(".pinned-page"))
        assert app.select_source(parquet_source.id)
        assert not app.session.history

    restored = DataPugApp(Session(sources, data_dir=home))
    async with restored.run_test(size=(145, 50)) as pilot:
        await pilot.pause()
        assert restored._document_identity == model_id and [tab.name for tab in restored.query(".pinned-page")] == [raw_id]
        await pilot.press("ctrl+pageup")
        assert restored._document_identity == raw_id and restored.editor.cursor_location == (0, 7)
        assert await pilot.click("#page-pin")
        await pilot.pause()
        assert [tab.name for tab in restored.query(".pinned-page")] == [model_id]
        assert restored._document_identity == raw_id and restored.editor.text == sql
        assert restored.query_one("#page-pin", Button).render_line(0).text.strip() == "Pin"
        assert restored.query_one("#pages-list", OptionList).get_option(raw_id) is not None
        assert not restored.session.history
        assert await pilot.click(restored.query_one(".pinned-page", Button))
        await pilot.press("alt+p")
        assert restored.query_one("#active-page-tab").is_on_screen and not list(restored.query(".pinned-page"))
        assert restored._document_identity == model_id and restored.editor.text == model.read_text()
    saved = {page["id"]: page for page in Session(sources, data_dir=home).workspace["pages"]}
    assert not saved[raw_id]["pinned"] and not saved[model_id]["pinned"]


@async_test
async def test_selecting_middle_or_last_file_expands_only_its_slot(tmp_path):
    root = project(tmp_path)
    paths = ("models/first.sql", "tests/middle.sql", "tests/last.sql")
    for path in paths:
        put(root, path, "select 1\n")
    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(150, 40)) as pilot:
        for path in paths:
            app.open_dbt_file(str(root), path)
            await pilot.press("alt+p")
        current = app.query_one("#active-page-tab")

        def check_order(selected):
            assert str(app.query_one("#dbt-file-path", Static).content) == selected
            tabs = {str(button.tooltip): button.parent for button in app.query(".pinned-page")}
            assert selected not in tabs
            tabs[selected] = current
            assert tuple(sorted(tabs, key=lambda path: tabs[path].region.x)) == paths
            assert all(tabs[path].region.width < current.region.width for path in tabs if path != selected)
            assert all(app.screen.get_widget_at(*tab.region.center)[0] in (tab, *tab.walk_children()) for tab in tabs.values())

        check_order(paths[2])
        middle = next(button for button in app.query(".pinned-page") if str(button.tooltip) == paths[1])
        assert await pilot.click(middle)
        check_order(paths[1])
        await pilot.press("ctrl+pageup")
        check_order(paths[0])
        await pilot.press("ctrl+pageup")  # Wrap from first to last without reordering.
        check_order(paths[2])
        await pilot.press("ctrl+n")
        pins = list(app.query(".pinned-page"))
        assert tuple(str(button.tooltip) for button in sorted(pins, key=lambda b: b.region.x)) == paths
        assert pins[-1].parent.region.right <= current.region.x
        assert await pilot.click("#dbt-close-file")
        check_order(paths[2])


@async_test
async def test_close_background_pin_preserves_drafts_and_skips_it_on_restore(parquet_source, tmp_path):
    sources = {parquet_source.id: parquet_source}
    app = DataPugApp(Session(sources, data_dir=tmp_path))
    async with app.run_test(size=(130, 40)) as pilot:
        first = app._document_identity
        app.editor.load_text("select 'first'")
        await pilot.press("alt+p", "ctrl+n")
        closed = app._document_identity
        app.editor.load_text("select 'keep this draft'")
        app.editor.move_cursor((0, 5))
        await pilot.press("alt+p", "ctrl+n")
        current = app._document_identity
        app.editor.load_text("select 'current'")
        await pilot.press("alt+p")
        app.editor.insert(" -- editing", (0, len(app.editor.text)))
        app.editor.move_cursor((0, 7))
        close = next(button for button in app.query(".pinned-page-close") if button.name == closed)
        assert await pilot.click(close)
        assert app._document_identity == current and app.editor.has_focus
        assert app.editor.text == "select 'current' -- editing" and app.editor.cursor_location == (0, 7)
        assert [tab.name for tab in app.query(".pinned-page")] == [first]
        assert not app.session.history

    restored = DataPugApp(Session(sources, data_dir=tmp_path))
    async with restored.run_test(size=(130, 40)) as pilot:
        assert restored._document_identity == current and [tab.name for tab in restored.query(".pinned-page")] == [first]
        assert await pilot.click("#dbt-close-file")
        assert restored._document_identity == first  # The closed background tab is not a fallback.
        assert restored.query_one("#pages-list", OptionList).get_option(closed) is not None
        restored.open_page(closed)
        assert restored.editor.text == "select 'keep this draft'" and restored.editor.cursor_location == (0, 5)
        assert not restored._active_page()["pinned"]


@async_test
async def test_closed_query_stays_empty_across_sources_and_restart(parquet_source, d1_source, tmp_path):
    sources = {src.id: src for src in (parquet_source, d1_source)}
    draft = "SELECT 'reopen this draft'"
    app = DataPugApp(Session(sources, data_dir=tmp_path))
    async with app.run_test(size=(130, 44)) as pilot:
        assert app.select_source(d1_source.id)
        app.editor.load_text("SELECT 'other connection'")
        assert app.select_source(parquet_source.id)
        app.editor.load_text(draft)
        await pilot.press("alt+p")
        listing = app.query_one("#pages-list", OptionList)
        archived = [option.id for option in listing.options]
        draft_id = app._document_identity
        assert app._active_page()["pinned"] and app.query_one("#active-page-tab").is_on_screen
        assert not list(app.query(".pinned-page"))
        await choose_action(app, pilot, "dbt-close-file")
        assert_empty_editor(app)
        assert not any(tab.is_on_screen for tab in app.query(".pinned-page"))
        await pilot.press("x", "f5", "ctrl+enter", "alt+w")
        await app.workers.wait_for_complete()
        assert_empty_editor(app)
        assert [option.id for option in listing.options] == archived and not app.session.history

        assert app.select_source(d1_source.id)
        await pilot.pause()
        assert app.editor.is_on_screen and app.editor.text == "SELECT 'other connection'"
        assert app.select_source(parquet_source.id)
        await pilot.pause()
        assert_empty_editor(app)

    restored = DataPugApp(Session(sources, data_dir=tmp_path))
    async with restored.run_test(size=(130, 44)) as pilot:
        assert_empty_editor(restored)
        tabs = restored.query_one("#explorer-tabs", TabbedContent)
        assert await pilot.click(tabs.get_tab("tab-pages"))
        listing = restored.query_one("#pages-list", OptionList)
        assert [option.id for option in listing.options] == archived
        listing.highlighted = listing.get_option_index(draft_id)
        listing.focus()
        await pilot.press("enter")
        assert restored.editor.has_focus and restored.editor.text == draft
        assert not any(tab.is_on_screen for tab in restored.query(".pinned-page"))
        assert not restored.session.history


@async_test
async def test_single_file_pin_and_overflow_remain_clickable_in_narrow_header(tmp_path):
    root = project(tmp_path)
    path = "models/accounting/monthly_revenue_breakdown.sql"
    put(root, path, "select 1 as revenue\n")
    others = ("tests/monthly_revenue_breakdown.sql", "tests/valid_row_count.sql", "tests/valid_input_key.sql")
    for other in others:
        put(root, other, "select 1 where false\n")
    app = DataPugApp(Session(dbt_root=root, data_dir=tmp_path / "workspace"))
    async with app.run_test(size=(40, 16)) as pilot:
        app.open_dbt_file(str(root), path)
        await pilot.pause()
        assert await pilot.click("#page-pin")
        await pilot.pause()
        file_id = app._document_identity
        strip = app.query_one("#pinned-pages")

        current = app.query_one("#active-page-tab")
        assert strip.content_region.contains_region(current.region) and current.region.height == 2
        for other in others:
            app.open_dbt_file(str(root), other)
            await pilot.press("alt+p")
            await pilot.pause()
            assert app.query_one("#dbt-close-file").is_on_screen and app.query_one("#tab-new").is_on_screen
            assert strip.content_region.contains_region(current.region)
            assert app._document_identity not in {tab.name for tab in strip.query(".pinned-page")}

        tabs = list(strip.query(".pinned-page").results(Button))
        assert [(tab.label.plain, str(tab.tooltip)) for tab in tabs] == [
            ("monthly_revenue_breakdown", path), ("monthly_revenue_breakdown", others[0]), ("valid_row_count", others[1]),
        ]
        assert strip.max_scroll_x > 0 and all(tab.region.height == current.region.height == 2 for tab in tabs)
        twin = tabs[1].parent
        twin.scroll_visible(animate=False, immediate=True)
        await pilot.pause()
        assert strip.content_region.contains_region(twin.region)
        assert await pilot.click(twin.query_one(".pinned-page-close"))
        assert app._dbt_file["path"] == others[-1]
        tabs = list(strip.query(".pinned-page").results(Button))
        assert [str(tab.tooltip) for tab in tabs] == [path, others[1]]
        last = tabs[-1]
        last.scroll_visible(animate=False, immediate=True)
        await pilot.pause()
        assert strip.content_region.contains_region(last.region) and await pilot.click(last, offset=(1, 1))
        assert app._dbt_file["path"] == others[1] and app.editor.has_focus
        await pilot.press("ctrl+pagedown", "ctrl+pagedown")
        assert app._document_identity == file_id and app._dbt_file["path"] == path
        assert strip.content_region.contains_region(current.region)
        app.query_one("#page-pin").focus()
        assert await pilot.click(current, offset=(1, 1)) and app.editor.has_focus
        await pilot.press("alt+p")
        assert not app._active_page()["pinned"]
        assert app._dbt_file["path"] == path and app.editor.text == "select 1 as revenue\n"


@async_test
async def test_competing_autosave_exposes_both_drafts_in_pages(tmp_path):
    app = DataPugApp(Session(data_dir=tmp_path))
    async with app.run_test(size=(110, 40)):
        app.editor.load_text("SELECT 'original'")
        app._flush_workspace()
        other = Session(data_dir=tmp_path)
        other.save_workspace(document="SELECT 'other edit'")
        app.editor.load_text("SELECT 'editor edit'")
        async with asyncio.timeout(5):
            while app.session.workspace["document"] != "SELECT 'editor edit'":
                await asyncio.sleep(0.01)
        await app.workers.wait_for_complete()

        assert not app.session.workspace_error and app.editor.text == "SELECT 'editor edit'"
        recovered, = [page for page in app.session.workspace["pages"] if page["document"] == "SELECT 'other edit'"]
        persisted = {page["id"]: page["document"] for page in Session(data_dir=tmp_path).workspace["pages"]}
        assert persisted[app._document_identity] == "SELECT 'editor edit'"
        assert persisted[recovered["id"]] == "SELECT 'other edit'"
        listing = app.query_one("#pages-list", OptionList)
        assert listing.get_option_index(recovered["id"]) >= 0
        app.open_page(recovered["id"])
        assert app.editor.text == "SELECT 'other edit'" and not app.session.history


@async_test
async def test_copy_live_page_to_connected_and_saved_workspaces(parquet_source, d1_source, tmp_path):
    sources = {s.id: s for s in (parquet_source, d1_source)}
    session = Session(sources, data_dir=tmp_path)
    prod = {**postgres_profile(), "display": "PROD"}
    session.remember_postgres(prod)
    prod_key = profile_key(prod)
    stage_key = session.source_key(d1_source.id)
    app = DataPugApp(session)
    app._WORKSPACE_SAVE_INTERVAL = 60  # Copy before the idle save of SQL and Page Details.
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        assert app.select_source(d1_source.id)
        old_stage = app._document_identity
        app.editor.load_text("SELECT 'previous draft'")
        assert app.select_source(parquet_source.id)
        dev = app._document_identity
        sql = "-- Keep the entire page\nSELECT 42 AS answer"
        app.editor.load_text(sql)
        app.editor.move_cursor((1, 8))
        await pilot.pause()
        await choose_action(app, pilot, "page-details-toggle")
        app.query_one("#page-name", Input).value = "Answer"
        app.query_one("#page-description", TextArea).load_text("Deployment check")

        assert not session.history
        for key in (stage_key, prod_key):
            await choose_action(app, pilot, "copy-page-to-ws")
            options = app.screen.query_one("#copy-page-targets", OptionList)
            assert {option.id for option in options.options} == {stage_key, prod_key}
            options.highlighted = options.get_option_index(key)
            await pilot.press("enter")
            assert session.source is parquet_source and app._document_identity == dev
            assert not session.history

        assert set(session.sources) == set(sources)  # PROD wasn't even registered to copy to it.
        pages = session.workspace["pages"]
        copies = [page for page in pages if page["source"] in {stage_key, prod_key} and page["id"] != old_stage]
        assert {page["source"]: page["dialect"] for page in copies} == {stage_key: "sqlite", prod_key: "postgres"}
        assert len({dev, old_stage, *(page["id"] for page in copies)}) == 4
        for page in copies:
            assert (page["document"], page["title"], page["description"], page["cursor"]) == (
                sql, "Answer", "Deployment check", [1, 8])
        assert app.select_source(d1_source.id)
        assert app._document_identity == old_stage and app.editor.text == "SELECT 'previous draft'"
        stage_copy = next(page for page in copies if page["source"] == stage_key)
        listing = app.query_one("#pages-list", OptionList)
        listing.highlighted = listing.get_option_index(stage_copy["id"])
        app.open_page(stage_copy["id"])
        assert app.editor.text == sql
        app.editor.load_text("SELECT 'edited in STAGE'")

    pages = Session(sources, data_dir=tmp_path).workspace["pages"]
    assert next(page for page in pages if page["id"] == dev)["document"] == sql
    assert next(page for page in pages if page["source"] == prod_key)["document"] == sql


@async_test
async def test_idle_save_coalesces_drafts_while_disk_is_busy_and_exit_flushes_latest(tmp_path, monkeypatch):
    session = Session(data_dir=tmp_path)
    app = DataPugApp(session)
    app._WORKSPACE_SAVE_INTERVAL = 0.01
    started, release = Event(), Event()
    writes = []
    save = session._workspace.save

    def stalled_save(document):
        text = document["document"]
        writes.append(text)
        if text == "SELECT 1":
            started.set()
            assert release.wait(5), "test did not release workspace writer"
        save(document)

    async def stage(text):
        app.editor.load_text(text)
        async with asyncio.timeout(2):
            while session.workspace["document"] != text:
                await asyncio.sleep(0.005)

    async with app.run_test(size=(120, 40)):
        monkeypatch.setattr(session._workspace, "save", stalled_save)
        try:
            await stage("SELECT 1")
            assert await asyncio.to_thread(started.wait, 2)
            await stage("SELECT 2")
            await stage("SELECT 3")
            assert writes == ["SELECT 1"] and app.editor.text == "SELECT 3"
        finally:
            release.set()
        await app.workers.wait_for_complete()
        assert writes == ["SELECT 1", "SELECT 3"]
        app.editor.load_text("SELECT 4")  # No idle timer or Changed event before exit.
        app.exit()

    assert Session(data_dir=tmp_path).workspace["document"] == "SELECT 4"


@async_test
async def test_refresh_button_discovers_external_changes_without_running_draft(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    app = DataPugApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        app.editor.load_text("DROP TABLE external_change")
        parquet_source.con.execute("CREATE TABLE external_change (new_column INTEGER)")
        assert not any("external_change" in table for table in parquet_source.datasets)
        await pilot.click("#refresh-schema")
        await app.workers.wait_for_complete()
        await pilot.pause()
        tree = app.query_one("#schema-tree", Tree)
        node = next(node for node in tree.root.children if "external_change" in node.data["name"])
        assert session.schema.table_by_name(node.data["name"]).columns[0].name == "new_column"
        assert app.editor.text == "DROP TABLE external_change" and not session.history


@async_test
async def test_cancel_query_keeps_lane_and_does_not_dispatch_remaining_write(d1_source, d1_harness):
    started, release = Event(), Event()

    def hold_query():
        started.set()
        if not release.wait(10):
            raise RuntimeError("test query not released")
        return 42

    con = d1_harness.connection
    con.create_function("hold_query", 0, hold_query)
    con.execute("CREATE TABLE effects(n INTEGER)")
    session = Session({d1_source.id: d1_source})
    app = DataPugApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        app.editor.load_text("INSERT INTO effects VALUES (1); SELECT hold_query(); INSERT INTO effects VALUES (2)")
        await pilot.press("ctrl+shift+f5")
        try:
            assert await asyncio.to_thread(started.wait, 5)
            await choose_action(app, pilot, "cancel-query")
            assert session.busy and not await action_available(app, pilot, "cancel-query")
            await pilot.press("f5")  # Still owned by the interrupted driver call.
        finally:
            release.set()
        await app.workers.wait_for_complete()
        assert not session.busy and not await action_available(app, pilot, "cancel-query")
        assert con.execute("SELECT n FROM effects").fetchall() == [(1,)]
        app.editor.load_text("SELECT 42")
        await pilot.press("f5")
        await app.workers.wait_for_complete()
        assert app._main_outcome.rows == [[42]]


@pytest.mark.parametrize("cancel", [False, True])
@async_test
async def test_submission_joins_pending_connection_and_can_be_cancelled(parquet_source, monkeypatch, cancel):
    previous = Session({parquet_source.id: parquet_source})
    previous.update_settings(source=parquet_source.id)
    previous.save_workspace(document="SELECT 11", source=previous.source_key(), dialect="duckdb")
    session = Session()
    started, unblock, discarded = Event(), Event(), Event()
    build = session.build_parquet_source
    attempts = []

    def delayed(*args):
        attempts.append(args)
        started.set()
        if not unblock.wait(10):
            raise RuntimeError("test builder not released")
        return build(*args)

    def discard(source):
        close_source(source)
        discarded.set()

    monkeypatch.setattr(session, "build_parquet_source", delayed)
    monkeypatch.setattr("datapug.tui.connection.release_source", discard)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        try:
            assert await asyncio.to_thread(started.wait, 5)
            await pilot.press("f5")
            app.editor.load_text("SELECT 99")
            if cancel:
                await pilot.press("f8")
        finally:
            unblock.set()
        if cancel:
            assert await asyncio.to_thread(discarded.wait, 5)
            assert not session.source_connected() and not session.history
            assert app._main_outcome is None
        else:
            async with asyncio.timeout(10):
                while app._main_outcome is None:
                    await pilot.pause(0.02)
            assert app._main_outcome.rows == [[11]] and len(session.history) == 1
            close_source(session.source)
        assert len(attempts) == 1 and app.editor.text == "SELECT 99"


@async_test
async def test_one_run_after_postgres_idle_timeout_uses_new_connection(postgres_source):
    session = Session({postgres_source.id: postgres_source})
    params = psycopg.conninfo.conninfo_to_dict(os.environ["DATAPUG_TEST_POSTGRES_DSN"])
    session.remember_postgres({**postgres_source.postgres, "display": "Idle target",
                               "password": params.get("password", os.environ.get("PGPASSWORD", ""))}, persist=False)
    app = DataPugApp(session)
    async with app.run_test(size=(120, 40)) as pilot:
        old_pid = postgres_source.con.info.backend_pid
        app.editor.load_text("SELECT pg_backend_pid()")
        postgres_source.con.execute("SET idle_session_timeout = '100ms'")
        await pilot.pause(0.25)
        await pilot.press("f5")
        try:
            async with asyncio.timeout(10):
                while app._main_outcome is None:
                    await pilot.pause(0.02)
            assert app._main_outcome.ok and app._main_outcome.rows != [[old_pid]]
            assert app._main_outcome.rows == [[session.source.con.info.backend_pid]]
            assert len(session.history) == 1 and session.history[0].doc == app.editor.text
            assert "disconnected" not in str(app.query_one("#source-version", Static).content)
        finally:
            if session.source is not postgres_source:
                close_source(session.source)
